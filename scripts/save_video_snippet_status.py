"""Save existing writable metadata and private audience state for one video."""
import json
import sys
from google.oauth2.credentials import Credentials
from google.auth.transport.requests import AuthorizedSession

video_id = sys.argv[3] if len(sys.argv) > 3 else 'aTtQp95i3HE'
privacy = sys.argv[2] if len(sys.argv) > 2 else 'private'
if privacy not in ('private', 'unlisted', 'public'):
    raise SystemExit('Invalid privacy setting')
with AuthorizedSession(Credentials.from_authorized_user_file(sys.argv[1])) as http:
    endpoint = 'https://www.googleapis.com/youtube/v3/videos'
    response = http.get(endpoint, params={'part': 'snippet,status', 'id': video_id}, timeout=60)
    response.raise_for_status()
    items = response.json().get('items', [])
    if len(items) != 1 or items[0]['snippet']['channelId'] != 'UCyU-y5n9KgFCav1ufQT0hqQ':
        raise SystemExit('Owned video not found')
    original = items[0]
    snippet = {key: original['snippet'][key] for key in
               ('title', 'description', 'tags', 'categoryId', 'defaultLanguage', 'defaultAudioLanguage')
               if key in original['snippet']}
    if len(sys.argv) > 4:
        print(json.dumps({'previousCategoryId': snippet.get('categoryId'), 'newCategoryId': sys.argv[4]}))
        if snippet.get('categoryId') == sys.argv[4]:
            raise SystemExit('Category already matches; snippet change would not occur')
        snippet['categoryId'] = sys.argv[4]
    if len(sys.argv) > 5:
        snippet['title'] = (snippet['title'] + ' ' + sys.argv[5])[:100]
    if 'defaultAudioLanguage' not in snippet:
        raise SystemExit('defaultAudioLanguage absent: refusing implicit language change')
    status = {key: original['status'][key] for key in
              ('license', 'embeddable', 'publicStatsViewable', 'containsSyntheticMedia')
              if key in original['status']}
    status.update(privacyStatus=privacy, selfDeclaredMadeForKids=False)
    response = http.put(endpoint, params={'part': 'snippet,status'},
                        json={'id': video_id, 'snippet': snippet, 'status': status}, timeout=60)
    print('Update HTTP', response.status_code)
    if response.status_code != 200:
        print(json.dumps({'reasons': [x.get('reason') for x in response.json().get('error', {}).get('errors', [])]}))
        raise SystemExit(1)
    check = http.get(endpoint, params={'part': 'snippet,status', 'id': video_id}, timeout=60)
    check.raise_for_status()
    result = check.json()['items'][0]
    print(json.dumps({'id': video_id, 'title': result['snippet']['title'], 'status': result['status']}, ensure_ascii=False))
