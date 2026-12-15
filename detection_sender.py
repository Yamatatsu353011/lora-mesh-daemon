# -*- coding: utf-8 -*-
"""YOLO が検出した瞬間に呼び出す LoRa 検出通知送信 API。"""

import json
import math
import sys
import time

import redis

import config
from bst_id.encoder import BSTIDEncoder
from packet import Packet

GPS_MAX_AGE_SEC = 15.0
DETECTION_TTL = 10
DETECTION_COOLDOWN_SEC = 5.0

# Input category -> on-wire data_id (one-byte code in compact DETECTION packet).
DETECTION_DATA_IDS = {
    "person": "PERS",
    "crack": "CRAK",
    "tree": "TREE",
}

# YOLO application category number -> existing LoRa category.
# Add future categories here after updating packet.py and routing.py as needed.
DETECTION_TYPE_NUMBERS = {
    1: "person",
    2: "crack",
    3: "tree",
}


def _base36(value: int) -> str:
    alphabet = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ"
    if value == 0:
        return "0"
    digits = []
    while value:
        value, mod = divmod(value, 36)
        digits.append(alphabet[mod])
    return "".join(reversed(digits))


def send_detection(detection_type=1, redis_client=None, use_dummy=None):
    """検出を送信キューへ登録。成功時はpacket ID、スキップ時はNone。

    use_dummy=None は config.USE_DUMMY_GPS に従う。
    use_dummy=True は検証用固定座標を使用する。
    この関数は無線到達確認を行わない。YOLO 側で検出成立時に呼ぶ。
    """
    # Accept 1/2/3 (including CLI strings) and legacy person/crack/tree.
    input_type = str(detection_type).strip().lower()
    if input_type.isdecimal():
        detection_type = DETECTION_TYPE_NUMBERS.get(int(input_type))
    else:
        detection_type = input_type
    if detection_type not in DETECTION_DATA_IDS:
        raise ValueError(
            f"Unknown detection_type: {input_type!r}; use 1/2/3 or person/crack/tree"
        )

    r = redis_client or redis.Redis(
        host=config.REDIS_HOST,
        port=config.REDIS_PORT,
        db=config.REDIS_DB,
        decode_responses=True,
    )

    if use_dummy is None:
        use_dummy = bool(getattr(config, "USE_DUMMY_GPS", False))

    position_source = "dummy" if use_dummy else "gps"
    try:
        if use_dummy:
            # 検証時はRedisの古いダミー位置を使わず、config.pyの固定座標を使用。
            lat = float(config.DUMMY_LAT)
            lon = float(config.DUMMY_LON)
        else:
            raw = r.get(config.REDIS_GPS_STATE_KEY)
            if not raw:
                print("[DETECTION-SKIP] GPS state unavailable", flush=True)
                return None

            state = json.loads(raw)
            if state.get("source") != "gps":
                print("[DETECTION-SKIP] real GPS required", flush=True)
                return None

            lat = float(state["lat"])
            lon = float(state["lon"])
            updated_at = float(state["updated_at"])
            age = time.time() - updated_at
            if not (-5 <= age <= GPS_MAX_AGE_SEC):
                print(f"[DETECTION-SKIP] GPS state stale age={age:.1f}s", flush=True)
                return None

        if not (math.isfinite(lat) and math.isfinite(lon)):
            raise ValueError("non-finite coordinates")
        if not (-90 <= lat <= 90 and -180 <= lon <= 180):
            raise ValueError("coordinates out of range")
    except (ValueError, TypeError, KeyError, json.JSONDecodeError) as exc:
        print(f"[DETECTION-SKIP] invalid GPS state: {exc}", flush=True)
        return None

    bst_id, bit_len = BSTIDEncoder.encode(
        lon, lat, None, None,
        config.BST_ZOOM_X, config.BST_ZOOM_Y, 0, 0,
    )

    # 送信頻度制限をノード単位で共有（複数YOLOプロセスでも有効）。
    cooldown_key = f"lora:detection:cooldown:{config.OWN_ID}:{detection_type}"
    if not r.set(cooldown_key, "1", nx=True, ex=DETECTION_COOLDOWN_SEC):
        print(f"[DETECTION-SKIP] type={detection_type} cooldown", flush=True)
        return None

    try:
        # Unix時刻とRedis連番を組み合わせ、再起動や同時実行でも衝突しにくくする。
        sequence = r.incr(f"lora:detection:seq:{config.OWN_ID}")
        packet_id = f"{config.OWN_ID}-D{_base36(sequence)}"
        packet = Packet(
            msg_type="DETECTION",
            pkt_id=packet_id,
            goal_bst=0,
            goal_bit_len=0,
            start_bst=bst_id,
            start_bit_len=bit_len,
            data_id=DETECTION_DATA_IDS[detection_type],
            ttl=DETECTION_TTL,
            distance=0.0,
        )
        payload = packet.encode()
        # 既存のraw送信キューと、自己生成パケットの重複排除を共通利用。
        pipe = r.pipeline(transaction=True)
        pipe.lpush(config.REDIS_RAW_TX, payload.hex())
        pipe.publish(
            config.REDIS_EVENT,
            json.dumps({"event": "local_packet", "payload_hex": payload.hex()}),
        )
        pipe.execute()
        print(
            f"[DETECTION-QUEUED] id={packet_id} type={detection_type} "
            f"source={position_source} lat={lat:.8f} "
            f"lon={lon:.8f} bytes={len(payload)}",
            flush=True,
        )
        return packet_id
    except Exception:
        r.delete(cooldown_key)
        raise


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description="Queue LoRa detection event")
    parser.add_argument(
        "detection_type",
        help="Detection category number: 1=person, 2=crack, 3=tree (names also accepted)",
    )
    parser.add_argument("--dummy", action="store_true", help="Use config dummy coordinates")
    args = parser.parse_args()
    send_detection(args.detection_type, use_dummy=True if args.dummy else None)

