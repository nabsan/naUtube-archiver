import json
import sys
from google.oauth2.credentials import Credentials
from google.auth.transport.requests import AuthorizedSession

with AuthorizedSession(Credentials.from_authorized_user_file(sys.argv[1])) as http:
    response = http.get('https://www.googleapis.com/youtube/v3/videos',
                        params={'part': 'status', 'id': 'zvMiVUKd0Ic'}, timeout=60)
    payload = response.json()
    print(json.dumps({'http': response.status_code,
        'error': payload.get('error'),
        'status': payload.get('items', [{}])[0].get('status')}, ensure_ascii=False))
