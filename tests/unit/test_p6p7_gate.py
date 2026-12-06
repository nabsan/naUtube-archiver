import json
import os
from pathlib import Path
import socket
import sqlite3
import subprocess
import webbrowser

import pytest

from nautube_archiver import cli


CHANNEL = "UC" + "A" * 22
APPROVAL = "APPROVE-ONE-VIDEO-PLAN"
CONFIRM = "PRIVATE-ONE-VIDEO"


@pytest.fixture
def layout(tmp_path, capsys):
    root = tmp_path / "archive"
    assert cli.main(["--root", str(root), "init"]) == 0
    capsys.readouterr()
    return root


@pytest.fixture
def configured(layout):
    path = layout / "config" / "config.yaml"
    original = path.read_bytes()
    path.write_bytes(original.replace(
        b"channel_id: null", f"channel_id: {CHANNEL}".encode()
    ).replace(b"made_for_kids: null", b"made_for_kids: false"))
    return layout


def snapshot(root):
    return {
        p.relative_to(root): (p.stat().st_mtime_ns, p.read_bytes())
        for p in root.rglob("*") if p.is_file()
    }


def invoke(root, *args):
    return cli.main(["--root", str(root), *args])


def pilot(root, *args):
    return invoke(root, "pilot-plan", "--expected-channel", CHANNEL,
                  "--approval-token", APPROVAL, "--confirm", CONFIRM, *args)


def forbid_external_operations(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("An offline gate attempted an external or mutating operation")

    for module, names in (
        (socket, ("socket", "create_connection")),
        (subprocess, ("Popen",)),
        (sqlite3, ("connect",)),
        (webbrowser, ("open",)),
        (Path, ("mkdir", "rename", "replace", "unlink", "write_bytes", "write_text")),
    ):
        for name in names:
            monkeypatch.setattr(module, name, forbidden)


def test_preflight_inventory_is_repeatable_without_opening_credential_or_media_files(
    layout, capsys, monkeypatch
):
    (layout / "config" / "token.json").write_bytes(b"synthetic credential sentinel")
    (layout / "income" / "clip.mp4").write_bytes(b"synthetic media sentinel")
    before = snapshot(layout)
    original_open = Path.open
    opened = []

    def config_only(path, *args, **kwargs):
        assert path.parent == layout / "config"
        assert path.name in {"config.yaml", "categories.yaml"}
        opened.append(path.name)
        return original_open(path, *args, **kwargs)

    with monkeypatch.context() as protected:
        forbid_external_operations(protected)
        protected.setattr(Path, "open", config_only)
        assert invoke(layout, "preflight") == 0
        first = capsys.readouterr()
        assert invoke(layout, "preflight") == 0
        assert capsys.readouterr() == first
    result = json.loads(first.out)
    assert first.err == ""
    assert result["phase"] == "P6" and result["live_ready"] is False
    assert result["checks"]["root_layout"] == "validated"
    assert result["checks"]["interpreter"] == "supported"
    assert result["checks"]["config"] == "validated"
    assert result["checks"]["configured_channel"] == "missing"
    assert {"live_approval", "configured_channel", "channel_identity", "audience", "oauth",
            "authenticated_channel", "production_write_permissions", "live_capability"} <= set(
        result["unmet"]
    )
    assert opened == ["config.yaml", "categories.yaml"] * 2
    assert snapshot(layout) == before


def test_preflight_reports_missing_layout_and_does_not_probe_production(tmp_path, capsys, monkeypatch):
    assert invoke(tmp_path / "missing", "preflight") == 0
    missing = json.loads(capsys.readouterr().out)
    assert {"root_layout", "config"} <= set(missing["unmet"])

    def forbidden(path):
        pytest.fail("Access attempted for production path")

    monkeypatch.setattr(cli, "_local_path", forbidden)
    monkeypatch.setattr(cli, "require_directory", forbidden)
    monkeypatch.setattr(cli, "load_config", forbidden)
    assert invoke(r"F:\Synthetic-Do-Not-Access", "preflight") == 0
    excluded = json.loads(capsys.readouterr().out)
    assert excluded["checks"]["root_layout"] == "invalid_or_excluded"


@pytest.mark.parametrize(("options", "reason"), [
    ([], "explicit_plan_approval_required"),
    (["--approval-token", APPROVAL], "second_private_confirmation_required"),
    (["--confirm", CONFIRM], "explicit_plan_approval_required"),
    (["--approval-token", "synthetic-unapproved-secret", "--confirm", CONFIRM],
     "explicit_plan_approval_required"),
])
def test_pilot_approval_is_required_before_layout_access(configured, capsys, monkeypatch, options, reason):
    def forbidden(*args):
        pytest.fail("Pilot inspected a layout before receiving approval")

    monkeypatch.setattr(cli, "_preflight", forbidden)
    assert invoke(configured, "pilot-plan", "--expected-channel", CHANNEL,
                  "--candidate", "clip.mp4", *options) == 3
    captured = capsys.readouterr()
    assert reason in json.loads(captured.out)["reasons"]
    assert captured.err == ""
    assert "synthetic-unapproved-secret" not in captured.out
    assert APPROVAL not in captured.out


@pytest.mark.parametrize("selection", [
    [],
    ["--candidate", "clip.mp4", "--candidate", "other.mp4"],
    ["--candidate", "clip.mp4", "--candidate", "clip.mp4"],
    ["--candidate", "../clip.mp4"],
    ["--candidate", "/clip.mp4"],
    ["--candidate", r"F:\clip.mp4"],
    ["--candidate", r"nested\clip.mp4"],
    ["--candidate", "nested//clip.mp4"],
    ["--candidate", "clip.mp4:alternate.mp4"],
    ["--candidate", "CON.mp4"],
])
def test_pilot_refuses_missing_multiple_or_unsafe_selections(configured, capsys, selection):
    assert pilot(configured, *selection) == 3
    result = json.loads(capsys.readouterr().out)
    assert result["reasons"] == ["exactly_one_safe_relative_candidate_required"]


@pytest.mark.parametrize("name", ["missing.mp4", "text.txt", "directory.mp4", "linked.mp4"])
def test_pilot_requires_a_regular_eligible_unlinked_file(configured, capsys, name):
    income = configured / "income"
    (income / "text.txt").write_bytes(b"synthetic text")
    (income / "directory.mp4").mkdir()
    source = income / "clip.mp4"
    source.write_bytes(b"synthetic media")
    os.link(source, income / "linked.mp4")
    assert pilot(configured, "--candidate", name) == 3
    assert json.loads(capsys.readouterr().out)["mode"] == "refused"


def test_pilot_checks_channel_and_rejects_nonprivate_configured_resources(configured, capsys):
    (configured / "income" / "clip.mp4").write_bytes(b"synthetic media")
    args = ("pilot-plan", "--approval-token", APPROVAL, "--confirm", CONFIRM, "--candidate", "clip.mp4")
    assert invoke(configured, *args, "--expected-channel", "UC" + "B" * 22) == 3
    assert "channel_identity" in json.loads(capsys.readouterr().out)["reasons"]

    path = configured / "config" / "config.yaml"
    baseline = path.read_bytes()
    for privacy_index in (0, 1):
        sections = baseline.split(b"privacy_status: private")
        sections[privacy_index] += b"privacy_status: public" + sections.pop(privacy_index + 1)
        path.write_bytes(b"privacy_status: private".join(sections))
        assert invoke(configured, *args, "--expected-channel", CHANNEL) == 3
        assert "config" in json.loads(capsys.readouterr().out)["reasons"]


def test_pilot_plan_selects_one_candidate_repeatably_and_keeps_live_stop(configured, capsys, monkeypatch):
    nested = configured / "income" / "nested"
    nested.mkdir()
    (nested / "selected.MOV").write_bytes(b"synthetic media")
    (configured / "income" / "unselected.mp4").write_bytes(b"synthetic media")
    before = snapshot(configured)
    forbid_external_operations(monkeypatch)

    for _ in range(2):
        assert pilot(configured, "--candidate", "nested/selected.MOV") == 0
        output = capsys.readouterr()
        assert output.err == ""
        if _ == 0:
            first_output = output.out
        assert output.out == first_output
        assert APPROVAL not in output.out and CONFIRM not in output.out
        assert str(configured) not in output.out
        result = json.loads(output.out)
        assert result["mode"] == "plan_only" and result["live_ready"] is False
        assert result["candidate"] == "nested/selected.MOV"
        assert result["video_privacy"] == result["playlist_privacy"] == "private"
        assert result["live_approval_required"] is True

    assert invoke(configured, "run", "--max-files", "1") == 3
    assert snapshot(configured) == before


def test_malformed_pilot_arguments_do_not_echo_supplied_token(configured, capsys):
    assert invoke(configured, "pilot-plan", "--approval-token", "--unknown=synthetic-secret-value") == 3
    captured = capsys.readouterr()
    assert json.loads(captured.out)["reasons"] == ["invalid_pilot_arguments"]
    assert "synthetic-secret-value" not in captured.out + captured.err
