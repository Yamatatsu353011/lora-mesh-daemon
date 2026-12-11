#!/usr/bin/env python3
"""Manual SQLite TX log backup/upload using a shared Google Apps Script URL.

Set TX_LOG_UPLOAD_URL and TX_LOG_UPLOAD_SECRET in config.py or environment.
No pip packages or rclone required. Compatible with Windows and Raspberry Pi.
"""
import argparse
import base64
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
    node = str(getattr(config, 'OWN_ID', getattr(config, 'NODE_ID', ''))).strip()
    if not re.fullmatch(r'\d{1,12}', node):
        raise ValueError('config.py の OWN_ID / NODE_ID が不正です')
    db_path = Path(config_value(config, 'TX_LOG_DB_PATH', BASE / 'tx_logs.db')).expanduser()
    if not db_path.is_absolute():
        db_path = BASE / db_path
    url = str(config_value(config, 'TX_LOG_UPLOAD_URL', '')).strip()
    secret = str(config_value(config, 'TX_LOG_UPLOAD_SECRET', '')).strip()
    return node, db_path, url, secret


def backup(source, dest):
    if not source.is_file():
        raise FileNotFoundError('TXログDBがありません: ' + str(source))

    from contextlib import closing

    # WALモードでも整合性のあるバックアップを作成
    with closing(sqlite3.connect(
        f'file:{source.as_posix()}?mode=ro',
        uri=True,
        timeout=20
    )) as live:
        with closing(sqlite3.connect(dest)) as saved:
            live.backup(saved)

            if saved.execute('PRAGMA quick_check').fetchone()[0] != 'ok':
                raise RuntimeError('バックアップの整合性検査に失敗')

            tables = {
                r[0] for r in saved.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                )
            }

            if 'packet_logs' not in tables:
                raise RuntimeError('packet_logs テーブルがありません')

            return saved.execute(
                'SELECT COUNT(*), COALESCE(MAX(id), 0) FROM packet_logs'
            ).fetchone()


def upload(url, secret, day, node, path):
    data = path.read_bytes()
    checksum = hashlib.sha256(data).hexdigest()
    body = json.dumps({'secret':secret, 'day':day, 'node':node,
                       'sha256':checksum, 'data':base64.b64encode(data).decode('ascii')}).encode('utf-8')
    if len(body) > 30 * 1024 * 1024:
        raise RuntimeError('DBが大きすぎます（この方式は小容量の実験ログ用です）')
    req = urllib.request.Request(url, data=body,
                                 headers={'Content-Type':'text/plain; charset=utf-8'}, method='POST')
    with urllib.request.urlopen(req, timeout=120) as response:
        result = json.loads(response.read(1024 * 1024).decode('utf-8'))
    if result.get('ok') is not True or result.get('sha256') != checksum or result.get('size') != len(data):
        raise RuntimeError('アップロード完了を検証できません: ' + str(result))
    if not re.fullmatch(re.escape(day + '_' + node) + r'(?:_\d{2,4})?\.db', result.get('name', '')):
        raise RuntimeError('サーバーのファイル名が不正です')
    if not result.get('id'):
        raise RuntimeError('Google DriveのファイルIDを確認できません')
    return result


def prune(source, cutoff):
    # The packet_logs.id column must use AUTOINCREMENT to prevent deleted IDs being reused.
    with sqlite3.connect(source, timeout=20) as db:
        db.execute('PRAGMA busy_timeout = 20000')
        db.execute('BEGIN IMMEDIATE')
        deleted = db.execute('DELETE FROM packet_logs WHERE id <= ?', (cutoff,)).rowcount
        db.commit()
        remaining = db.execute('SELECT COUNT(*) FROM packet_logs').fetchone()[0]
    return deleted, remaining


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--local-only', action='store_true', help='送信も元DB削除もしない')
    parser.add_argument('--no-vacuum', action='store_true', help='容量縮小を省略')
    args = parser.parse_args()
    node, source, url, secret = get_config()
    if not args.local_only and (not url.startswith('https://script.google.com/macros/s/') or not url.endswith('/exec') or not secret):
        raise ValueError('TX_LOG_UPLOAD_URL と TX_LOG_UPLOAD_SECRET を設定してください')
    day = datetime.now(ZoneInfo('Asia/Tokyo')).strftime('%m%d')
    folder = BASE / 'tx_backups'
    folder.mkdir(exist_ok=True)
    # Atomic exclusive lock using only Python's standard library.
    lock_path = folder / '.upload.lock'
    fd = os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    try:
        os.write(fd, str(os.getpid()).encode('ascii'))
        os.close(fd)
        fd = -1
        with tempfile.NamedTemporaryFile(prefix=day + '_' + node + '_', suffix='.db', dir=folder, delete=False) as t:
            local = Path(t.name)
        try:
            rows, max_id = backup(source, local)
            print(f'[TX-SNAPSHOT] count={rows}, max_id={max_id}, file={local}')
            if args.local_only:
                print('[TX-LOCAL-ONLY] 元DBは変更していません')
                return 0
            if not rows:
                local.unlink(missing_ok=True)
                print('[TX-SKIP] 新しいTXログがありません')
                return 0
            result = upload(url, secret, day, node, local)
            print('[TX-UPLOAD-OK]', result['name'], 'Drive file ID:', result['id'])
            deleted, remain = prune(source, max_id)
            print(f'[TX-PRUNE] deleted={deleted} remaining={remain} cutoff={max_id}')
            local.unlink(missing_ok=True)
            if not args.no_vacuum:
                try:
                    with sqlite3.connect(source, timeout=5, isolation_level=None) as db:
                        db.execute('PRAGMA busy_timeout=5000')
                        db.execute('VACUUM')
                except sqlite3.Error as ex:
                    print('[TX-WARN] VACUUM skipped:', ex)
            print('[TX-DONE]')
            return 0
        except Exception:
            print('[TX-SAFE] 元のTXログは削除されていません（削除済みならTX-PRUNE行を確認）。')
            print('[TX-SAFE] スナップショットを保持:', local)
            raise
    finally:
        if fd >= 0:
            os.close(fd)
        lock_path.unlink(missing_ok=True)


if __name__ == '__main__':
    try:
        sys.exit(main())
    except Exception as e:
        print('[TX-ERROR]', type(e).__name__, e, file=sys.stderr)
        if isinstance(e, FileExistsError):
            print('前回の異常終了で tx_backups/.upload.lock が残った場合、他プロセスが動いていないことを確認して削除。', file=sys.stderr)
        sys.exit(1)
