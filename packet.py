# -*- coding: utf-8 -*-

from dataclasses import dataclass, replace
from typing import Optional
import struct


DEFAULT_TTL = 10
BST_BYTES = 10
MAX_PACKET_BYTES = 50

# Wire-only marker for compact REPLY position notifications.
# Application-level msg_type remains "REPLY" and data_id remains "POS".
POS_REPLY_TYPE_BYTE = 2

# Coastal patrol detection notification.
DETECTION_TYPE_BYTE = 3

# Detection category is appended as one byte in the compact DETECTION frame.
# Legacy 3-byte-type frames without a category remain decodable as "DET".
DETECTION_CATEGORY_CODES = {"PERS": 1, "CRAK": 2, "TREE": 3}
DETECTION_CODE_CATEGORIES = {v: k for k, v in DETECTION_CATEGORY_CODES.items()}


@dataclass
class Packet:
    msg_type: str
    pkt_id: str

    goal_bst: int
    goal_bit_len: int

    start_bst: int
    start_bit_len: int

    data_id: str

    ttl: int = DEFAULT_TTL
    distance: float = 0.0


    # ============================================================
    # Binary encode
    # ============================================================

    def encode(self) -> bytes:

        # Compact binary format for REPLY/POS and DETECTION.
        # Layout: type(1), pkt_id_len(1), pkt_id(variable),
        #         start_bit_len(1), start_bst(10), ttl(1).
        # goal_bst, goal_bit_len, data_id and distance are omitted on wire.
        if (self.msg_type == "REPLY" and self.data_id == "POS") or (
            self.msg_type == "DETECTION" and self.data_id in ("DET", *DETECTION_CATEGORY_CODES)
        ):
            pkt_id_bytes = self.pkt_id.encode("utf-8")

            if not 1 <= len(pkt_id_bytes) <= 255:
                raise ValueError("invalid pkt_id length")

            if not 0 <= self.start_bit_len <= BST_BYTES * 8:
                raise ValueError("invalid start_bit_len")

            if not 0 <= self.start_bst < (1 << (BST_BYTES * 8)):
                raise ValueError("invalid start_bst")

            if not 0 <= self.ttl <= 255:
                raise ValueError("ttl must be 0-255")

            packet = (
                bytes([
                    POS_REPLY_TYPE_BYTE
                    if self.msg_type == "REPLY"
                    else DETECTION_TYPE_BYTE,
                    len(pkt_id_bytes),
                ])
                + pkt_id_bytes
                + bytes([self.start_bit_len])
                + self.start_bst.to_bytes(BST_BYTES, "big")
                + bytes([self.ttl])
            )

            if self.msg_type == "DETECTION" and self.data_id != "DET":
                packet += bytes([DETECTION_CATEGORY_CODES[self.data_id]])

            if len(packet) > MAX_PACKET_BYTES:
                raise ValueError(
                    f"Packet too large: {len(packet)} bytes"
                )

            return packet

        if self.msg_type == "ASK":
            type_byte = 0

        elif self.msg_type == "REPLY":
            type_byte = 1

        else:
            raise ValueError(
                f"Unknown message type: {self.msg_type}"
            )


        pkt_id_bytes = self.pkt_id.encode("utf-8")
        data_id_bytes = self.data_id.encode("utf-8")


        if len(pkt_id_bytes) > 255:
            raise ValueError("pkt_id too long")

        if len(data_id_bytes) > 255:
            raise ValueError("data_id too long")


        if not 0 <= self.goal_bit_len <= 120:
            raise ValueError("invalid goal_bit_len")

        if not 0 <= self.start_bit_len <= 120:
            raise ValueError("invalid start_bit_len")


        if not 0 <= self.ttl <= 255:
            raise ValueError("ttl must be 0-255")


        packet = bytearray()


        # message type
        packet += struct.pack(
            ">B",
            type_byte
        )


        # packet ID
        packet += struct.pack(
            ">B",
            len(pkt_id_bytes)
        )

        packet += pkt_id_bytes


        # data ID
        packet += struct.pack(
            ">B",
            len(data_id_bytes)
        )

        packet += data_id_bytes


        # goal BST-ID
        packet += struct.pack(
            ">B",
            self.goal_bit_len
        )

        packet += self.goal_bst.to_bytes(
            BST_BYTES,
            byteorder="big"
        )


        # start BST-ID
        packet += struct.pack(
            ">B",
            self.start_bit_len
        )

        packet += self.start_bst.to_bytes(
            BST_BYTES,
            byteorder="big"
        )


        # TTL
        packet += struct.pack(
            ">B",
            self.ttl
        )


        # previous-node -> goal distance
        packet += struct.pack(
            ">f",
            self.distance
        )


        if len(packet) > MAX_PACKET_BYTES:
            raise ValueError(
                f"Packet too large: "
                f"{len(packet)} bytes"
            )


        return bytes(packet)


    # ============================================================
    # Binary decode
    # ============================================================

    @classmethod
    def decode(
        cls,
        data: bytes
    ) -> Optional["Packet"]:

        try:
            if not data or len(data) > MAX_PACKET_BYTES:
                return None

            # Compact REPLY/POS (2) and DETECTION (3).
            if data[0] in (
                POS_REPLY_TYPE_BYTE,
                DETECTION_TYPE_BYTE,
            ):
                if len(data) < 15:
                    return None

                pkt_id_len = data[1]

                if pkt_id_len < 1:
                    return None
                is_detection = data[0] == DETECTION_TYPE_BYTE
                legacy_size = 14 + pkt_id_len
                if is_detection:
                    if len(data) not in (legacy_size, legacy_size + 1):
                        return None
                elif len(data) != legacy_size:
                    return None

                pkt_id = data[
                    2:2 + pkt_id_len
                ].decode("utf-8")

                offset = 2 + pkt_id_len

                start_bit_len = data[offset]

                if start_bit_len > BST_BYTES * 8:
                    return None

                start_bst = int.from_bytes(
                    data[
                        offset + 1:
                        offset + 1 + BST_BYTES
                    ],
                    "big"
                )

                ttl = data[legacy_size - 1]
                detection_data_id = "DET"
                if is_detection and len(data) == legacy_size + 1:
                    detection_data_id = DETECTION_CODE_CATEGORIES.get(data[-1])
                    if detection_data_id is None:
                        return None

                return cls(
                    msg_type=(
                        "DETECTION"
                        if is_detection
                        else "REPLY"
                    ),
                    pkt_id=pkt_id,
                    goal_bst=0,
                    goal_bit_len=0,
                    start_bst=start_bst,
                    start_bit_len=start_bit_len,
                    data_id=(
                        detection_data_id
                        if is_detection
                        else "POS"
                    ),
                    ttl=ttl,
                    distance=0.0,
                )

            offset = 0


            # ----------------------------
            # type
            # ----------------------------

            type_byte = data[offset]
            offset += 1

            if type_byte == 0:
                msg_type = "ASK"

            elif type_byte == 1:
                msg_type = "REPLY"

            else:
                return None


            # ----------------------------
            # packet ID
            # ----------------------------

            pkt_id_len = data[offset]
            offset += 1

            pkt_id = data[
                offset:
                offset + pkt_id_len
            ].decode("utf-8")

            offset += pkt_id_len


            # ----------------------------
            # data ID
            # ----------------------------

            data_id_len = data[offset]
            offset += 1

            data_id = data[
                offset:
                offset + data_id_len
            ].decode("utf-8")

            offset += data_id_len


            # ----------------------------
            # goal BST
            # ----------------------------

            goal_bit_len = data[offset]
            offset += 1

            goal_bst = int.from_bytes(
                data[
                    offset:
                    offset + BST_BYTES
                ],
                byteorder="big"
            )

            offset += BST_BYTES


            # ----------------------------
            # start BST
            # ----------------------------

            start_bit_len = data[offset]
            offset += 1

            start_bst = int.from_bytes(
                data[
                    offset:
                    offset + BST_BYTES
                ],
                byteorder="big"
            )

            offset += BST_BYTES


            # ----------------------------
            # TTL
            # ----------------------------

            ttl = data[offset]
            offset += 1


            # ----------------------------
            # distance
            # ----------------------------

            distance = struct.unpack_from(
                ">f",
                data,
                offset
            )[0]

            offset += 4


            # 余計なbyteがあった場合も異常扱い
            if offset != len(data):
                return None


            return cls(
                msg_type=msg_type,
                pkt_id=pkt_id,
                goal_bst=goal_bst,
                goal_bit_len=goal_bit_len,
                start_bst=start_bst,
                start_bit_len=start_bit_len,
                data_id=data_id,
                ttl=ttl,
                distance=distance,
            )


        except (
            ValueError,
            IndexError,
            UnicodeDecodeError,
            struct.error,
        ):
            return None


    # ============================================================
    # Forward
    # ============================================================

    def can_forward(self) -> bool:
        return self.ttl > 0


    def forwarded(
        self,
        distance: Optional[float] = None,
    ) -> Optional["Packet"]:

        if not self.can_forward():
            return None


        new_distance = (
            self.distance
            if distance is None
            else distance
        )


        return replace(
            self,
            ttl=self.ttl - 1,
            distance=new_distance,
        )


# ================================================================
# Packet constructors
# ================================================================

def make_ask_packet(
    pkt_id: str,
    goal_bst: int,
    goal_bit_len: int,
    start_bst: int,
    start_bit_len: int,
    data_id: str,
    ttl: int = DEFAULT_TTL,
    distance: float = 0.0,
) -> Packet:

    return Packet(
        msg_type="ASK",
        pkt_id=pkt_id,

        goal_bst=goal_bst,
        goal_bit_len=goal_bit_len,

        start_bst=start_bst,
        start_bit_len=start_bit_len,

        data_id=data_id,

        ttl=ttl,
        distance=distance,
    )


def make_reply_packet(
    pkt_id: str,
    goal_bst: int,
    goal_bit_len: int,
    start_bst: int,
    start_bit_len: int,
    data_id: str,
    ttl: int = DEFAULT_TTL,
    distance: float = 0.0,
) -> Packet:

    return Packet(
        msg_type="REPLY",
        pkt_id=pkt_id,

        goal_bst=goal_bst,
        goal_bit_len=goal_bit_len,

        start_bst=start_bst,
        start_bit_len=start_bit_len,

        data_id=data_id,

        ttl=ttl,
        distance=distance,
    )
