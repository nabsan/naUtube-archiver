import io
import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import UUID

import pytest

from nautube_archiver import cli
from nautube_archiver.auth import GoogleOAuth, YOUTUBE_UPLOAD_SCOPES
from nautube_archiver.resumable import Outcome
from nautube_archiver.youtube import LiveYouTube, RequestRejected


CHANNEL = "UC" + "A" * 22
URI = "https://www.googleapis.com/upload/youtube/v3/videos?upload_id=fixture"
NOW = datetime(2026, 12, 3, tzinfo=UTC)
BLOCK = 256 * 1024


def reply(status=200, body=None, **headers):
    return SimpleNamespace(status_code=status, headers=headers, json=lambda: body)


def video(channel=CHANNEL, privacy="private", audience=False):
    return {"id": "fixture-video", "snippet": {"channelId": channel},
            "status": {"privacyStatus": privacy, "madeForKids": audience},
            "processingDetails": {"processingStatus": "succeeded"}}


class HTTP:
    def __init__(self, *responses):
        self.responses = iter(responses)
        self.calls = []

    def request(self, method, url, **options):
        self.calls.append((method, url, options))
        response = next(self.responses)
        if isinstance(response, Exception):
            raise response
        return response

    def close(self):
        pass


def channel(channel_id=CHANNEL):
    return reply(body={"items": [{"id": channel_id}]})


def run(*responses, total=4, **options):
    http = HTTP(*responses)
    checkpoints = []
    adapter = LiveYouTube(CHANNEL, live=True, http_factory=lambda: http, clock=lambda: NOW)
    settings = dict(total=total, title="Fixture", archive_id=str(UUID(int=1)),
                    privacy="private", made_for_kids=False,
                    persist=lambda *items: checkpoints.append(items), chunk_size=BLOCK)
    decision = adapter.upload(io.BytesIO(b"x" * total), **(settings | options))
    return decision, http.calls, checkpoints


def test_verified_upload_and_range_checkpoint():
    result, calls, checkpoints = run(
        channel(), reply(Location=URI), reply(308, Range=f"bytes=0-{BLOCK - 1}"),
        reply(201, video()), reply(body={"items": [video()]}), total=BLOCK + 4,
    )
    assert result.outcome is Outcome.VERIFIED
    assert checkpoints == [(URI, 0, None), (URI, BLOCK, None), (URI, BLOCK + 4, "fixture-video")]
    assert [method for method, _, _ in calls] == ["GET", "POST", "PUT", "PUT", "GET"]
    assert calls[1][2]["json"]["status"] == {
        "privacyStatus": "private", "selfDeclaredMadeForKids": False,
    }
    assert calls[3][2]["headers"]["Content-Range"] == f"bytes {BLOCK}-{BLOCK + 3}/{BLOCK + 4}"


@pytest.mark.parametrize("fields", [{"channel": "other"}, {"privacy": "public"}, {"audience": True}])
@pytest.mark.parametrize("unsafe_insert", [True, False])
def test_unsafe_remote_response(fields, unsafe_insert):
    insert, listing = (video(**fields), video()) if unsafe_insert else (video(), video(**fields))
    result, calls, checkpoints = run(
        channel(), reply(Location=URI), reply(201, insert), reply(body={"items": [listing]}),
    )
    assert result.outcome is Outcome.REJECTED
    assert checkpoints[-1][-1] == "fixture-video"
    assert len(calls) == (3 if unsafe_insert else 4)


def test_pre_insert_gate():
    for options in ({"privacy": "public"}, {"made_for_kids": None}, {"made_for_kids": 0}):
        with pytest.raises(RequestRejected):
            run(**options)
    result, calls, _ = run(channel("other"))
    assert result.outcome is Outcome.REJECTED
    assert [request[0] for request in calls] == ["GET"]
    with pytest.raises(RequestRejected):
        LiveYouTube(CHANNEL, http_factory=lambda: pytest.fail("Factory invoked without live gate"))


def test_resume_queries_offset_and_rejects_regression():
    result, calls, checkpoints = run(channel(), reply(308, Range="bytes=0-1"),
                                     session_uri=URI, saved_offset=3)
    assert result.outcome is Outcome.UNKNOWN
    assert calls[1][2]["headers"]["Content-Range"] == "bytes */4"
    assert calls[1][2]["data"] == b""
    assert not checkpoints
    result, calls, _ = run(channel(), reply(308, Range="bytes=0-2"), reply(201, video()),
                          reply(body={"items": [video()]}), session_uri=URI, saved_offset=2)
    assert result.outcome is Outcome.VERIFIED
    assert calls[2][2]["headers"]["Content-Range"] == "bytes 3-3/4"


def test_retry_after_requires_query_and_stops_media():
    result, calls, _ = run(channel(), reply(Location=URI), reply(503, **{"Retry-After": "120"}),
                          total=BLOCK + 4)
    assert result.outcome is Outcome.QUERY_SESSION
    assert result.query_before_retry and result.retry_at == NOW + timedelta(seconds=120)
    assert len(calls) == 3


@pytest.mark.parametrize("ambiguous", [OSError("fixture"), reply(500), reply(201, {}), reply(404)])
def test_final_ambiguity_never_replays(ambiguous):
    result, calls, checkpoints = run(channel(), reply(Location=URI), ambiguous)
    assert result.outcome is Outcome.UNKNOWN
    assert [request[0] for request in calls] == ["GET", "POST", "PUT"]
    assert checkpoints == [(URI, 0, None)]


def test_oauth_refresh_without_replaying_unauthorized_request():
    events = []

    class Credentials:
        scopes = YOUTUBE_UPLOAD_SCOPES
        granted_scopes = None

        def before_request(self, transport, method, url, headers):
            events.append(method)

        def refresh(self, transport):
            events.append("refresh")

    def load(path, *, scopes):
        assert scopes == YOUTUBE_UPLOAD_SCOPES
        return Credentials()

    session = HTTP(reply(401), reply(308))
    auth = GoogleOAuth.from_token_file("unused-fixture-path", load=load,
                                       refresh_request=object, session_factory=lambda: session)
    assert auth.request("PUT", URI).status_code == 401
    assert events == ["PUT"]
    assert auth.request("PUT", URI).status_code == 308
    assert events == ["PUT", "refresh", "PUT"]
    assert all(options["allow_redirects"] is False for _, _, options in session.calls)


def test_cli_reuses_p7_gate_and_blocks_duplicate_pilot(tmp_path, capsys, monkeypatch):
    args = ["--root", str(tmp_path)]
    assert cli.main(args + ["init"]) == 0
    capsys.readouterr()
    config_dir = tmp_path / "config"
    config = config_dir / "config.yaml"
    config.write_bytes(config.read_bytes().replace(b"channel_id: null", f"channel_id: {CHANNEL}".encode())
                       .replace(b"made_for_kids: null", b"made_for_kids: false"))
    (config_dir / "token.json").touch()
    media = tmp_path / "income" / "clip.mov"
    media.write_bytes(b"test")
    http = HTTP(channel(), reply(Location=URI), OSError("fixture"))
    monkeypatch.setattr(cli.GoogleOAuth, "from_token_file", lambda _: http)
    pilot = args + ["pilot-upload", "--expected-channel", CHANNEL, "--candidate", "clip.mov",
                    "--approval-token", "APPROVE-ONE-VIDEO-PLAN", "--confirm", "PRIVATE-ONE-VIDEO"]
    assert cli.main(pilot) == 3
    assert not http.calls
    capsys.readouterr()
    assert cli.main(pilot + ["--live"]) == 3
    output = capsys.readouterr().out
    assert json.loads(output)["outcome"] == "unknown"
    assert URI not in output
    journal = (config_dir / "pilot-upload.jsonl").read_text()
    assert json.loads(journal.splitlines()[0])["state"] == "intent"
    assert json.loads(journal.splitlines()[1])["offset"] == 0
    assert cli.main(pilot + ["--live"]) == 3
    # Recovery may read channel identity but must never create a new session.
    assert len(http.calls) == 4
    assert sum(method == "POST" for method, _, _ in http.calls) == 1
    assert media.read_bytes() == b"test"


def test_308_retry_after_persists_accepted_offset_before_stopping():
    result, calls, checkpoints = run(
        channel(), reply(Location=URI),
        reply(308, Range=f"bytes=0-{BLOCK - 1}", **{"Retry-After": "120"}),
        total=BLOCK + 4,
    )
    assert result.outcome is Outcome.RETRY_WAIT
    assert result.query_before_retry and result.retry_at == NOW + timedelta(seconds=120)
    assert checkpoints == [(URI, 0, None), (URI, BLOCK, None)]
    assert len(calls) == 3


def test_checkpoint_failure_prevents_media_transfer():
    http = HTTP(channel(), reply(Location=URI))
    adapter = LiveYouTube(CHANNEL, live=True, http_factory=lambda: http)

    def persist(*items):
        assert items == (URI, 0, None)
        raise OSError("synthetic checkpoint failure")

    with pytest.raises(OSError, match="synthetic checkpoint failure"):
        adapter.upload(io.BytesIO(b"test"), total=4, title="Fixture",
                       archive_id=str(UUID(int=1)), privacy="private",
                       made_for_kids=False, persist=persist)
    assert [method for method, _, _ in http.calls] == ["GET", "POST"]
