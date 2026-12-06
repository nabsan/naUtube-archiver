"""Import local completed pilot evidence without remote mutations."""
import hashlib
import json
from pathlib import Path
import sqlite3
import sys


def main(root):
    records = []
    for journal in sorted((root / 'config').glob('pilot-upload*.jsonl')):
        rows = [json.loads(line) for line in journal.read_text(encoding='utf-8').splitlines() if line.strip()]
        intent = next((row for row in rows if row.get('state') == 'intent'), None)
        video = next((row['video_id'] for row in reversed(rows) if row.get('video_id')), None)
        if not intent or not video:
            continue
        source = (root / 'done' / intent['candidate']).resolve()
        if not source.is_relative_to((root / 'done').resolve()) or not source.is_file():
            raise RuntimeError('Completed source missing or outside done')
        if source.stat().st_size != intent['total']:
            raise RuntimeError('Completed source size mismatch')
        with source.open('rb') as stream:
            digest = hashlib.file_digest(stream, 'sha256').hexdigest()
        records.append((intent['channel_id'], digest, video))
    with sqlite3.connect(root / 'config/live_content_history.db') as db:
        db.execute('CREATE TABLE IF NOT EXISTS uploaded_content (channel TEXT NOT NULL, sha256 TEXT NOT NULL, video_id TEXT NOT NULL, PRIMARY KEY(channel, sha256))')
        db.execute('CREATE TABLE IF NOT EXISTS historical_video_ids (channel TEXT NOT NULL, sha256 TEXT NOT NULL, video_id TEXT NOT NULL, PRIMARY KEY(channel, sha256, video_id))')
        db.executemany('INSERT OR IGNORE INTO uploaded_content VALUES (?, ?, ?)', records)
        db.executemany('INSERT OR IGNORE INTO historical_video_ids VALUES (?, ?, ?)', records)
        assert db.execute('PRAGMA integrity_check').fetchone()[0] == 'ok'
        print(json.dumps({'content_count': db.execute('SELECT COUNT(*) FROM uploaded_content').fetchone()[0], 'historical_video_count': db.execute('SELECT COUNT(*) FROM historical_video_ids').fetchone()[0], 'integrity': 'ok'}))


if __name__ == '__main__':
    main(Path(sys.argv[1]).resolve())
