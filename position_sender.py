# -*- coding: utf-8 -*-
"""共通位置通知送信: MOBILE=3秒周期、RELAY=毎分の担当秒、BASE=送信しない。

RELAYの担当秒 = (int(config.OWN_ID) % 6) * 10。
これはRedisキューへの登録時刻で、実際の無線送信はraw_daemonが制御する。
"""

import json
import time

import redis

import config
from bst_id.encoder import BSTIDEncoder
from packet import make_reply_packet

MOBILE_INTERVAL_SEC = 3.0
RELAY_INTERVAL_SEC = 60
RELAY_GROUPS = 6
GPS_MAX_AGE_SEC = 15.0
MONITOR_DATA_ID = "POS"
MONITOR_TTL = 10


def read_position(r):
    if getattr(config, "USE_DUMMY_GPS", False):
        lat = float(config.DUMMY_LAT)
        lon = float(config.DUMMY_LON)
    else:
        raw = r.get(config.REDIS_GPS_STATE_KEY)
        if not raw:
            print("[POSITION-SKIP] GPS state unavailable", flush=True)
            return None
        state = json.loads(raw)
        if state.get("source") != "gps":
            print("[POSITION-SKIP] position is not from real GPS", flush=True)
            return None
        lat = float(state["lat"])
        lon = float(state["lon"])
        age = time.time() - float(state["updated_at"])
        if age < -5.0 or age > GPS_MAX_AGE_SEC:
            print(f"[POSITION-SKIP] stale GPS age={age:.1f}s", flush=True)
            return None

    if not (-90 <= lat <= 90 and -180 <= lon <= 180):
        raise ValueError("latitude/longitude out of range")
    return lat, lon


def make_position_reply(r, sequence):
    position = read_position(r)
    if position is None:
        return None
    lat, lon = position
    bst_id, bit_len = BSTIDEncoder.encode(
        lon, lat, None, None,
        config.BST_ZOOM_X, config.BST_ZOOM_Y, 0, 0,
    )
    role = str(config.NODE_ROLE).upper()
    data_id = "RPOS" if role == "RELAY" else "POS"
    packet = make_reply_packet(
        pkt_id=f"{config.OWN_ID}-{sequence}",
        goal_bst=bst_id,
        goal_bit_len=bit_len,
        start_bst=bst_id,
        start_bit_len=bit_len,
        data_id=data_id,
        ttl=MONITOR_TTL,
        distance=0.0,
    )
    return packet, lat, lon


def queue_position(r, sequence, role):
    result = make_position_reply(r, sequence)
    if result is None:
        return
    packet, lat, lon = result
    payload = packet.encode()
    payload_limit = int(getattr(config, "MAX_BINARY_PAYLOAD_LEN", 50))
    if len(payload) > payload_limit:
        raise ValueError(f"POS payload too long: {len(payload)} > {payload_limit}")
    r.lpush(config.REDIS_RAW_TX, payload.hex())
    print(
        f"[POSITION-QUEUE] role={role} data={packet.data_id} id={packet.pkt_id} "
        f"lat={lat:.8f} lon={lon:.8f} bytes={len(payload)}",
        flush=True,
    )


def send_safely(r, sequence, role):
    try:
        queue_position(r, sequence, role)
    except (ValueError, TypeError, KeyError, json.JSONDecodeError, redis.RedisError) as exc:
        print(f"[POSITION-ERROR] {exc}", flush=True)


def main():
    role = str(getattr(config, "NODE_ROLE", "")).upper()
    if role not in ("MOBILE", "RELAY"):
        raise RuntimeError("position_sender.py requires NODE_ROLE='MOBILE' or 'RELAY'")

    node_id = str(config.OWN_ID)
    if role == "RELAY" and not node_id.isdecimal():
        raise ValueError("RELAY OWN_ID must be numeric")

    r = redis.Redis(
        host=config.REDIS_HOST,
        port=config.REDIS_PORT,
        db=config.REDIS_DB,
        decode_responses=True,
    )
    r.ping()

    mode = "dummy" if getattr(config, "USE_DUMMY_GPS", False) else "gps"
    if role == "MOBILE":
        print(f"[POSITION-SENDER] role=MOBILE node={node_id} interval=3s mode={mode}", flush=True)
        # Keep the existing MOBILE behaviour: enqueue immediately then every 3s.
        sequence = int(time.time() * 1000)
        while True:
            send_safely(r, sequence, role)
            sequence += 1
            time.sleep(MOBILE_INTERVAL_SEC)

    else:
        offset_sec = (int(node_id) % RELAY_GROUPS) * (RELAY_INTERVAL_SEC // RELAY_GROUPS)
        print(
            f"[POSITION-SENDER] role=RELAY node={node_id} "
            f"interval=60s second={offset_sec:02d} mode={mode}",
            flush=True,
        )
        now = time.time()
        next_send = (int(now // RELAY_INTERVAL_SEC) * RELAY_INTERVAL_SEC) + offset_sec
        if next_send <= now:
            next_send += RELAY_INTERVAL_SEC

        while True:
            delay = next_send - time.time()
            if delay > 0:
                time.sleep(min(delay, 1.0))
                continue
            # UNIX秒 gives a compact packet id and distinct retransmission periods.
            send_safely(r, int(next_send), role)
            next_send += RELAY_INTERVAL_SEC
            if next_send <= time.time():
                # Skip missed time windows; never enqueue a burst of stale POS.
                now = time.time()
                next_send = (int(now // RELAY_INTERVAL_SEC) + 1) * RELAY_INTERVAL_SEC + offset_sec


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("[POSITION-SENDER] stopped", flush=True)

