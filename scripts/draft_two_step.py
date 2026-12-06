"""Explicitly authorized public-to-unlisted experiment for one video."""
import json
import sys
import time
from google.oauth2.credentials import Credentials
from google.auth.transport.requests import AuthorizedSession

video_id = 'VMXMFHG4SF4'
with AuthorizedSession(Credentials.from_authorized_user_file(sys.argv[1])) as http:
    endpoint = 'https://www.googleapis.com/youtube/v3/videos'
    response = http.get(endpoint, params={'part': 'snippet,status', 'id': video_id}, timeout=60)
    response.raise_for_status()
    video = response.json()['items'][0]
    if video['snippet']['channelId'] != 'UCyU-y5n9KgFCav1ufQT0hqQ':
        raise SystemExit('Channel mismatch')
    snippet = {key: video['snippet'][key] for key in ('title', 'description', 'tags', 'categoryId', 'defaultLanguage', 'defaultAudioLanguage') if key in video['snippet']}
    if 'defaultAudioLanguage' not in snippet:
        raise SystemExit('Missing audio language; refusing implicit change')
    status = {key: video['status'][key] for key in ('license', 'embeddable', 'publicStatsViewable', 'containsSyntheticMedia') if key in video['status']}
    status.update(privacyStatus='public', selfDeclaredMadeForKids=False)
    first = http.put(endpoint, params={'part': 'snippet,status'}, json={'id': video_id, 'snippet': snippet, 'status': status}, timeout=60)
    print('First update HTTP', first.status_code, flush=True)
    # Even if the first response fails or is ambiguous, restore the requested
    # final visibility with the second update.
    time.sleep(3)
    status['privacyStatus'] = 'unlisted'
    second = http.put(endpoint, params={'part': 'status'}, json={'id': video_id, 'status': status}, timeout=60)
    print('Second update HTTP', second.status_code, flush=True)
    second.raise_for_status()
    check = http.get(endpoint, params={'part': 'status', 'id': video_id}, timeout=60)
    check.raise_for_status()
    print(json.dumps({'id': video_id, 'status': check.json()['items'][0]['status']}))
