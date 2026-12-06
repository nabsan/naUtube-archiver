"""Create a separate OAuth grant for editing existing videos."""
from pathlib import Path
import os
import sys
from google_auth_oauthlib.flow import InstalledAppFlow

directory = Path(sys.argv[1])
target = directory / 'token_editor.json'
if target.exists():
    raise SystemExit('token_editor.json already exists; preserve existing authorization')
flow = InstalledAppFlow.from_client_secrets_file(
    str(directory / 'client_secret.json'),
    scopes=['https://www.googleapis.com/auth/youtube.force-ssl'])
credentials = flow.run_local_server(port=0, open_browser=True)
with target.open('x', encoding='utf-8') as stream:
    stream.write(credentials.to_json())
    stream.flush()
    os.fsync(stream.fileno())
print('Editor authorization saved. Original token.json preserved.')
