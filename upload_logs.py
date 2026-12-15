#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Snapshot/upload SQLite TX+RX logs, then prune only rows in verified snapshot.

Existing TX_LOG_* settings and Google Apps Script upload format stay unchanged.
The uploaded .db contains packet_logs (TX) and rx_packet_logs (RX).
"""
import argparse
import base64
from contextlib import closing
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
import tempfile
import urllib.request
from zoneinfo import ZoneInfo

BASE = Path(__file__).resolve().parent


def config_value(config, key, default=None):
    return os.getenv(key) or getattr(config, key, default)


def get_config():
    import config
    node = str(getattr(config, "OWN_ID", getattr(config, "NODE_ID", ""))).strip()
    if not re.fullmatch(r"\d{1,12}", node):
        raise ValueError("config.py の OWN_ID / NODE_ID が不正です")
    db_path = Path(config_value(config, "TX_LOG_DB_PATH", BASE / "tx_logs.db")).expanduser()
    if not db_path.is_absolute():
        db_path = BASE / db_path
    url = str(config_value(config, "TX_LOG_UPLOAD_URL", "")).strip()
    secret = str(config_value(config, "TX_LOG_UPLOAD_SECRET", "")).strip()
    return node, db_path, url, secret


def existing_tables(db):
    return {row[0] for row in db.execute(
        "SELECT name FROM sqlite_master WHERE type='table'"
    )}


def backup(source, dest):
    if not source.is_file():
        raise FileNotFoundError("ログDBがありません: " + str(source))
    # SQLite's backup API captures the two tables and WAL consistently.
    with closing(sqlite3.connect(
        f"file:{source.as_posix()}?mode=ro", uri=True, timeout=20,
    )) as live:
        with closing(sqlite3.connect(dest)) as saved:
            live.backup(saved)
            if saved.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                raise RuntimeError("バックアップの整合性検査に失敗")
            tables = existing_tables(saved)
            if "packet_logs" not in tables:
                raise RuntimeError("packet_logs テーブルがありません")
            tx_count, tx_max = saved.execute(
                "SELECT COUNT(*), COALESCE(MAX(id), 0) FROM packet_logs"
            ).fetchone()
            if "rx_packet_logs" in tables:
                rx_count, rx_max = saved.execute(
                    "SELECT COUNT(*), COALESCE(MAX(id), 0) FROM rx_packet_logs"
                ).fetchone()
            else:
                rx_count = rx_max = 0
            return tx_count, tx_max, rx_count, rx_max


def upload(url, secret, day, node, path):
    data = path.read_bytes()
    checksum = hashlib.sha256(data).hexdigest()
    body = json.dumps({
        "secret": secret,
        "day": day,
        "node": node,
        "sha256": checksum,
        "data": base64.b64encode(data).decode("ascii"),
    }).encode("utf-8")
    if len(body) > 30 * 1024 * 1024:
        raise RuntimeError("DBが大きすぎます（この方式は小容量の実験ログ用です）")
    req = urllib.request.Request(
        url,
        data=body,
        headers={"Content-Type": "text/plain; charset=utf-8"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=120) as response:
        result = json.loads(response.read(1024 * 1024).decode("utf-8"))
    if (result.get("ok") is not True or result.get("sha256") != checksum
            or result.get("size") != len(data)):
        raise RuntimeError("アップロード完了を検証できません: " + str(result))
    if not re.fullmatch(re.escape(day + "_" + node) + r"(?:_\d{2,4})?\.db", result.get("name", "")):
        raise RuntimeError("サーバーのファイル名が不正です")
    if not result.get("id"):
        raise RuntimeError("Google DriveのファイルIDを確認できません")
    return result


def prune(source, tx_cutoff, rx_cutoff):
    # AUTOINCREMENT IDs prevent replaying the same ID after pruning.
    with sqlite3.connect(source, timeout=20) as db:
        db.execute("PRAGMA busy_timeout = 20000")
        db.execute("BEGIN IMMEDIATE")
        tables = existing_tables(db)
        tx_deleted = db.execute(
            "DELETE FROM packet_logs WHERE id <= ?", (tx_cutoff,)
        ).rowcount
        tx_remaining = db.execute("SELECT COUNT(*) FROM packet_logs").fetchone()[0]
        if "rx_packet_logs" in tables:
            rx_deleted = db.execute(
                "DELETE FROM rx_packet_logs WHERE id <= ?", (rx_cutoff,)
            ).rowcount
            rx_remaining = db.execute("SELECT COUNT(*) FROM rx_packet_logs").fetchone()[0]
        else:
            rx_deleted = rx_remaining = 0
        db.commit()
    return tx_deleted, tx_remaining, rx_deleted, rx_remaining


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--local-only", action="store_true", help="送信も元DB削除もしない")
    parser.add_argument("--no-vacuum", action="store_true", help="容量縮小を省略")
    args = parser.parse_args()
    node, source, url, secret = get_config()
    if not args.local_only and (
        not url.startswith("https://script.google.com/macros/s/")
        or not url.endswith("/exec") or not secret
    ):
        raise ValueError("TX_LOG_UPLOAD_URL と TX_LOG_UPLOAD_SECRET を設定してください")

    day = datetime.now(ZoneInfo("Asia/Tokyo")).strftime("%m%d")
    folder = BASE / "tx_backups"  # Retain existing backup folder name.
    folder.mkdir(exist_ok=True)
    lock_path = folder / ".upload.lock"
    fd = os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    try:
        os.write(fd, str(os.getpid()).encode("ascii"))
        os.close(fd)
        fd = -1
        with tempfile.NamedTemporaryFile(
            prefix=day + "_" + node + "_", suffix=".db", dir=folder, delete=False,
        ) as temp:
            local = Path(temp.name)
        try:
            tx_count, tx_max, rx_count, rx_max = backup(source, local)
            print(f"[SNAPSHOT] TX={tx_count} RX={rx_count} "
                  f"tx_max_id={tx_max} rx_max_id={rx_max} file={local}")
            if args.local_only:
                print("[LOCAL-ONLY] 元DBは変更していません")
                return 0
            if tx_count + rx_count == 0:
                local.unlink(missing_ok=True)
                print("[UPLOAD-SKIP] 新しいTX/RXログがありません")
                return 0
            result = upload(url, secret, day, node, local)
            print("[UPLOAD-OK]", result["name"], "Drive file ID:", result["id"])
            tx_deleted, tx_remain, rx_deleted, rx_remain = prune(source, tx_max, rx_max)
            print(f"[PRUNE] TX deleted={tx_deleted} remaining={tx_remain}; "
                  f"RX deleted={rx_deleted} remaining={rx_remain}")
            local.unlink(missing_ok=True)
            if not args.no_vacuum:
                try:
                    with sqlite3.connect(source, timeout=5, isolation_level=None) as db:
                        db.execute("PRAGMA busy_timeout=5000")
                        db.execute("VACUUM")
                except sqlite3.Error as exc:
                    print("[WARN] VACUUM skipped:", exc)
            print("[DONE]")
            return 0
        except Exception:
            print("[SAFE] アップロードの検証前はログを削除しません。"
                  " PRUNE後の失敗については[PRUNE]行を確認してください。")
            print("[SAFE] スナップショット:", local)
            raise
    finally:
        if fd >= 0:
            os.close(fd)
        lock_path.unlink(missing_ok=True)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:
        print("[ERROR]", type(exc).__name__, exc, file=sys.stderr)
        if isinstance(exc, FileExistsError):
            print("tx_backups/.upload.lock が残っている場合は、"
                  "他のアップロードが動いていないことを確認して削除してください。", file=sys.stderr)
        sys.exit(1)
