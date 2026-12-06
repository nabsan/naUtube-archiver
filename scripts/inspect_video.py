"""Read one owned video's state without updating it."""
from contextlib import closing
import json
import sys
from nautube_archiver.auth import GoogleOAuth

with closing(GoogleOAuth.from_token_file(sys.argv[1])) as http:
    response = http.request('GET', 'https://www.googleapis.com/youtube/v3/videos',
                            params={'part': 'snippet,status,processingDetails', 'id': sys.argv[2]})
    print('HTTP', response.status_code)
    payload = response.json()
    for video in payload.get('items', []):
        print(json.dumps({'id': video['id'], 'channel': video.get('snippet', {}).get('channelId'),
                          'title': video.get('snippet', {}).get('title'),
                          'status': video.get('status'),
                          'processing': video.get('processingDetails', {}).get('processingStatus')},
                         ensure_ascii=False))
    if not payload.get('items'):
        print('No accessible video returned')
