"""Usage: python scripts/finalize_drafts.py <draft-list.txt>."""
import hashlib
import argparse
import json
import os
from pathlib import Path
import re
import sys
import time
from datetime import datetime, timezone
from google.oauth2.credentials import Credentials
from google.auth.transport.requests import AuthorizedSession

ROOT = Path('F:/youtube_archiver_root')
CHANNEL = 'UCyU-y5n9KgFCav1ufQT0hqQ'
API = 'https://www.googleapis.com/youtube/v3/videos'


def print_quota_reset_hint(reasons):
    if set(reasons) & {'quotaExceeded', 'dailyLimitExceeded'}:
        print('Quota resets at midnight Pacific Time (PT); in December, this is 17:00 Japan Standard Time (JST).', flush=True)


def read_entries(path):
    result = {}
    for line_number, line in enumerate(path.read_text(encoding='utf-8-sig').splitlines(), 1):
        match = re.search(r'https://youtu\.be/([\w-]{11})(?:\s|$)', line)
        if not match and re.fullmatch(r'[\w-]{11}', line.strip()):
            result.setdefault(line.strip(), line_number)
        elif match:
            result.setdefault(match[1], line_number)
    return result


def read_ids(path):
    return list(read_entries(path))


def select_ids(path, skip=0, limit=None):
    if skip < 0 or (limit is not None and limit < 1):
        raise ValueError('skip must be >= 0 and limit must be >= 1')
    ids = read_ids(path)
    return ids[skip:] if limit is None else ids[skip:skip + limit]


def main(path, skip=0, limit=None):
    ids = select_ids(path, skip, limit)
    source_lines = read_entries(path)
    if not ids:
        raise RuntimeError('No video IDs in input')
    directory = ROOT / 'logs' / 'draft_finalize'
    directory.mkdir(parents=True, exist_ok=True)
    key = hashlib.sha256(str(path.resolve()).encode()).hexdigest()[:16]
    journal = directory / f'{key}.jsonl'
    lock = directory / 'running.lock'
    descriptor = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    os.close(descriptor)
    try:
        events = [json.loads(line) for line in journal.read_text().splitlines()] if journal.exists() else []
        completed = {e['id'] for e in events if e['state'] == 'verified_unlisted'}
        pending = {e['id'] for e in events if e['state'] == 'public_intent'} - completed
        with journal.open('a', encoding='utf-8') as output:
            def record(video_id, state):
                output.write(json.dumps({'time': datetime.now(timezone.utc).isoformat(), 'id': video_id, 'state': state}) + '\n')
                output.flush()
                os.fsync(output.fileno())
                print(video_id, state, flush=True)

            with AuthorizedSession(Credentials.from_authorized_user_file(ROOT / 'config/token_editor.json')) as http:
                def read(video_id):
                    for retry in range(3):
                        response = http.get(API, params={'part': 'snippet,status', 'id': video_id}, timeout=60)
                        if response.status_code < 400:
                            break
                        try:
                            reasons = [item.get('reason') for item in response.json().get('error', {}).get('errors', [])]
                        except ValueError:
                            reasons = []
                        print('Read API error', response.status_code, reasons, flush=True)
                        print_quota_reset_hint(reasons)
                        if set(reasons) & {'quotaExceeded', 'dailyLimitExceeded', 'insufficientPermissions'}:
                            response.raise_for_status()
                        if retry < 2:
                            time.sleep(15 * (retry + 1))
                    response.raise_for_status()
                    items = response.json().get('items', [])
                    if len(items) != 1 or items[0]['snippet']['channelId'] != CHANNEL:
                        raise RuntimeError('Owned video not found')
                    return items[0]

                def update(video_id, status, snippet=None):
                    body = {'id': video_id, 'status': status}
                    if snippet is not None:
                        body['snippet'] = snippet
                    response = http.put(API, params={'part': 'snippet,status' if snippet is not None else 'status'}, json=body, timeout=60)
                    if response.status_code >= 400:
                        try:
                            reasons = [item.get('reason') for item in response.json().get('error', {}).get('errors', [])]
                        except ValueError:
                            reasons = []
                        print('API error', response.status_code, reasons, flush=True)
                        print_quota_reset_hint(reasons)
                    response.raise_for_status()

                def restore(video_id, status):
                    status['privacyStatus'] = 'unlisted'
                    for retry in range(3):
                        try:
                            update(video_id, status)
                            return
                        except Exception:
                            record(video_id, 'restore_failed')
                            if retry == 2:
                                raise
                            time.sleep(10 * (retry + 1))

                # Recover unfinished public-intent IDs before any new publication.
                for video_id in list(dict.fromkeys([*sorted(pending), *ids])):
                    if video_id in completed:
                        continue
                    started = time.monotonic()
                    line_number = source_lines.get(video_id, 'not in current input')
                    action = 'Recovering unlisted' if video_id in pending else 'Processing'
                    print(f'{action}: {path} line {line_number} | id={video_id} | reading current title...', flush=True)
                    video = read(video_id)
                    title = json.dumps(video['snippet'].get('title', ''), ensure_ascii=False)
                    action = 'About to restore unlisted' if video_id in pending else 'About to finalize public -> unlisted'
                    print(f'{action}: line {line_number} | id={video_id} | title={title}', flush=True)
                    status = {k: video['status'][k] for k in ('license', 'embeddable', 'publicStatsViewable', 'containsSyntheticMedia') if k in video['status']}
                    status.update(selfDeclaredMadeForKids=False)
                    snippet = {k: video['snippet'][k] for k in ('title', 'description', 'tags', 'categoryId', 'defaultLanguage', 'defaultAudioLanguage') if k in video['snippet']}
                    if video_id not in pending and 'defaultAudioLanguage' not in snippet:
                        raise RuntimeError('Audio language absent; refusing implicit metadata change')
                    if video_id not in pending:
                        record(video_id, 'public_intent')
                        try:
                            status['privacyStatus'] = 'public'
                            update(video_id, status, snippet)
                            time.sleep(3)
                        finally:
                            # Restore even after an ambiguous response or Ctrl+C.
                            restore(video_id, status)
                    else:
                        restore(video_id, status)
                    for attempt in range(6):
                        if read(video_id)['status'].get('privacyStatus') == 'unlisted':
                            record(video_id, 'verified_unlisted')
                            break
                        time.sleep(5)
                    else:
                        raise RuntimeError('Unlisted verification failed; STOP and inspect video')
                    time.sleep(max(0, 30 - (time.monotonic() - started)))
    finally:
        lock.unlink()


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('path', type=Path)
    parser.add_argument('--skip', type=int, default=0, help='Number of leading IDs to skip')
    parser.add_argument('--limit', type=int, help='Maximum selected IDs')
    parser.add_argument('--preview', action='store_true', help='Print selection without API calls or writes')
    args = parser.parse_args()
    if args.preview:
        for number, video_id in enumerate(select_ids(args.path, args.skip, args.limit), args.skip + 1):
            print(number, video_id)
    else:
        main(args.path, args.skip, args.limit)
