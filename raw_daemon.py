
# -*- coding: utf-8 -*-

import json
import time
import sqlite3
from pathlib import Path

import redis

import config
from radio_factory import create_radio
from slotted_aloha import SlottedAloha
from packet import Packet


def now_ms() -> int:
    return int(time.time() * 1000)


def json_dumps(obj) -> str:
    return json.dumps(
        obj,
        ensure_ascii=False,
        separators=(",", ":"),
    )


# Each node owns its own SQLite database. A configurable absolute path also
# works when raw-daemon runs as a systemd service with a different CWD.
TX_LOG_DB_PATH = Path(
    getattr(config, "TX_LOG_DB_PATH", str(Path(__file__).resolve().parent / "tx_logs.db"))
).expanduser()


def open_tx_log():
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
        connection.execute("CREATE INDEX IF NOT EXISTS idx_packet_logs_pid ON packet_logs(packet_id)")
        connection.execute("CREATE INDEX IF NOT EXISTS idx_packet_logs_time ON packet_logs(timestamp_ms)")
        print(f"[TX-LOG] SQLite enabled path={TX_LOG_DB_PATH}", flush=True)
        return connection
    except sqlite3.Error as exc:
        print(f"[TX-LOG-ERROR] SQLite unavailable: {exc}", flush=True)
        return None


def save_tx_log(connection, payload, state, success, tx_error, timestamp_ms):
    # No RX events and no queued-but-not-attempted packets are logged.
    if connection is None:
        return
    packet_id = packet_type = data_id = ttl = None
    try:
        packet = Packet.decode(payload)
        if packet is not None:
            packet_id = packet.pkt_id
            packet_type = packet.msg_type
            data_id = packet.data_id
            ttl = packet.ttl
    except Exception as exc:
        print(f"[TX-LOG-WARN] decode failed: {exc}", flush=True)

    try:
        connection.execute("""
            INSERT INTO packet_logs
            (timestamp_ms, node_id, direction, packet_id, packet_type, data_id, ttl,
             frame, slot, tx_slot, payload_hex, payload_len, tx_success, tx_error)
            VALUES (?, ?, 'TX', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            timestamp_ms, str(config.NODE_ID), packet_id, packet_type, data_id, ttl,
            state.get("frame"), state.get("current_slot"), state.get("tx_slot"),
            payload.hex(), len(payload), int(bool(success)), tx_error,
        ))
    except sqlite3.Error as exc:
        # Logging is best effort, and must not stop packet forwarding.
        print(f"[TX-LOG-ERROR] could not write: {exc}", flush=True)


def main():

    # ============================================================
    # Redis
    # ============================================================

    r = redis.Redis(
        host=config.REDIS_HOST,
        port=config.REDIS_PORT,
        db=config.REDIS_DB,
        decode_responses=True,
    )


    # ============================================================
    # Slotted ALOHA
    # ============================================================

    aloha = SlottedAloha(
        frame_sec=config.FRAME_SEC,
        slot_sec=config.SLOT_SEC,
        guard_sec=config.TX_GUARD_SEC,
        enabled=config.SLOTTED_ENABLED,
        tx_start_window_sec=getattr(config, "TX_START_WINDOW_SEC", None),
    )


    # ============================================================
    # Local TX history (SQLite, never records RX)
    # ============================================================
    tx_log_conn = open_tx_log()

    # ============================================================
    # LoRa
    # ============================================================

    radio = create_radio(
        debug=True
    )

    radio.open()
    radio.configure_from_config()

    print(
        "[RAW-DAEMON] started",
        flush=True
    )

    print(
        f"[ALOHA] "
        f"enabled={config.SLOTTED_ENABLED} "
        f"frame={config.FRAME_SEC}s "
        f"slot={config.SLOT_SEC}s "
        f"guard={config.TX_GUARD_SEC}s",
        flush=True,
    )


    try:

        while True:

            # ====================================================
            # RX
            #
            # LoRa Binary
            #      ↓
            # bytes
            #      ↓
            # HEX文字列
            #      ↓
            # Redis
            # ====================================================

            payload = radio.read_binary_payload(
                timeout_sec=0.02
            )


            if payload:

                payload_hex = payload.hex()

                obj = {
                    "node_id": config.NODE_ID,
                    "payload_hex": payload_hex,
                    "received_at_ms": now_ms(),
                }
                # Optional per-hop signal metadata from FLINT radio.
                # This is the *immediate* RF transmitter, not necessarily
                # the original source node in the routed Mesh packet.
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


                # -------------------------
                # RX履歴
                # -------------------------

                r.lpush(
                    config.REDIS_RAW_RX,
                    json_dumps(obj)
                )

                r.ltrim(
                    config.REDIS_RAW_RX,
                    0,
                    99
                )


                # -------------------------
                # mesh_daemonへ通知
                # -------------------------

                r.publish(
                    config.REDIS_EVENT,
                    json_dumps({
                        "event": "rx",
                        **obj,
                    })
                )


                print(
                    f"[RAW-RX] "
                    f"len={len(payload)} "
                    f"hex={payload_hex}",
                    flush=True
                )


            # ====================================================
            # TX
            #
            # Redis queue
            #      ↓
            # Slotted ALOHA
            #      ↓
            # HEX文字列
            #      ↓
            # bytes
            #      ↓
            # LoRa Binary
            # ====================================================

            if aloha.can_transmit():

                # 自分の送信slotになってから
                # Redisキューから取り出す
                tx_hex = r.rpop(
                    config.REDIS_RAW_TX
                )


                if tx_hex:

                    try:

                        tx_payload = bytes.fromhex(
                            tx_hex
                        )


                    except ValueError:

                        print(
                            f"[TX-DROP] "
                            f"invalid hex: {tx_hex}",
                            flush=True
                        )

                        tx_payload = None


                    if tx_payload:

                        # -------------------------
                        # 最大50 byte
                        # -------------------------

                        max_radio_payload = min(
                            int(getattr(config, "MAX_BINARY_PAYLOAD_LEN", 50)),
                            int(getattr(radio, "MAX_BINARY_PAYLOAD", 50)),
                        )
                        if (
                            len(tx_payload)
                            > max_radio_payload
                        ):

                            print(
                                f"[TX-DROP] "
                                f"too long "
                                f"len={len(tx_payload)} "
                                f"max="
                                f"{max_radio_payload}",
                                flush=True
                            )


                            r.publish(
                                config.REDIS_EVENT,
                                json_dumps({
                                    "event":
                                        "tx_drop_too_long",

                                    "node_id":
                                        config.NODE_ID,

                                    "payload_len":
                                        len(tx_payload),

                                    "max_len":
                                        max_radio_payload,

                                    "at_ms":
                                        now_ms(),
                                })
                            )


                        else:

                            # -------------------------
                            # ALOHA状態
                            # -------------------------

                            aloha_state = (
                                aloha.status()
                            )


                            print(
                                f"[ALOHA-TX] "
                                f"frame="
                                f"{aloha_state['frame']} "
                                f"slot="
                                f"{aloha_state['current_slot']} "
                                f"tx_slot="
                                f"{aloha_state['tx_slot']} "
                                f"len="
                                f"{len(tx_payload)}",
                                flush=True,
                            )


                            # -------------------------
                            # Binary LoRa送信
                            # -------------------------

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


                            # -------------------------
                            # このframeでは送信済み
                            # -------------------------

                            aloha.mark_transmitted()


                            # -------------------------
                            # TXイベント
                            # -------------------------

                            r.publish(
                                config.REDIS_EVENT,
                                json_dumps({
                                    "event": "tx",

                                    "node_id":
                                        config.NODE_ID,

                                    "payload_hex":
                                        tx_hex,

                                    "ok":
                                        ok,

                                    "frame":
                                        aloha_state["frame"],

                                    "slot":
                                        aloha_state[
                                            "current_slot"
                                        ],

                                    "tx_slot":
                                        aloha_state[
                                            "tx_slot"
                                        ],

                                    "sent_at_ms":
                                        sent_at_ms,
                                })
                            )


                            print(
                                f"[RAW-TX] "
                                f"len={len(tx_payload)} "
                                f"ok={ok} "
                                f"hex={tx_hex}",
                                flush=True
                            )


            # ====================================================
            # State
            # ====================================================

            aloha_state = (
                aloha.status()
            )

            state = {
                "node_id": config.NODE_ID,
                "radio_type": getattr(config, "RADIO_TYPE", "easel"),

                "port": config.SERIAL_PORT,
                "baudrate": config.BAUDRATE,

                "bw": (getattr(config, "FLINT_BW_KHZ", 500)
                       if getattr(config, "RADIO_TYPE", "easel") == "flint" else config.BW),
                "sf": (getattr(config, "FLINT_SF", 6)
                       if getattr(config, "RADIO_TYPE", "easel") == "flint" else config.SF),
                "ch": (getattr(config, "FLINT_CHANNEL", 0)
                       if getattr(config, "RADIO_TYPE", "easel") == "flint" else config.CH),

                "panid": (None if getattr(config, "RADIO_TYPE", "easel") == "flint"
                          else config.PAN_ID),
                "ownid": config.OWN_ID,
                "dstid": ("FFFF" if getattr(config, "RADIO_TYPE", "easel") == "flint"
                          else config.DST_ID),

                "format": ("framed-binary" if getattr(config, "RADIO_TYPE", "easel") == "flint"
                           else config.FORMAT),

                # Slotted ALOHA
                "aloha_enabled":
                    config.SLOTTED_ENABLED,

                "frame_sec":
                    config.FRAME_SEC,

                "slot_sec":
                    config.SLOT_SEC,

                "frame":
                    aloha_state["frame"],

                "current_slot":
                    aloha_state["current_slot"],

                "tx_slot":
                    aloha_state["tx_slot"],

                "updated_at_ms":
                    now_ms(),
            }


            r.set(
                config.REDIS_STATE,
                json_dumps(state)
            )


            # 0.2秒slotを取り逃がさないよう
            # 5ms周期でメインループ
            time.sleep(0.005)


    except KeyboardInterrupt:

        print(
            "\n[RAW-DAEMON] stopped",
            flush=True
        )


    finally:

        if tx_log_conn is not None:
            tx_log_conn.close()
        radio.close()


if __name__ == "__main__":
    main()
