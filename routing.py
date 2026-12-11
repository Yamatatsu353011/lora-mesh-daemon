# -*- coding: utf-8 -*-

import json
import math
import re
import time

import redis

import config

from bst_id.encoder import BSTIDEncoder
from bst_id.decoder import BSTIDDecoder
from bst_id.logic import is_match

from mesh import DuplicateSuppressor
from packet import Packet, make_reply_packet


class Routing:

    def __init__(self, redis_client: redis.Redis):

        self.redis = redis_client

        self.duplicate_suppressor = DuplicateSuppressor(
            retention_sec=180.0
        )
        # Allow a manually retransmitted business P through a RELAY after a
        # delay, even when its normal 180-second dedup key still exists.
        # 2 RF copies in adjacent frames remain suppressed.
        self._last_order_reply_relay_at = {}
        self._order_reply_retry_interval_sec = 6.0


    # ============================================================
    # 自ノードの現在BST-ID取得
    # ============================================================

    def _get_local_bst(self):
        """
        Redis state:self の lat/lon から
        自ノードのBST-IDを生成する。

        高度・時刻は使用しない。
        """

        raw = self.redis.get(
            config.REDIS_GPS_STATE_KEY
        )

        if not raw:

            print(
                "[GPS] local position unavailable",
                flush=True,
            )

            return None

        try:

            state = json.loads(raw)

            lat = float(state["lat"])
            lon = float(state["lon"])

        except (
            ValueError,
            TypeError,
            KeyError,
            json.JSONDecodeError,
        ):

            print(
                f"[GPS] invalid state: {raw}",
                flush=True,
            )

            return None

        bst_id, bit_len = BSTIDEncoder.encode(
            lon,
            lat,
            None,
            None,
            config.BST_ZOOM_X,
            config.BST_ZOOM_Y,
            0,
            0,
        )

        return bst_id, bit_len


    # ============================================================
    # 自ノードの現在緯度経度取得
    # ============================================================

    def _get_local_position(self):
        """
        Redis state:self から自ノードの lat/lon を取得する。
        """

        raw = self.redis.get(
            config.REDIS_GPS_STATE_KEY
        )

        if not raw:
            return None

        try:
            state = json.loads(raw)
            lat = float(state["lat"])
            lon = float(state["lon"])

        except (
            ValueError,
            TypeError,
            KeyError,
            json.JSONDecodeError,
        ):
            return None

        return lat, lon


    # ============================================================
    # 2点間距離
    # ============================================================

    @staticmethod
    def _haversine_distance_m(lat1, lon1, lat2, lon2):
        """
        緯度経度2点間の距離[m]をHaversine式で求める。
        """

        earth_radius_m = 6371000.0

        phi1 = math.radians(lat1)
        phi2 = math.radians(lat2)
        d_phi = math.radians(lat2 - lat1)
        d_lambda = math.radians(lon2 - lon1)

        a = (
            math.sin(d_phi / 2.0) ** 2
            + math.cos(phi1)
            * math.cos(phi2)
            * math.sin(d_lambda / 2.0) ** 2
        )

        c = 2.0 * math.atan2(
            math.sqrt(a),
            math.sqrt(1.0 - a),
        )

        return earth_radius_m * c


    # ============================================================
    # 自ノード -> 指定BST-ID の距離
    # ============================================================

    def _distance_to_bst(self, goal_bst, goal_bit_len):
        """
        自ノードの現在位置から指定BST-IDまでの距離[m]を返す。
        計算できない場合はNone。
        """

        local_position = self._get_local_position()

        if local_position is None:
            return None

        local_lat, local_lon = local_position

        try:
            goal_lon, goal_lat, _, _ = BSTIDDecoder.decode(
                goal_bst,
                goal_bit_len,
            )

        except Exception:
            return None

        if goal_lat is None or goal_lon is None:
            return None

        return self._haversine_distance_m(
            local_lat,
            local_lon,
            goal_lat,
            goal_lon,
        )


    # ============================================================
    # Redis TX
    # ============================================================

    def _send_packet(self, packet: Packet, copies: int = 1) -> None:
        """
        Packet
          ↓ encode()
        bytes
          ↓ hex()
        Redis RAW_TX

        copies=2 の場合は、同じパケットを2回分キューに登録する。
        pkt_id・TTL・距離情報は2回とも同一。
        """

        if copies not in (1, 2):
            raise ValueError("copies must be 1 or 2")

        payload = packet.encode()
        payload_hex = payload.hex()

        self.redis.lpush(
            config.REDIS_RAW_TX,
            *([payload_hex] * copies),
        )


    # ============================================================
    # REPLYの用途ごとに重複排除キーを分ける
    # ============================================================

    @staticmethod
    def _dedup_message_type(packet: Packet) -> str:
        # REPLY(P) and REPLY(C) share the original ASK pkt_id.
        # P sent at responder must not suppress C received later there.
        if packet.msg_type == "REPLY" and isinstance(packet.data_id, str):
            # Deduplicate by responder and sequence, independent of quantity.
            match = re.fullmatch(
                r"([PC])\d{2}:\d+:([0-9A-Z]+):([0-9A-Z]+)",
                packet.data_id
            )
            if match:
                return (
                    f"REPLY:{match.group(1)}:"
                    f"{match.group(2)}:{match.group(3)}"
                )
            if re.match(r"^[PC]\d{2}:", packet.data_id):
                return "REPLY:" + packet.data_id
        return packet.msg_type

    # ============================================================
    # Packet受信
    # ============================================================

    def handle_packet(self, packet: Packet) -> None:
        """
        受信したASK/REPLY/DETECTIONパケットを処理する。
        """

        # --------------------------------------------------------
        # Duplicate Suppression
        # --------------------------------------------------------

        dedup_type = self._dedup_message_type(packet)
        is_duplicate = self.duplicate_suppressor.is_duplicate(
            dedup_type,
            packet.pkt_id,
        )

        # The original P and its second RF copy are normally deduplicated.
        # If a human explicitly retransmits the *same* unconfirmed P later,
        # a relay must be able to forward it again.  Never repeat business
        # processing on BASE: the existing reply_received NX guard remains.
        is_relay_business_reply = (
            getattr(config, "NODE_ROLE", None) == "RELAY"
            and packet.msg_type == "REPLY"
            and isinstance(packet.data_id, str)
            and re.fullmatch(r"[PC]\d{2}:\d+:[0-9A-Z]+:[0-9A-Z]+", packet.data_id)
            is not None
        )
        if is_relay_business_reply:
            key = (dedup_type, packet.pkt_id)
            now = time.monotonic()
            if is_duplicate:
                last = self._last_order_reply_relay_at.get(key, now)
                if now - last < self._order_reply_retry_interval_sec:
                    return
                print(f"[ORDER-BUSINESS-RETRY-RELAY] id={packet.pkt_id} data={packet.data_id}", flush=True)
            self._last_order_reply_relay_at[key] = now
            # Avoid accumulating unlimited keys in a long-running relay.
            if len(self._last_order_reply_relay_at) > 2048:
                self._last_order_reply_relay_at = {
                    k: t for k, t in self._last_order_reply_relay_at.items()
                    if now - t < 180.0
                }
        elif is_duplicate:
            return


        if packet.msg_type == "ASK":

            # Web発注ASK (O01:10など) は通常ASKと分離する。
            if isinstance(packet.data_id, str) and packet.data_id.startswith("O"):
                self._handle_order_ask(packet)
            else:
                self._handle_ask(packet)
            return

        if packet.msg_type == "REPLY":

            self._handle_reply(packet)
            return

        # ========================================================
        # 海岸巡視の検出通知（新規）
        # ========================================================

        if packet.msg_type == "DETECTION":
            self._handle_detection(packet)
            return

        print(
            f"[MESH-DROP] unknown type={packet.msg_type}",
            flush=True,
        )


    # ============================================================
    # Web発注ASK (Oxx:qty)
    # ============================================================

    def _handle_order_ask(self, packet: Packet) -> None:
        """Web発注ASKを受信・転送する。

        BASE: 自局発のエコーを除き、受信した発注をローカルRedisに記録する。
        RELAY: 既存のTTL・位置指向性で転送する。
        MOBILE: 発注を処理せず転送もしない。

        注: 目標BST-IDは発注対象地域を表し、発注を受け付ける基地局の
        位置条件には使用しない。発注の配送先基地局IDは現行ASKにない。
        """
        match = re.fullmatch(r"O(\d{2}):([1-9]\d*)", packet.data_id)
        if not match:
            print(
                f"[ORDER-DROP] invalid_data_id={packet.data_id!r} "
                f"pkt={packet.pkt_id}",
                flush=True,
            )
            return

        item_no = int(match.group(1))
        qty = int(match.group(2))

        if not (1 <= item_no <= 17 and 1 <= qty <= 999999):
            print(
                f"[ORDER-DROP] invalid item/qty pkt={packet.pkt_id} "
                f"item_no={item_no} qty={qty}",
                flush=True,
            )
            return

        role = getattr(config, "NODE_ROLE", None)
        origin_id = packet.pkt_id.split("-", 1)[0]

        if "-" not in packet.pkt_id or not origin_id:
            print(
                f"[ORDER-DROP] invalid pkt_id={packet.pkt_id!r}",
                flush=True,
            )
            return

        if role == "BASE":
            if origin_id == str(config.OWN_ID):
                print(
                    f"[ORDER-OWN-SKIP] pkt={packet.pkt_id}",
                    flush=True,
                )
                return

            # 発注元のBST-IDから位置を復元し、既存の地図表示用Redisへ保存する。
            self._save_sender_position(packet)

            # 物資番号は送信側ask_sender.pyの ITEM_CODES の順番と共通。
            item_codes = (
                "water", "hardtack", "rice_meal", "other_food", "supplement",
                "cold_medicine", "painkiller", "stomach_medicine", "eye_drops",
                "bandage", "compress", "blanket", "mat", "cushion",
                "portable_toilet", "battery", "light",
            )

            record = {
                "pkt_id": packet.pkt_id,
                "origin_node": origin_id,
                "received_by": str(config.OWN_ID),
                "item_code": item_codes[item_no - 1],
                "item_no": item_no,
                "requested_qty": qty,
                "goal_bst": str(packet.goal_bst),
                "goal_bit_len": packet.goal_bit_len,
                "start_bst": str(packet.start_bst),
                "start_bit_len": packet.start_bit_len,
                "received_at": time.time(),
                "source": "LORA_ORDER_ASK",
            }

            # raw受信イベントと別の、Web連携用の受信記録。
            # handle_packetの重複排除により基本的に同一pkt_idは1回だけ保存。
            key = f"lora:orders:received:{origin_id}:{packet.pkt_id}"
            serialized = json.dumps(record, ensure_ascii=False)

            self.redis.set(key, serialized)
            self.redis.lpush("lora:orders:received", serialized)
            self.redis.ltrim("lora:orders:received", 0, 999)
            self.redis.publish("event:business:order_received", serialized)

            print(
                f"[ORDER-RECEIVED] pkt={packet.pkt_id} "
                f"from={origin_id} item={record['item_code']} qty={qty} "
                f"base={config.OWN_ID}",
                flush=True,
            )
            return

        if role == "RELAY":
            print(
                f"[ORDER-RELAY-CHECK] pkt={packet.pkt_id} ttl={packet.ttl}",
                flush=True,
            )
            self._forward(packet)
            return

        print(
            f"[ORDER-SKIP] role={role} pkt={packet.pkt_id}",
            flush=True,
        )


    # ============================================================
    # ASK
    # ============================================================

    def _handle_ask(self, packet: Packet) -> None:
        """
        ASK受信処理。

        ・自分が目標BST-IDのエリア
        ・data_idを持っている

        の両方を満たせばREPLY。

        ★変更:
        REPLYを生成した場合、そのASKはそれ以上中継しない。
        """

        self._save_sender_position(packet)

        local = self._get_local_bst()

        is_target_area = False

        if local is not None:

            local_bst, local_bit_len = local

            is_target_area = is_match(
                packet.goal_bst,
                local_bst,
            )

        has_data = (
            packet.data_id
            in config.MY_DATA_IDS
        )

        # --------------------------------------------------------
        # 目標エリア ＋ データあり
        # --------------------------------------------------------

        if (
            is_target_area
            and has_data
            and local is not None
        ):

            local_bst, local_bit_len = local

            print(
                f"[ASK-DATA-FOUND] "
                f"id={packet.pkt_id} "
                f"goal={packet.goal_bst} "
                f"data={packet.data_id} "
                f"ask_start={packet.start_bst}",
                flush=True,
            )


            # ----------------------------------------------------
            # REPLY生成ノード -> ASK生成元位置 の距離
            # ----------------------------------------------------

            reply_distance = self._distance_to_bst(
                packet.start_bst,
                packet.start_bit_len,
            )

            if reply_distance is None:

                print(
                    f"[DIRECTION-DROP] "
                    f"type=REPLY "
                    f"id={packet.pkt_id} "
                    f"reason=distance_unavailable",
                    flush=True,
                )

                return


            # ----------------------------------------------------
            # REPLY生成
            # ----------------------------------------------------

            reply_packet = make_reply_packet(
                pkt_id=packet.pkt_id,

                goal_bst=packet.start_bst,
                goal_bit_len=packet.start_bit_len,

                # REPLY生成ノードの現在位置
                start_bst=local_bst,
                start_bit_len=local_bit_len,

                data_id=packet.data_id,

                # REPLY生成地点からgoalまでの初期距離
                distance=reply_distance,
            )


            # ----------------------------------------------------
            # 自分自身が生成したREPLYを
            # Duplicate Suppressionへ登録
            # ----------------------------------------------------

            self.mark_sent(
                reply_packet
            )


            # ----------------------------------------------------
            # REPLY送信キューへ
            # ----------------------------------------------------

            self._send_packet(
                reply_packet
            )

            print(
                f"[REPLY-SEND] "
                f"id={reply_packet.pkt_id} "
                f"goal={reply_packet.goal_bst} "
                f"start={reply_packet.start_bst} "
                f"data={reply_packet.data_id} "
                f"ttl={reply_packet.ttl} "
                f"distance={reply_packet.distance:.2f}",
                flush=True,
            )

            return


        # --------------------------------------------------------
        # 目標条件を満たさなかったASKだけ中継
        # --------------------------------------------------------

        self._forward(packet)


    # ============================================================
    # REPLY
    # ============================================================

    def _handle_reply(self, packet: Packet) -> None:
        """
        REPLY受信処理。

        data_id="POS" は移動ノードの位置通知として扱う。
        それ以外のREPLYは従来のASK応答として処理する。
        """

        if isinstance(packet.data_id, str) and re.match(
            r"^P\d{2}:", packet.data_id
        ):
            self._handle_order_reply(packet)
            return

        if isinstance(packet.data_id, str) and re.match(
            r"^C\d{2}:", packet.data_id
        ):
            self._handle_order_receipt(packet)
            return

        if packet.data_id in ("POS", "RPOS"):
            role = getattr(config, "NODE_ROLE", None)

            if role == "BASE":
                # 基地局は位置を保存するが再送信しない。
                self._save_mobile_position(packet)

            elif role == "RELAY":
                # 監視用POSには宛先BST・距離がないため、
                # 通常REPLYの指向性転送ではなくTTL限定で転送する。
                self._forward_monitor_position(packet)

            else:
                print(
                    f"[MONITOR-SKIP] role={role} id={packet.pkt_id}",
                    flush=True,
                )
            return

        # ========================================================
        # Packet IDからASK生成元ノードIDを取得
        # ========================================================

        origin_node_id = packet.pkt_id.split(
            "-",
            1,
        )[0]


        # ========================================================
        # REPLY最終到達判定
        # ========================================================

        if origin_node_id == str(config.OWN_ID):

            print(
                f"[REPLY-ARRIVED] "
                f"id={packet.pkt_id} "
                f"origin={origin_node_id} "
                f"goal={packet.goal_bst} "
                f"data={packet.data_id} "
                f"reply_start={packet.start_bst}",
                flush=True,
            )

            return


        # --------------------------------------------------------
        # 自分宛てではないREPLY
        # → 中継
        # --------------------------------------------------------

        self._forward(packet)


    # ============================================================
    # LoRa business-order REPLY (Pxx:qty:responder36)
    # ============================================================

    def _handle_order_reply(self, packet: Packet) -> None:
        # Pxx:qty:responder36:sequence36
        match = re.fullmatch(
            r"P(\d{2}):(\d+):([0-9A-Z]+):([0-9A-Z]+)",
            packet.data_id,
        )

        if not match:
            print(
                f"[ORDER-REPLY-DROP] invalid data={packet.data_id!r}",
                flush=True,
            )
            return

        item_no, qty = int(match.group(1)), int(match.group(2))

        if not 1 <= item_no <= 17 or not 0 <= qty <= 9999:
            print(
                f"[ORDER-REPLY-DROP] invalid item/qty id={packet.pkt_id}",
                flush=True,
            )
            return

        origin = packet.pkt_id.split("-", 1)[0]
        role = getattr(config, "NODE_ROLE", None)

        if role == "RELAY":
            self._forward(packet)
            return

        if role != "BASE" or origin != str(config.OWN_ID):
            print(
                f"[ORDER-REPLY-SKIP] role={role} origin={origin}",
                flush=True,
            )
            return

        original_raw = self.redis.get(
            f"lora:orders:outgoing:{packet.pkt_id}"
        )

        if not original_raw:
            print(
                f"[ORDER-REPLY-DROP] mapping missing ask={packet.pkt_id}",
                flush=True,
            )
            return

        original = json.loads(original_raw)

        if int(original.get("item_no", -1)) != item_no:
            print(
                f"[ORDER-REPLY-DROP] item mismatch ask={packet.pkt_id}",
                flush=True,
            )
            return

        if qty > int(original.get("requested_qty", -1)):
            print(
                f"[ORDER-REPLY-DROP] qty too large ask={packet.pkt_id}",
                flush=True,
            )
            return

        responder36, seq36 = match.group(3), match.group(4)
        responder = str(
            int(responder36, 36)
        ).zfill(len(str(config.OWN_ID)))

        reply_id = f"{packet.pkt_id}:{responder36}:{seq36}"

        # The P reply's start_bst is the RESPONDER BASE location, not the ASK origin.
        self._save_base_reply_position(packet, responder, "REPLY_P")

        record = {
            "source": "LORA_ORDER_REPLY",
            "ask_pkt_id": packet.pkt_id,
            "reply_id": reply_id,
            "reply_seq": seq36,
            "order_id": original["order_id"],
            "item_code": original["item_code"],
            "requested_qty": int(original["requested_qty"]),
            "accepted_qty": qty,
            "responder_node": responder,
            "received_at": time.time(),
        }

        serialized = json.dumps(record, ensure_ascii=False)
        key = f"lora:orders:reply_received:{reply_id}"

        if not self.redis.set(key, serialized, nx=True):
            print(
                f"[ORDER-REPLY-DUP] reply={reply_id}",
                flush=True,
            )
            return

        position = {
            "start_bst": str(packet.start_bst),
            "start_bit_len": packet.start_bit_len,
            "responder_node": responder,
        }

        self.redis.set(
            f"lora:orders:reply_position:{reply_id}",
            json.dumps(position)
        )

        self.redis.lpush("lora:orders:replies", serialized)
        self.redis.ltrim("lora:orders:replies", 0, 999)

        print(
            f"[ORDER-REPLY-RECEIVED] reply={reply_id} "
            f"item={record['item_code']} accepted={qty} "
            f"responder={responder}",
            flush=True,
        )


    # ============================================================
    # LoRa business-order receipt: REPLY(Cxx:qty:origin36)
    # ============================================================

    def _handle_order_receipt(self, packet: Packet) -> None:
        """Save one receipt for the exact original P reply on the responder."""

        match = re.fullmatch(
            r"C(\d{2}):(\d+):([0-9A-Z]+):([0-9A-Z]+)",
            packet.data_id,
        )

        if not match:
            print(
                f"[ORDER-RECEIPT-DROP] invalid data={packet.data_id!r}",
                flush=True,
            )
            return

        item_no, received_qty = (
            int(match.group(1)),
            int(match.group(2)),
        )

        if not (1 <= item_no <= 17 and 0 < received_qty <= 9999):
            print(
                f"[ORDER-RECEIPT-DROP] invalid item/qty ask={packet.pkt_id}",
                flush=True,
            )
            return

        origin = packet.pkt_id.split("-", 1)[0]

        if "-" not in packet.pkt_id or not origin.isdecimal():
            print(
                f"[ORDER-RECEIPT-DROP] invalid pkt_id={packet.pkt_id}",
                flush=True,
            )
            return

        responder36, seq36 = match.group(3), match.group(4)

        responder = str(
            int(responder36, 36)
        ).zfill(len(str(config.OWN_ID)))

        reply_id = f"{packet.pkt_id}:{responder36}:{seq36}"
        role = getattr(config, "NODE_ROLE", None)

        if role == "RELAY":
            self._forward(packet)
            return

        if role != "BASE" or responder != str(config.OWN_ID):
            print(
                f"[ORDER-RECEIPT-SKIP] "
                f"role={role} recipient={responder}",
                flush=True,
            )
            return

        # The C reply's start_bst is the original REQUESTER BASE location.
        self._save_base_reply_position(packet, origin, "REPLY_C")

        raw = self.redis.get(
            f"lora:orders:received:{origin}:{packet.pkt_id}"
        )

        sent_raw = self.redis.get(
            f"lora:orders:reply_sent:{reply_id}"
        )

        if not raw or not sent_raw:
            print(
                f"[ORDER-RECEIPT-DROP] unknown ASK/reply={reply_id}",
                flush=True,
            )
            return

        try:
            original, sent = json.loads(raw), json.loads(sent_raw)
            requested_qty = int(original["requested_qty"])
            sent_qty = int(sent["accepted_qty"])

        except (
            TypeError,
            ValueError,
            KeyError,
            json.JSONDecodeError,
        ):
            print(
                f"[ORDER-RECEIPT-DROP] malformed mapping={reply_id}",
                flush=True,
            )
            return

        if (
            str(original.get("received_by")) != str(config.OWN_ID)
            or int(original.get("item_no", -1)) != item_no
            or int(sent.get("item_no", -1)) != item_no
            or sent_qty != received_qty
            or received_qty > requested_qty
        ):
            print(
                f"[ORDER-RECEIPT-DROP] mismatched reply={reply_id}",
                flush=True,
            )
            return

        record = {
            "source": "LORA_ORDER_RECEIPT",
            "ask_pkt_id": packet.pkt_id,
            "reply_id": reply_id,
            "reply_seq": seq36,
            "offer_id": sent["offer_id"],
            "order_id": f"lora-{packet.pkt_id}",
            "origin_node": origin,
            "received_by": str(config.OWN_ID),
            "item_code": original["item_code"],
            "item_no": item_no,
            "requested_qty": requested_qty,
            "received_qty": received_qty,
            "received_at": time.time(),
        }

        serialized = json.dumps(record, ensure_ascii=False)
        key = f"lora:orders:receipt_received:{reply_id}"

        if not self.redis.set(key, serialized, nx=True):
            print(
                f"[ORDER-RECEIPT-DUP] reply={reply_id}",
                flush=True,
            )
            return

        self.redis.lpush(
            "lora:orders:receipts",
            serialized,
        )

        self.redis.ltrim(
            "lora:orders:receipts",
            0,
            999,
        )

        print(
            f"[ORDER-RECEIPT-RECEIVED] reply={reply_id} "
            f"item={original['item_code']} qty={received_qty} "
            f"from={origin} base={config.OWN_ID}",
            flush=True,
        )


    # ============================================================
    # 海岸巡視：物体検出通知（新規）
    # ============================================================

    def _handle_detection(self, packet: Packet) -> None:
        """
        DETECTIONパケットを受信する。

        BASE:
            検出情報をRedisに保存する。

        RELAY:
            TTL限定で中継する。

        MOBILE:
            他ノードの検出通知は処理しない。
        """

        if packet.data_id not in ("PERS", "CRAK", "TREE"):
            print(
                f"[DETECTION-DROP] invalid data={packet.data_id!r}",
                flush=True,
            )
            return

        role = getattr(config, "NODE_ROLE", None)

        if role == "BASE":
            self._save_detection(packet)

        elif role == "RELAY":
            self._forward_monitor_position(packet)

        else:
            print(
                f"[DETECTION-SKIP] "
                f"role={role} id={packet.pkt_id}",
                flush=True,
            )


    # ============================================================
    # 検出通知を基地局側Redisへ保存（新規）
    # ============================================================

    def _save_detection(self, packet: Packet) -> None:
        """
        検出ノードのBST-IDを緯度経度へ復元して保存する。

        座標は物体そのものの位置ではなく、
        検出したノードの位置である。
        """

        node_id = packet.pkt_id.split("-", 1)[0]

        if not node_id or "-" not in packet.pkt_id:
            print(
                f"[DETECTION-DROP] invalid packet id={packet.pkt_id!r}",
                flush=True,
            )
            return

        try:
            lon, lat, _, _ = BSTIDDecoder.decode(
                packet.start_bst,
                packet.start_bit_len,
            )

            lat = float(lat)
            lon = float(lon)

            if not (
                math.isfinite(lat)
                and math.isfinite(lon)
            ):
                raise ValueError("non-finite position")

            if not (-90 <= lat <= 90 and -180 <= lon <= 180):
                raise ValueError("out-of-range position")

        except Exception as exc:
            print(
                f"[DETECTION-DROP] "
                f"invalid BST id={packet.pkt_id}: {exc}",
                flush=True,
            )
            return

        record = {
            "event_id": packet.pkt_id,
            "node_id": node_id,
            "lat": lat,
            "lon": lon,
            "bst_id_int": str(packet.start_bst),
            "bst_bit_len": packet.start_bit_len,
            "detected_type": {
                "PERS": "person",
                "CRAK": "crack",
                "TREE": "tree",
            }[packet.data_id],
            "received_at": time.time(),
            "source": "LORA_DETECTION",
        }

        serialized = json.dumps(record)

        key = f"lora:detections:received:{packet.pkt_id}"

        # 同じ検出通知を複数回登録しない
        if not self.redis.set(
            key,
            serialized,
            nx=True,
        ):
            return

        self.redis.lpush(
            "lora:detections:received",
            serialized,
        )

        self.redis.ltrim(
            "lora:detections:received",
            0,
            999,
        )

        self.redis.publish(
            "event:coastal:detection_received",
            serialized,
        )

        print(
            f"[DETECTION-RECEIVED] "
            f"id={packet.pkt_id} "
            f"node={node_id} "
            f"lat={lat:.8f} "
            f"lon={lon:.8f}",
            flush=True,
        )


    # ============================================================
    # 監視用POS・DETECTIONの中継
    # ============================================================

    def _forward_monitor_position(self, packet: Packet) -> None:
        """
        POS/DETECTIONパケットをTTL限定で中継する。

        重複排除はhandle_packet()で既に実施されている。
        pkt_id・start_bstは変更せず、TTLだけ1減らす。
        """

        if not packet.can_forward():
            print(
                f"[MONITOR-NO-FORWARD] id={packet.pkt_id} "
                f"ttl={packet.ttl}",
                flush=True,
            )
            return

        forward_packet = packet.forwarded()

        if forward_packet is None:
            return

        try:
            self._send_packet(forward_packet)

        except Exception as e:
            print(
                f"[MONITOR-FORWARD-ERR] "
                f"id={packet.pkt_id} error={e}",
                flush=True,
            )
            return

        print(
            f"[MONITOR-FORWARD] "
            f"id={forward_packet.pkt_id} "
            f"ttl={packet.ttl}->{forward_packet.ttl} "
            f"start_bst={forward_packet.start_bst}",
            flush=True,
        )


    # ============================================================
    # Forward
    # ============================================================

    def _forward(self, packet: Packet) -> None:
        """
        TTLに加えて位置指向性で中継判断する。

        packet.distance:
            直前の送信ノードからgoalまでの距離[m]

        local_distance:
            自ノードからgoalまでの距離[m]
        """

        if not packet.can_forward():
            return

        # 自ノードからgoalまでの距離
        local_distance = self._distance_to_bst(
            packet.goal_bst,
            packet.goal_bit_len,
        )

        if local_distance is None:

            print(
                f"[DIRECTION-DROP] "
                f"type={packet.msg_type} "
                f"id={packet.pkt_id} "
                f"reason=distance_unavailable",
                flush=True,
            )

            return

        try:
            previous_distance = float(packet.distance)

        except (
            TypeError,
            ValueError,
        ):

            print(
                f"[DIRECTION-DROP] "
                f"type={packet.msg_type} "
                f"id={packet.pkt_id} "
                f"reason=invalid_previous_distance",
                flush=True,
            )

            return

        if previous_distance <= 0.0:

            print(
                f"[DIRECTION-DROP] "
                f"type={packet.msg_type} "
                f"id={packet.pkt_id} "
                f"prev={previous_distance:.2f} "
                f"local={local_distance:.2f} "
                f"reason=invalid_previous_distance",
                flush=True,
            )

            return

        # 最低1mはgoal方向へ前進したノードだけ中継
        min_progress_m = 1.0

        if (
            local_distance + min_progress_m
            >= previous_distance
        ):

            print(
                f"[DIRECTION-DROP] "
                f"type={packet.msg_type} "
                f"id={packet.pkt_id} "
                f"prev={previous_distance:.2f} "
                f"local={local_distance:.2f}",
                flush=True,
            )

            return

        forward_packet = packet.forwarded()

        if forward_packet is None:
            return

        # 次のノードが比較できるように距離を書き換える
        forward_packet.distance = local_distance

        # ASK/REPLYは同一内容を2回送信キューへ登録する。
        # POS/DETはここを通らず、従来どおり1回だけ中継する。
        self._send_packet(
            forward_packet,
            copies=2,
        )

        print(
            f"[DIRECTION-FORWARD] "
            f"type={forward_packet.msg_type} "
            f"id={forward_packet.pkt_id} "
            f"prev={previous_distance:.2f} "
            f"local={local_distance:.2f} "
            f"ttl={forward_packet.ttl} "
            f"copies=2",
            flush=True,
        )


    # ============================================================
    # 自ノード送信Packet登録
    # ============================================================

    def mark_sent(self, packet: Packet) -> None:
        """
        自ノードが生成したPacketを
        Duplicate Suppressionへ登録する。
        """

        self.duplicate_suppressor.is_duplicate(
            self._dedup_message_type(packet),
            packet.pkt_id,
        )


    # ============================================================
    # Business REPLY(P/C) origin BASE position
    # ============================================================

    def _save_base_reply_position(self, packet: Packet, node_id: str, source: str) -> None:
        """Register the true origin BASE. Never use pkt_id prefix for P replies."""
        if getattr(config, "NODE_ROLE", None) != "BASE":
            return
        if not str(node_id).isdecimal():
            return
        try:
            lon, lat, _, _ = BSTIDDecoder.decode(packet.start_bst, packet.start_bit_len)
            lat, lon = float(lat), float(lon)
            if not (math.isfinite(lat) and math.isfinite(lon)
                    and -90 <= lat <= 90 and -180 <= lon <= 180):
                raise ValueError("bad coordinates")
        except (ValueError, TypeError, OverflowError) as exc:
            print(f"[NODE-BASE-POS-SKIP] node={node_id} {exc}", flush=True)
            return
        except Exception as exc:
            print(f"[NODE-BASE-POS-SKIP] decode node={node_id} {exc}", flush=True)
            return
        key = f"{getattr(config, 'REDIS_NODE_PREFIX', 'lora:nodes:')}{node_id}"
        previous = self.redis.get(key)
        try:
            state = json.loads(previous) if previous else {}
            if not isinstance(state, dict):
                state = {}
        except (TypeError, json.JSONDecodeError):
            state = {}
        state.update({
            "node_id": str(node_id), "lat": lat, "lon": lon,
            "bst_id_int": str(packet.start_bst),
            "bst_bit_len": packet.start_bit_len,
            "updated_at": time.time(), "packet_id": packet.pkt_id,
            "source": source, "role": "BASE",
        })
        self.redis.set(key, json.dumps(state))
        print(f"[NODE-BASE-POS] node={node_id} source={source} lat={lat:.8f} lon={lon:.8f}", flush=True)


    # ============================================================
    # ASK送信元位置保存
    # ============================================================

    def _save_sender_position(self, packet: Packet) -> None:
        """
        ASK送信元のBST-IDをlat/lonへ戻し、
        Web表示用のRedisキーへ保存する。
        """

        try:

            lon, lat, _, _ = BSTIDDecoder.decode(
                packet.start_bst,
                packet.start_bit_len,
            )

        except Exception as e:

            print(
                f"[NODE-POS-ERR] BST decode failed: {e}",
                flush=True,
            )

            return

        if lat is None or lon is None:

            print(
                "[NODE-POS-ERR] lat/lon is None",
                flush=True,
            )

            return

        # pkt_id = "0001-20"
        #       ↓
        # node_id = "0001"

        node_id = packet.pkt_id.split(
            "-",
            1,
        )[0]

        node_state = {
            "node_id": node_id,
            "lat": lat,
            "lon": lon,
            "bst_id_int": str(packet.start_bst),
            "bst_bit_len": packet.start_bit_len,
            "updated_at": time.time(),
            "packet_id": packet.pkt_id,
            "source": "ASK",
            "role": "BASE",
        }

        key = f"lora:nodes:{node_id}"

        self.redis.set(
            key,
            json.dumps(node_state)
        )

        print(
            f"[NODE-POSITION] "
            f"node={node_id} "
            f"lat={lat} "
            f"lon={lon}",
            flush=True,
        )


    # ============================================================
    # 移動ノードのREPLY位置通知を基地局で保存
    # ============================================================

    def _save_mobile_position(self, packet: Packet) -> None:
        """
        data_id="POS" のREPLYに含まれるstart_bstを位置へ復元し、
        各基地局のローカルRedisに保存する。

        監視用REPLYのpkt_idは「移動ノードOWN_ID-連番」とする。
        BST-IDを復元した座標であり、生のGPS座標ではない。
        """

        node_id = packet.pkt_id.split("-", 1)[0]

        if not node_id or "-" not in packet.pkt_id:
            print(
                f"[MONITOR-DROP] invalid pkt_id={packet.pkt_id}",
                flush=True,
            )
            return

        try:
            lon, lat, _, _ = BSTIDDecoder.decode(
                packet.start_bst,
                packet.start_bit_len,
            )

            if lat is None or lon is None:
                raise ValueError("decoded coordinates are missing")

            lat = float(lat)
            lon = float(lon)

            if not (-90 <= lat <= 90 and -180 <= lon <= 180):
                raise ValueError("decoded coordinates out of range")

        except (
            ValueError,
            TypeError,
            OverflowError,
        ) as e:
            print(
                f"[MONITOR-DROP] "
                f"invalid position id={packet.pkt_id}: {e}",
                flush=True,
            )
            return

        except Exception as e:
            print(
                f"[MONITOR-DROP] "
                f"BST decode failed id={packet.pkt_id}: {e}",
                flush=True,
            )
            return

        node_state = {
            "node_id": node_id,
            "lat": lat,
            "lon": lon,
            "bst_id_int": str(packet.start_bst),
            "bst_bit_len": packet.start_bit_len,
            "updated_at": time.time(),
            "packet_id": packet.pkt_id,
            "source": "REPLY_POS" if packet.data_id == "POS" else "REPLY_RPOS",
            "role": "MOBILE" if packet.data_id == "POS" else "RELAY",
        }

        prefix = getattr(
            config,
            "REDIS_NODE_PREFIX",
            "lora:nodes:",
        )

        key = f"{prefix}{node_id}"

        # Count only unique monitoring packets.
        count_key = f"lora:monitor:rx_count:{node_id}"
        rx_count = self.redis.incr(count_key)

        node_state["rx_count"] = rx_count

        # Preserve the existing key used by the map/web integration.
        self.redis.set(
            key,
            json.dumps(node_state),
        )

        print(
            f"[MONITOR-REPLY] node={node_id} "
            f"pkt={packet.pkt_id} "
            f"lat={lat:.8f} lon={lon:.8f} "
            f"rx_count={rx_count}",
            flush=True,
        )
