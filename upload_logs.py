#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Back up local LoRa TX logs to one Google Drive folder, then prune uploaded rows.

Requires rclone remote 'gdrive:' already configured for the user running this
script. Run manually after experiments with Wi-Fi/network connectivity.
"""

from __future__ import annotations

import argparse
from datetime import datetime
import fcntl
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from urllib.parse import quote
from zoneinfo import ZoneInfo

BASE_DIR = Path(__file__).resolve().parent
DEFAULT_FOLDER_ID = "1BTVFp389UKR3ds_HyAZ7DavEfxmAmyu0"


def read_config():
    try:
        import config
    except ImportError as exc:
        raise RuntimeError("config.pyが見つかりません。raw_daemon.pyと同じフォルダに置いてください。") from exc
    node = str(getattr(config, "OWN_ID", getattr(config, "NODE_ID", ""))).strip()
    if not re.fullmatch(r"[0-9]{1,12}", node):
        raise ValueError(f"不正なノードID: {node!r}")
    source = Path(getattr(config, "TX_LOG_DB_PATH", BASE_DIR / "tx_logs.db")).expanduser()
    if not source.is_absolute():
        source = BASE_DIR / source
    remote = str(getattr(config, "TX_LOG_GDRIVE_REMOTE", "gdrive:")).strip().rstrip("/")
    if not re.fullmatch(r"[A-Za-z0-9_-]+:(?:[A-Za-z0-9_/-]*)", remote) or ".." in remote:
        raise ValueError(f"不正なrclone remote: {remote!r}")
    folder_id = str(getattr(config, "TX_LOG_GDRIVE_FOLDER_ID", DEFAULT_FOLDER_ID)).strip()
    if not re.fullmatch(r"[A-Za-z0-9_-]+", folder_id):
        raise ValueError("不正なGoogle DriveフォルダID")
    return node, source, remote, folder_id


def run_rclone(args, folder_id, timeout=180):
    return subprocess.run(
        ["rclone", *args, "--drive-root-folder-id", folder_id],
        check=True, text=True, capture_output=True, timeout=timeout,
    )


def snapshot(source: Path, target: Path):
    if not source.is_file():
        raise FileNotFoundError(f"TXログDBが見つかりません: {source}")
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".tx_snapshot_", suffix=".db", dir=target.parent)
    os.close(fd)
    temporary = Path(tmp)
    try:
        uri = "file:" + quote(str(source.resolve()), safe="/") + "?mode=ro"
        with sqlite3.connect(uri, uri=True, timeout=15) as live:
            with sqlite3.connect(temporary) as saved:
                live.backup(saved)
                if saved.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                    raise RuntimeError("SQLiteスナップショットの整合性チェックに失敗")
                tables = {r[0] for r in saved.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                if "packet_logs" not in tables:
                    raise RuntimeError("packet_logsテーブルがありません")
                row_count, maximum_id = saved.execute(
                    "SELECT COUNT(*), COALESCE(MAX(id), 0) FROM packet_logs"
                ).fetchone()
        os.replace(temporary, target)
        return row_count, maximum_id
    finally:
        temporary.unlink(missing_ok=True)


def remote_names(remote: str, folder_id: str):
    result = run_rclone(["lsf", remote, "--files-only"], folder_id)
    return set(result.stdout.splitlines())


def pick_name(day, node, existing):
    stem = f"{day}_{node}"
    for serial in range(1, 10000):
        name = f"{stem}.db" if serial == 1 else f"{stem}_{serial:02d}.db"
        if name not in existing:
            return name
    raise RuntimeError("同日の連番ファイルが多すぎます")


def prune_uploaded(source: Path, maximum_id: int):
    # AUTOINCREMENT on packet_logs.id prevents ID reuse after deletion.
    with sqlite3.connect(source, timeout=15) as db:
        db.execute("PRAGMA busy_timeout = 15000")
        db.execute("BEGIN IMMEDIATE")
        deleted = db.execute("DELETE FROM packet_logs WHERE id <= ?", (maximum_id,)).rowcount
        db.commit()
        remaining = db.execute("SELECT COUNT(*) FROM packet_logs").fetchone()[0]
    return deleted, remaining


def compact_db(source: Path):
    # Safe after delete; other writers may briefly wait, or VACUUM can fail.
    try:
        with sqlite3.connect(source, timeout=3, isolation_level=None) as db:
            db.execute("PRAGMA busy_timeout = 3000")
            db.execute("VACUUM")
            db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        return True
    except sqlite3.Error as exc:
        print(f"[TX-COMPACT-WARN] 容量縮小を省略しました: {exc}", flush=True)
        return False


def main():
    parser = argparse.ArgumentParser(description="TXログをDriveへ保存後、アップロード済みレコードのみ削除")
    parser.add_argument("--date", help="ファイル名の日付 MMDD（省略時は日本時間の当日）")
    parser.add_argument("--local-only", action="store_true", help="ローカルコピーのみ（Drive送信・削除なし）")
    parser.add_argument("--no-vacuum", action="store_true", help="削除後のVACUUMを実施しない")
    args = parser.parse_args()
    try:
        node, source, remote, folder_id = read_config()
        day = args.date or datetime.now(ZoneInfo("Asia/Tokyo")).strftime("%m%d")
        if not re.fullmatch(r"\d{4}", day):
            raise ValueError("日付はMMDD形式で指定してください")
        datetime.strptime(str(datetime.now(ZoneInfo("Asia/Tokyo")).year) + day, "%Y%m%d")
        backup_dir = BASE_DIR / "tx_backups"
        backup_dir.mkdir(parents=True, exist_ok=True)

        # Prevent concurrent instances on this same machine from racing.
        with (backup_dir / ".upload.lock").open("a+") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            if not args.local_only and not shutil.which("rclone"):
                raise RuntimeError("rcloneが見つかりません。sudo apt install rclone を実行してください")
            existing = remote_names(remote, folder_id) if not args.local_only else set()
            existing.update(p.name for p in backup_dir.glob("*.db"))
            name = pick_name(day, node, existing)
            local_file = backup_dir / name
            rows, maximum_id = snapshot(source, local_file)
            print(f"[TX-SNAPSHOT] {local_file} count={rows} max_id={maximum_id}", flush=True)
            if args.local_only:
                print("[TX-LOCAL-ONLY] 元DBを変更せず終了", flush=True)
                return 0
            if rows == 0:
                local_file.unlink(missing_ok=True)
                print("[TX-SKIP] 新たに保存するTXログはありません", flush=True)
                return 0

            dest = remote + name if remote.endswith(":") else remote + "/" + name
            print(f"[TX-UPLOAD] {name} → folder_id={folder_id}", flush=True)
            run_rclone(["copyto", str(local_file), dest, "--ignore-existing", "--retries", "2"], folder_id)
            # Make sure the upload is visible at the destination before removing anything.
            names_after = remote_names(remote, folder_id)
            if name not in names_after:
                raise RuntimeError("アップロード後にDriveのファイルを確認できません。元DBは保持します")
            print(f"[TX-UPLOAD-OK] {name}", flush=True)
            deleted, remaining = prune_uploaded(source, maximum_id)
            print(f"[TX-PRUNE] deleted={deleted} remaining={remaining} cutoff_id={maximum_id}", flush=True)
            # Snapshot is already on Drive; do not accumulate local large backups.
            local_file.unlink(missing_ok=True)
            if not args.no_vacuum:
                compact_db(source)
            print("[TX-DONE] Drive保存とアップロード済みログの整理が完了", flush=True)
        return 0
    except (OSError, sqlite3.Error, ValueError, RuntimeError, subprocess.SubprocessError, BlockingIOError) as exc:
        extra = f" ({exc.stderr.strip()})" if isinstance(exc, subprocess.CalledProcessError) and exc.stderr else ""
        print(f"[TX-ERROR] {exc}{extra}", file=sys.stderr, flush=True)
        print("[TX-SAFE] アップロード完了を確認できない場合、元のログは削除しません。", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
