"""Raw LoRa daemon: radio RX/TX, Redis event bridge, persistent SQLite logs.

TX is logged only after a physical radio send attempt on every node role.
RX is logged to SQLite on BASE only, after Packet.decode succeeds.
RELAY stores immediate-hop metadata with its TX rows, where available.
Redis RX/event handling remains unchanged on ALL roles for mesh forwarding.
"""
import json
import sqlite3
import time
from pathlib import Path

import redis

import config
from radio_factory import create_radio
from slotted_aloha import SlottedAloha
from packet import Packet


def now_ms() -> int:
    return int(time.time() * 1000)


def json_dumps(obj) -> str:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))


TX_LOG_DB_PATH = Path(
    getattr(config, "TX_LOG_DB_PATH", str(Path(__file__).resolve().parent / "tx_logs.db"))
).expanduser()


def node_role() -> str:
    role = str(getattr(config, "NODE_ROLE", "")).upper()
    if role not in ("BASE", "RELAY", "MOBILE"):
        raise ValueError(f"Unsupported NODE_ROLE={role!r}; expected BASE, RELAY or MOBILE")
    return role


# RX-to-TX association is internal bookkeeping; no RELAY RX rows are persisted.
# Key: (pkt_id, msg_type, data_id, expected_forward_ttl).
# Values are the most recently observed direct-RF-hop metadata.
# This cache is bounded, aged out, and cannot recover hop IDs if the radio
# does not expose last_rx_hop_id or if the raw daemon is restarted in between.
RELAY_HOP_TTL_SEC = 300
RELAY_HOP_CACHE_LIMIT = 4096
relay_forward_hops = {}


def remember_relay_rx(payload: bytes, rx_info: dict) -> None:
    try:
        packet = Packet.decode(payload)
        if packet is None or packet.ttl <= 0:
            return
        key = (packet.pkt_id, packet.msg_type, packet.data_id, packet.ttl - 1)
        relay_forward_hops[key] = {
            "time": time.monotonic(),
            "hop_sender_id": (str(rx_info["hop_sender_id"])
                              if rx_info.get("hop_sender_id") is not None else None),
            "hop_seq": rx_info.get("hop_seq"),
            "rssi_dbm": rx_info.get("rssi_dbm"),
        }
        if len(relay_forward_hops) > RELAY_HOP_CACHE_LIMIT:
            cutoff = time.monotonic() - RELAY_HOP_TTL_SEC
            for old_key, value in list(relay_forward_hops.items()):
                if value["time"] < cutoff:
                    relay_forward_hops.pop(old_key, None)
            while len(relay_forward_hops) > RELAY_HOP_CACHE_LIMIT:
                relay_forward_hops.pop(next(iter(relay_forward_hops)))
    except Exception as exc:
        print(f"[RELAY-HOP-WARN] unable to correlate RX: {exc}", flush=True)


def relay_tx_hop(packet):
    if node_role() != "RELAY" or packet is None:
        return None
    key = (packet.pkt_id, packet.msg_type, packet.data_id, packet.ttl)
    info = relay_forward_hops.get(key)
    if info is None:
        return None
    if time.monotonic() - info["time"] > RELAY_HOP_TTL_SEC:
        relay_forward_hops.pop(key, None)
        return None
    return info


def open_tx_log():
    """Keep TX schema, add optional hop columns, and preserve BASE RX schema."""
    try:
        TX_LOG_DB_PATH.parent.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(str(TX_LOG_DB_PATH), timeout=3, isolation_level=None)
        connection.execute("PRAGMA busy_timeout = 3000")
        connection.execute("PRAGMA journal_mode = WAL")
        connection.execute("PRAGMA synchronous = FULL")
        connection.execute("""
            CREATE TABLE IF NOT EXISTS packet_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                timestamp_ms INTEGER NOT NULL,
                node_id TEXT NOT NULL,
                direction TEXT NOT NULL DEFAULT 'TX' CHECK(direction = 'TX'),
                packet_id TEXT,
                packet_type TEXT,
                data_id TEXT,
                ttl INTEGER,
                frame INTEGER,
                slot INTEGER,
                tx_slot INTEGER,
                payload_hex TEXT NOT NULL,
                payload_len INTEGER NOT NULL,
                tx_success INTEGER NOT NULL CHECK(tx_success IN (0, 1)),
                tx_error TEXT
            )
        """)
        # Existing SQLite files keep their previous rows and gain nullable columns.
        current_columns = {row[1] for row in connection.execute("PRAGMA table_info(packet_logs)")}
        for col, col_type in (
            ("hop_sender_id", "TEXT"),
            ("hop_seq", "INTEGER"),
            ("rssi_dbm", "REAL"),
        ):
            if col not in current_columns:
                connection.execute(f"ALTER TABLE packet_logs ADD COLUMN {col} {col_type}")
        connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_packet_logs_pid ON packet_logs(packet_id)"
        )
        connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_packet_logs_time ON packet_logs(timestamp_ms)"
        )
        connection.execute("""
            CREATE TABLE IF NOT EXISTS rx_packet_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                timestamp_ms INTEGER NOT NULL,
                node_id TEXT NOT NULL,
                direction TEXT NOT NULL DEFAULT 'RX' CHECK(direction = 'RX'),
                packet_id TEXT NOT NULL,
                packet_type TEXT NOT NULL,
                data_id TEXT,
                ttl INTEGER,
                payload_hex TEXT NOT NULL,
                payload_len INTEGER NOT NULL,
                hop_sender_id TEXT,
                hop_seq INTEGER,
                rssi_dbm REAL
            )
        """)
        connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_rx_packet_logs_pid ON rx_packet_logs(packet_id)"
        )
        connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_rx_packet_logs_time ON rx_packet_logs(timestamp_ms)"
        )
        print(f"[PACKET-LOG] role={node_role()} TX=ON RX={'ON' if node_role() == 'BASE' else 'OFF'} "
              f"path={TX_LOG_DB_PATH}", flush=True)
        return connection
    except sqlite3.Error as exc:
        print(f"[PACKET-LOG-ERROR] SQLite unavailable: {exc}", flush=True)
        return None


def save_tx_log(connection, payload, state, success, tx_error, timestamp_ms):
    """Log each physical TX attempt (including failed attempts), not queued-only TX."""
    if connection is None:
        return
    packet_id = packet_type = data_id = ttl = None
    packet = None
    try:
        packet = Packet.decode(payload)
        if packet is not None:
            packet_id = packet.pkt_id
            packet_type = packet.msg_type
            data_id = packet.data_id
            ttl = packet.ttl
    except Exception as exc:
        print(f"[TX-LOG-WARN] decode failed: {exc}", flush=True)
    hop = relay_tx_hop(packet)
    try:
        connection.execute("""
            INSERT INTO packet_logs
            (timestamp_ms, node_id, direction, packet_id, packet_type, data_id, ttl,
             frame, slot, tx_slot, payload_hex, payload_len, tx_success, tx_error,
             hop_sender_id, hop_seq, rssi_dbm)
            VALUES (?, ?, 'TX', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            timestamp_ms, str(config.NODE_ID), packet_id, packet_type, data_id, ttl,
            state.get("frame"), state.get("current_slot"), state.get("tx_slot"),
            payload.hex(), len(payload), int(bool(success)), tx_error,
            hop.get("hop_sender_id") if hop else None,
            hop.get("hop_seq") if hop else None,
            hop.get("rssi_dbm") if hop else None,
        ))
    except sqlite3.Error as exc:
        print(f"[TX-LOG-ERROR] could not write: {exc}", flush=True)


def save_rx_log(connection, payload, rx_info):
    """Log decoded radio RX. Mesh routing acceptance is not known at this layer."""
    if connection is None or node_role() != "BASE":
        return
    try:
        packet = Packet.decode(payload)
        if packet is None:
            # Invalid/unknown binary payloads are not added to packet history.
            return
        connection.execute("""
            INSERT INTO rx_packet_logs
            (timestamp_ms, node_id, direction, packet_id, packet_type, data_id, ttl,
             payload_hex, payload_len, hop_sender_id, hop_seq, rssi_dbm)
            VALUES (?, ?, 'RX', ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            rx_info["received_at_ms"], str(config.NODE_ID),
            packet.pkt_id, packet.msg_type, packet.data_id, packet.ttl,
            payload.hex(), len(payload),
            str(rx_info["hop_sender_id"]) if rx_info.get("hop_sender_id") is not None else None,
            rx_info.get("hop_seq"), rx_info.get("rssi_dbm"),
        ))
    except sqlite3.Error as exc:
        print(f"[RX-LOG-ERROR] could not write: {exc}", flush=True)
    except Exception as exc:
        print(f"[RX-LOG-WARN] could not decode/write: {exc}", flush=True)


def main():
    r = redis.Redis(
        host=config.REDIS_HOST,
        port=config.REDIS_PORT,
        db=config.REDIS_DB,
        decode_responses=True,
    )
    aloha = SlottedAloha(
        frame_sec=config.FRAME_SEC,
        slot_sec=config.SLOT_SEC,
        guard_sec=config.TX_GUARD_SEC,
        enabled=config.SLOTTED_ENABLED,
        tx_start_window_sec=getattr(config, "TX_START_WINDOW_SEC", None),
    )
    role = node_role()  # Fail fast if a node has an invalid role.
    tx_log_conn = open_tx_log()
    radio = create_radio(debug=True)

    try:
        radio.open()
        radio.configure_from_config()
        print("[RAW-DAEMON] started", flush=True)
        print(
            f"[ALOHA] enabled={config.SLOTTED_ENABLED} "
            f"frame={config.FRAME_SEC}s slot={config.SLOT_SEC}s "
            f"guard={config.TX_GUARD_SEC}s",
            flush=True,
        )

        while True:
            # Radio RX -> Redis -> mesh_daemon
            payload = radio.read_binary_payload(timeout_sec=0.02)
            if payload:
                payload_hex = payload.hex()
                obj = {
                    "node_id": config.NODE_ID,
                    "payload_hex": payload_hex,
                    "received_at_ms": now_ms(),
                }
                hop = getattr(radio, "last_rx_hop_id", None)
                seq = getattr(radio, "last_rx_hop_seq", None)
                rssi = getattr(radio, "last_rx_rssi_dbm", None)
                if hop is not None:
                    obj["hop_sender_id"] = hop
                    obj["hop_seq"] = seq
                if rssi is not None:
                    obj["rssi_dbm"] = rssi
                if hop is not None:
                    r.set(
                        f"lora:link:{config.NODE_ID}:{hop}",
                        json_dumps({
                            "receiver_node_id": config.NODE_ID,
                            "hop_sender_id": hop,
                            "hop_seq": seq,
                            "rssi_dbm": rssi,
                            "updated_at_ms": obj["received_at_ms"],
                        }),
                        ex=60,
                    )

                # BASE persists all decodable physical RX attempts.
                # RELAY keeps only volatile hop metadata, used to annotate TX.
                # MOBILE does not persist RX. All roles still deliver RX to Redis.
                if role == "BASE":
                    save_rx_log(tx_log_conn, payload, obj)
                elif role == "RELAY":
                    remember_relay_rx(payload, obj)

                r.lpush(config.REDIS_RAW_RX, json_dumps(obj))
                r.ltrim(config.REDIS_RAW_RX, 0, 99)
                r.publish(config.REDIS_EVENT, json_dumps({"event": "rx", **obj}))
                print(f"[RAW-RX] len={len(payload)} hex={payload_hex}", flush=True)

            # TX dequeues only in an available Slotted ALOHA slot.
            if aloha.can_transmit():
                tx_hex = r.rpop(config.REDIS_RAW_TX)
                if tx_hex:
                    try:
                        tx_payload = bytes.fromhex(tx_hex)
                    except ValueError:
                        print(f"[TX-DROP] invalid hex: {tx_hex}", flush=True)
                        tx_payload = None

                    if tx_payload:
                        max_radio_payload = min(
                            int(getattr(config, "MAX_BINARY_PAYLOAD_LEN", 50)),
                            int(getattr(radio, "MAX_BINARY_PAYLOAD", 50)),
                        )
                        if len(tx_payload) > max_radio_payload:
                            print(
                                f"[TX-DROP] too long len={len(tx_payload)} "
                                f"max={max_radio_payload}",
                                flush=True,
                            )
                            r.publish(config.REDIS_EVENT, json_dumps({
                                "event": "tx_drop_too_long",
                                "node_id": config.NODE_ID,
                                "payload_len": len(tx_payload),
                                "max_len": max_radio_payload,
                                "at_ms": now_ms(),
                            }))
                        else:
                            aloha_state = aloha.status()
                            print(
                                f"[ALOHA-TX] frame={aloha_state['frame']} "
                                f"slot={aloha_state['current_slot']} "
                                f"tx_slot={aloha_state['tx_slot']} "
                                f"len={len(tx_payload)}",
                                flush=True,
                            )
                            tx_error = None
                            tx_started_at_ms = now_ms()
                            try:
                                ok = radio.send_binary_payload(tx_payload)
                            except Exception as exc:
                                ok = False
                                tx_error = f"{type(exc).__name__}: {exc}"
                                print(f"[RAW-TX-ERROR] {tx_error}", flush=True)
                            sent_at_ms = now_ms()
                            save_tx_log(
                                tx_log_conn, tx_payload, aloha_state,
                                success=ok, tx_error=tx_error,
                                timestamp_ms=tx_started_at_ms,
                            )
                            aloha.mark_transmitted()
                            r.publish(config.REDIS_EVENT, json_dumps({
                                "event": "tx",
                                "node_id": config.NODE_ID,
                                "payload_hex": tx_hex,
                                "ok": ok,
                                "frame": aloha_state["frame"],
                                "slot": aloha_state["current_slot"],
                                "tx_slot": aloha_state["tx_slot"],
                                "sent_at_ms": sent_at_ms,
                            }))
                            print(
                                f"[RAW-TX] len={len(tx_payload)} ok={ok} hex={tx_hex}",
                                flush=True,
                            )

            # Redis radio state remains compatible with the existing dashboard.
            aloha_state = aloha.status()
            is_flint = getattr(config, "RADIO_TYPE", "easel") == "flint"
            state = {
                "node_id": config.NODE_ID,
                "radio_type": getattr(config, "RADIO_TYPE", "easel"),
                "port": config.SERIAL_PORT,
                "baudrate": config.BAUDRATE,
                "bw": getattr(config, "FLINT_BW_KHZ", 500) if is_flint else config.BW,
                "sf": getattr(config, "FLINT_SF", 6) if is_flint else config.SF,
                "ch": getattr(config, "FLINT_CHANNEL", 0) if is_flint else config.CH,
                "panid": None if is_flint else config.PAN_ID,
                "ownid": config.OWN_ID,
                "dstid": "FFFF" if is_flint else config.DST_ID,
                "format": "framed-binary" if is_flint else config.FORMAT,
                "aloha_enabled": config.SLOTTED_ENABLED,
                "frame_sec": config.FRAME_SEC,
                "slot_sec": config.SLOT_SEC,
                "frame": aloha_state["frame"],
                "current_slot": aloha_state["current_slot"],
                "tx_slot": aloha_state["tx_slot"],
                "updated_at_ms": now_ms(),
            }
            r.set(config.REDIS_STATE, json_dumps(state))
            time.sleep(0.005)
    except KeyboardInterrupt:
        print("\n[RAW-DAEMON] stopped", flush=True)
    finally:
        if tx_log_conn is not None:
            tx_log_conn.close()
        radio.close()


if __name__ == "__main__":
    main()

