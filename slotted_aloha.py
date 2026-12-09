# -*- coding: utf-8 -*-
"""Randomized Slotted ALOHA: one TX opportunity per frame.

Every node independently selects one of the frame's slots at the beginning
of each frame. No fixed TX_SLOT configuration is required.
"""
import random

from time_utils import now_sec


class SlottedAloha:
    def __init__(
        self,
        frame_sec: float,
        slot_sec: float,
        guard_sec: float,
        enabled: bool = True,
        tx_slot: int = None,  # legacy argument accepted but not used
        tx_start_window_sec: float = None,
    ):
        self.enabled = enabled
        self.frame_sec = float(frame_sec)
        self.slot_sec = float(slot_sec)
        self.guard_sec = float(guard_sec)

        if self.frame_sec <= 0 or self.slot_sec <= 0:
            raise ValueError("FRAME_SEC and SLOT_SEC must be > 0")
        slots = self.frame_sec / self.slot_sec
        self.num_slots = round(slots)
        if abs(slots - self.num_slots) > 1e-9:
            raise ValueError("FRAME_SEC must be divisible by SLOT_SEC")
        if self.guard_sec < 0 or 2 * self.guard_sec >= self.slot_sec:
            raise ValueError("invalid TX_GUARD_SEC")

        # Optional restriction to the first part of the slot. None means
        # only the ordinary start/end guard times are enforced.
        if tx_start_window_sec is not None:
            self.tx_start_window_sec = float(tx_start_window_sec)
            if not 0 < self.tx_start_window_sec <= self.slot_sec - 2 * self.guard_sec:
                raise ValueError("invalid TX_START_WINDOW_SEC")
        else:
            self.tx_start_window_sec = None

        self._random = random.SystemRandom()
        self.current_frame = None
        self.tx_slot = None
        self.sent_frame = None

    def _update_frame(self, now: float) -> None:
        frame_no = int(now // self.frame_sec)
        if frame_no == self.current_frame:
            return
        self.current_frame = frame_no
        self.tx_slot = self._random.randrange(self.num_slots)
        print(
            f"[ALOHA] frame={frame_no} tx_slot={self.tx_slot}/{self.num_slots - 1} mode=random",
            flush=True,
        )

    def can_transmit(self) -> bool:
        if not self.enabled:
            return True
        now = now_sec()
        self._update_frame(now)
        if self.sent_frame == self.current_frame:
            return False
        elapsed = now - self.current_frame * self.frame_sec
        current_slot = int(elapsed // self.slot_sec)
        if current_slot != self.tx_slot:
            return False
        offset = elapsed - current_slot * self.slot_sec
        if offset < self.guard_sec or offset >= self.slot_sec - self.guard_sec:
            return False
        if self.tx_start_window_sec is not None:
            if offset >= self.guard_sec + self.tx_start_window_sec:
                return False
        return True

    def mark_transmitted(self) -> None:
        self.sent_frame = self.current_frame

    def status(self) -> dict:
        now = now_sec()
        self._update_frame(now)
        elapsed = now - self.current_frame * self.frame_sec
        return {
            "frame": self.current_frame,
            "current_slot": int(elapsed // self.slot_sec),
            "tx_slot": self.tx_slot,
            "num_slots": self.num_slots,
        }
