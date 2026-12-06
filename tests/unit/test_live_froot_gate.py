import json
from pathlib import PureWindowsPath

import pytest

from nautube_archiver import cli
from nautube_archiver.resumable import Outcome, ResponseDecision


CHANNEL = "UC" + "A" * 22
ROOT = r"F:\synthetic-archive"
INCOME = ROOT + r"\income"
APPROVAL = ["--approval-token", "APPROVE-ONE-VIDEO-PLAN"]
CONFIRMATION = ["--confirm", "PRIVATE-ONE-VIDEO"]
CANDIDATE = ["--candidate", "selected.mov"]


@pytest.fixture
def production_alias(tmp_path, monkeypatch, capsys):
    root = tmp_path / "archive"
    assert cli.main(["--root", str(root), "init"]) == 0
    capsys.readouterr()
    config = root / "config" / "config.yaml"
    config.write_bytes(config.read_bytes().replace(
        b"channel_id: null", f"channel_id: {CHANNEL}".encode()
    ).replace(b"made_for_kids: null", b"made_for_kids: false")
        .replace(b"stable_seconds: 120", b"stable_seconds: 0"))
    for filename in ("selected.mov", "other.mov"):
        (root / "income" / filename).write_bytes(b"synthetic")
    resolved = []
    actual_layout = cli.layout_for
    actual_absolute = cli.absolute

    def absolute(value):
        if PureWindowsPath(value).drive.casefold() == "f:":
            return PureWindowsPath(value)
        return actual_absolute(value)

    def layout_for(root_arg, income_arg):
        resolved.append((root_arg, income_arg))
        assert root_arg is not None or income_arg is not None
        assert root_arg is None or PureWindowsPath(root_arg) == PureWindowsPath(ROOT)
        assert income_arg is None or PureWindowsPath(income_arg) == PureWindowsPath(INCOME)
        return actual_layout(root, None)

    def forbidden(*args, **kwargs):
        pytest.fail("Unexpected OAuth load or API construction")

    monkeypatch.setattr(cli, "absolute", absolute)
    monkeypatch.setattr(cli, "layout_for", layout_for)
    monkeypatch.setattr(cli.GoogleOAuth, "from_token_file", forbidden)
    monkeypatch.setattr(cli, "LiveYouTube", forbidden)
    return root, resolved


def run(capsys, command, *arguments, root_args=("--root", ROOT)):
    code = cli.main([*root_args, command, *arguments])
    captured = capsys.readouterr()
    return code, json.loads(captured.out)


def pilot(capsys, *arguments, channel=CHANNEL, **kwargs):
    return run(capsys, "pilot-upload", "--expected-channel", channel, *arguments, **kwargs)


def test_f_stays_excluded_from_preflight_and_plan(production_alias, capsys):
    _, resolved = production_alias
    _, result = run(capsys, "preflight", "--expected-channel", CHANNEL)
    assert result["checks"]["root_layout"] == "invalid_or_excluded"
    code, result = run(capsys, "pilot-plan", "--expected-channel", CHANNEL,
                       *APPROVAL, *CONFIRMATION, *CANDIDATE)
    assert code == 3 and "root_layout" in result["reasons"]
    assert resolved == []


@pytest.mark.parametrize(("args", "reason"), [
    ([*APPROVAL, *CONFIRMATION, *CANDIDATE], "explicit_live_flag_required"),
    (["--live", *CONFIRMATION, *CANDIDATE], "explicit_plan_approval_required"),
    (["--live", *APPROVAL, *CANDIDATE], "second_private_confirmation_required"),
    (["--live", *APPROVAL, *CONFIRMATION, *CANDIDATE, "--candidate", "other.mov"],
     "exactly_one_safe_relative_candidate_required"),
    (["--live", *APPROVAL, *CONFIRMATION, "--candidate", "../other.mov"],
     "exactly_one_safe_relative_candidate_required"),
])
def test_pilot_refuses_before_resolving_f(production_alias, capsys, args, reason):
    _, resolved = production_alias
    code, result = pilot(capsys, *args)
    assert code == 3 and reason in result["reasons"]
    assert resolved == []


@pytest.mark.parametrize("root_args", [("--root", ROOT), ("--income", INCOME),
                                       ("--root", ROOT, "--income", INCOME)])
def test_approved_f_reaches_missing_token_gate(production_alias, capsys, root_args):
    root, resolved = production_alias
    code, result = pilot(capsys, "--live", *APPROVAL, *CONFIRMATION, *CANDIDATE, root_args=root_args)
    assert code == 3 and result["reasons"] == ["live_pilot_stopped_check_local_checkpoint"]
    assert len(resolved) == 1
    assert not (root / "config" / "pilot-upload.jsonl").exists()


def test_f_refuses_wrong_channel_and_nonprivate_settings(production_alias, capsys):
    root, _ = production_alias
    args = ("--live", *APPROVAL, *CONFIRMATION, *CANDIDATE)
    code, result = pilot(capsys, *args, channel="UC" + "B" * 22)
    assert code == 3 and "channel_identity" in result["reasons"]
    config = root / "config" / "config.yaml"
    before = config.read_bytes()
    for index in (0, 1):
        sections = before.split(b"privacy_status: private")
        sections[index] += b"privacy_status: public" + sections.pop(index + 1)
        config.write_bytes(b"privacy_status: private".join(sections))
        code, result = pilot(capsys, *args)
        assert code == 3 and "config" in result["reasons"]


def test_f_pilot_passes_only_selected_media_to_mock_adapter(production_alias, capsys, monkeypatch):
    root, _ = production_alias
    token = root / "config" / "token.json"
    token.touch()
    events = []
    expected_title = cli.preview(root / "income", cli.Path("selected.mov"),
                                 *cli.load_config(root / "config"))["planned_title"]

    class MockHTTP:
        def close(self):
            events.append("closed")

    def load(path):
        assert path == token
        events.append("oauth")
        return MockHTTP()

    class Adapter:
        def __init__(self, channel, *, live, http_factory):
            assert channel == CHANNEL and live is True
            assert isinstance(http_factory(), MockHTTP)
            events.append("adapter")

        def upload(self, stream, *, privacy, made_for_kids, **kwargs):
            assert stream.name == str(root / "income" / "selected.mov")
            assert privacy == "private" and made_for_kids is False
            assert kwargs["title"] == expected_title
            events.append("upload_mock")
            return ResponseDecision(Outcome.VERIFIED, video_id="fixture-video")

    monkeypatch.setattr(cli.GoogleOAuth, "from_token_file", load)
    monkeypatch.setattr(cli, "LiveYouTube", Adapter)

    for command, flags in (("doctor", []), ("status", []), ("run", ["--dry-run"])):
        code, result = run(capsys, command, *flags)
        assert code == 0 and result["live_ready"] is False
    assert cli.main(["--root", ROOT, "run"]) == 3
    capsys.readouterr()
    assert events == []
    assert not (root / "config" / "pilot-upload.jsonl").exists()

    code, result = pilot(capsys, "--live", *APPROVAL, *CONFIRMATION, *CANDIDATE)
    assert code == 0 and result["verified"] is True
    assert events == ["oauth", "adapter", "upload_mock", "closed"]
    intent = json.loads((root / "config" / "pilot-upload.jsonl").read_text().splitlines()[0])
    assert intent["title"] == expected_title
    assert intent["metadata_plan"]["planned_title"] == expected_title


@pytest.mark.parametrize("root_args", [
    ("--root", ROOT, "--income", r"F:\different-archive\income"),
    ("--root", r"F:synthetic-archive"),
])
def test_live_approval_preserves_path_validation(production_alias, capsys, root_args):
    _, resolved = production_alias
    code, result = pilot(capsys, "--live", *APPROVAL, *CONFIRMATION, *CANDIDATE,
                         root_args=root_args)
    assert code == 3 and "root_layout" in result["reasons"]
    assert resolved == []


def test_resumed_session_uses_saved_title_after_sidecar_change(production_alias, capsys, monkeypatch):
    root, _ = production_alias
    (root / "config" / "token.json").touch()
    titles = []

    class MockHTTP:
        def close(self):
            pass

    class Adapter:
        def __init__(self, *args, **kwargs):
            pass

        def upload(self, stream, **kwargs):
            titles.append(kwargs["title"])
            if len(titles) == 1:
                kwargs["persist"]("https://example.invalid/synthetic-session", 0, None)
                return ResponseDecision(Outcome.UNKNOWN)
            assert kwargs["session_uri"] == "https://example.invalid/synthetic-session"
            return ResponseDecision(Outcome.VERIFY_VIDEO, video_id="fixture-video")

        def wait_verified(self, *args):
            return Outcome.VERIFIED

    monkeypatch.setattr(cli.GoogleOAuth, "from_token_file", lambda path: MockHTTP())
    monkeypatch.setattr(cli, "LiveYouTube", Adapter)
    code, _ = pilot(capsys, "--live", *APPROVAL, *CONFIRMATION, *CANDIDATE)
    assert code == 3
    (root / "income" / "metadata.yaml").write_text("title_prefix: Changed", encoding="utf-8")
    code, result = pilot(capsys, "--live", *APPROVAL, *CONFIRMATION, *CANDIDATE)
    assert code == 0 and result["verified"] is True
    assert len(titles) == 2 and titles[0] == titles[1]
    assert not titles[1].startswith("Changed")
