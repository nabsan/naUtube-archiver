"""Explicit one-video private/audience update, using authorized credentials."""
import json
import sys
from google.oauth2.credentials import Credentials
from google.auth.transport.requests import AuthorizedSession

credentials = Credentials.from_authorized_user_file(sys.argv[1])
with AuthorizedSession(credentials) as http:
    endpoint = 'https://www.googleapis.com/youtube/v3/videos'
    response = http.get(endpoint, params={'part': 'snippet,status', 'id': sys.argv[2]}, timeout=60)
    if response.status_code != 200:
        raise SystemExit(f'Read HTTP {response.status_code}')
    items = response.json().get('items', [])
    if len(items) != 1 or items[0].get('snippet', {}).get('channelId') != 'UCyU-y5n9KgFCav1ufQT0hqQ':
        raise SystemExit('Expected owned video not found')
    previous = items[0].get('status', {})
    status = {key: previous[key] for key in ('license', 'embeddable', 'publicStatsViewable',
              'containsSyntheticMedia') if key in previous}
    status.update(privacyStatus='private', selfDeclaredMadeForKids=False)
    # Restore the documented pre-update values for this initial pilot.
    if sys.argv[2] == 'aTtQp95i3HE':
        status.update(embeddable=True, publicStatsViewable=True)
    response = http.put(endpoint, params={'part': 'status'},
                        json={'id': sys.argv[2], 'status': status}, timeout=60)
    print('Update HTTP', response.status_code)
    if response.status_code != 200:
        error = response.json().get('error', {})
        print(json.dumps({'reasons': [item.get('reason') for item in error.get('errors', [])]}))
        raise SystemExit(1)
    check = http.get(endpoint, params={'part': 'status', 'id': sys.argv[2]}, timeout=60)
    print('Verify HTTP', check.status_code)
    print(json.dumps({'id': sys.argv[2], 'status': check.json().get('items', [{}])[0].get('status')}))
