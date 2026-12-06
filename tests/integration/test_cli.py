import json
from pathlib import Path
import socket
import sqlite3
import subprocess
import sys
import webbrowser

import pytest

from nautube_archiver import cli
from nautube_archiver.cli import main
from nautube_archiver.config import load_config


@pytest.fixture
def tree(tmp_path):
    root = tmp_path / "root"
    income = root / "incoming"
    assert main(["--income", str(income), "init"]) == 0
    config = root / "config/config.yaml"
    config.write_bytes(config.read_bytes().replace(b"stable_seconds: 120", b"stable_seconds: 0"))
    return root, income


def snapshot(root):
    return {
        path.relative_to(root).as_posix(): (
            path.stat().st_mtime_ns, None if path.is_dir() else path.read_bytes()
        )
        for path in [root, *root.rglob("*")]
    }


def test_cli_preview_read_only_and_deterministic(tree, capsys, monkeypatch):
    root, income = tree
    nested = income / "dance" / "祭り"
    nested.mkdir(parents=True)
    (nested / "Z.MOV").write_bytes(b"media")
    (income / "a.mp4").write_bytes(b"media")
    (income / "ignored.txt").touch()
    (income / "metadata.yaml").write_text("title_prefix: ignored")
    (nested / "Z.MOV.metadata.yaml").write_text("tags: [ignored]")
    before = snapshot(root)
    capsys.readouterr()

    def forbidden(*args, **kwargs):
        pytest.fail("Offline preview attempted an external or mutating operation")

    for module, names in (
        (socket, ("socket", "create_connection")), (subprocess, ("Popen",)),
        (sqlite3, ("connect",)), (webbrowser, ("open",)),
        (Path, ("mkdir", "rename", "replace", "unlink", "write_bytes", "write_text")),
    ):
        for name in names:
            monkeypatch.setattr(module, name, forbidden)

    args = ["--root", str(root), "--income", str(income), "run", "--dry-run"]
    assert main(args) == 0
    first = capsys.readouterr().out
    assert main(args) == 0
    assert capsys.readouterr().out == first
    payload = json.loads(first)
    candidates = payload["candidates"]
    assert [item["path"] for item in candidates] == ["a.mp4", "dance/祭り/Z.MOV"]
    assert all(item["video_privacy"] == item["playlist_privacy"] == "private" for item in candidates)
    assert candidates[1]["title"] == "Z" and candidates[1]["category"] == "dance"
    assert len(candidates[1]["warnings"]) == 2
    assert len(payload["readiness_diagnostics"]) == 2
    assert str(root) not in first
    assert snapshot(root) == before


def test_init_repeatable_and_nonclobbering(tree):
    root, income = tree
    config = root / "config/config.yaml"
    config.write_bytes(b"preexisting synthetic data")
    before = snapshot(root)
    assert main(["--income", str(income), "init"]) == 0
    assert snapshot(root) == before


def test_init_preflight_preserves_existing_tree(tmp_path):
    (tmp_path / "error").touch()
    before = snapshot(tmp_path)
    assert main(["--root", str(tmp_path), "init"]) == 2
    assert snapshot(tmp_path) == before


def test_missing_and_conflicting_paths_are_not_created(tmp_path):
    root = tmp_path / "missing"
    assert main(["--root", str(root), "run", "--dry-run"]) == 2
    assert main(["--root", str(root), "--income", str(tmp_path / "other"), "init"]) == 2
    assert main(["--root", str(root), "--income", str(tmp_path / "other"), "auth"]) == 2
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("command", ["auth", "run", "reconcile", "retry"])
def test_live_commands_stop_without_touching_paths(tmp_path, command):
    root = tmp_path / "missing"
    assert main(["--root", str(root), command]) == 3
    assert not root.exists()


@pytest.mark.parametrize("command", ["doctor", "status"])
def test_local_status_labels_deferred_checks(tree, capsys, command):
    root, income = tree
    before = snapshot(root)
    capsys.readouterr()
    assert main(["--income", str(income), command]) == 0
    result = json.loads(capsys.readouterr().out)
    assert not result["live_ready"]
    assert {"OAuth", "authenticated channel identity", "SQLite state"} <= set(
        result["deferred_checks"]
    )
    assert snapshot(root) == before


def test_module_entry_point(tree):
    _, income = tree
    result = subprocess.run(
        [sys.executable, "-B", "-m", "nautube_archiver", "--income", str(income),
         "run", "--dry-run"], capture_output=True, text=True, check=True
    )
    assert json.loads(result.stdout)["candidates"] == []


def test_skips_real_junction_and_rejects_linked_ancestor(tree, tmp_path, capsys):
    root, income = tree
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "outside.mp4").touch()
    alias = income / "alias"
    if sys.platform == "win32":
        import _winapi
        _winapi.CreateJunction(str(outside), str(alias))
    else:
        alias.symlink_to(outside, target_is_directory=True)
    capsys.readouterr()
    assert main(["--income", str(income), "run", "--dry-run"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["candidates"] == []
    assert result["warnings"] == [{"path": "alias", "reason": "entry unavailable or linked"}]
    assert main(["--root", str(alias / "child"), "init"]) == 2
    assert not (outside / "child").exists()


@pytest.mark.parametrize("options", [
    ["--root", ""], ["--root", " \t"], ["--income", ""], ["--income", " \t"],
    ["--root", "root", "--income", "other/input"],
])
def test_invalid_paths_leave_cwd_untouched(tmp_path, monkeypatch, options):
    cwd = tmp_path / "cwd"
    cwd.mkdir()
    monkeypatch.chdir(cwd)
    before = snapshot(tmp_path)
    assert main([*options, "init"]) == 2
    assert snapshot(tmp_path) == before


@pytest.mark.parametrize("tag", ["bool", "timestamp", "int", "float"])
def test_cli_sanitizes_invalid_tagged_scalar(tree, tag):
    root, income = tree
    (root / "config/config.yaml").write_text(f"youtube: !!{tag} synthetic-marker")
    result = subprocess.run(
        [sys.executable, "-B", "-m", "nautube_archiver", "--income", str(income),
         "run", "--dry-run"], capture_output=True, text=True, check=False
    )
    assert result.returncode == 2
    assert "Invalid or unavailable config.yaml" in result.stderr
    assert "synthetic-marker" not in result.stdout + result.stderr
    assert "Traceback" not in result.stdout + result.stderr



def test_init_write_failure_leaves_no_partial_config_and_can_retry(tmp_path, monkeypatch):
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    target = config_dir / "config.yaml"
    categories = config_dir / "categories.yaml"
    user_categories = b"categories:\n  dance: {}\n"
    categories.write_bytes(user_categories)

    real_temporary_file = cli.tempfile.NamedTemporaryFile

    class InterruptedWrite:
        def __init__(self, **kwargs):
            self.handle = real_temporary_file(**kwargs)
            self.name = self.handle.name

        def __enter__(self):
            self.handle.__enter__()
            return self

        def __exit__(self, *args):
            return self.handle.__exit__(*args)

        def write(self, data):
            self.handle.write(data[:10])
            self.handle.flush()
            assert Path(self.name).read_bytes() == data[:10]
            assert not target.exists()
            raise OSError("injected failure after a partial write")

    args = ["--root", str(tmp_path), "init"]
    with monkeypatch.context() as patch:
        patch.setattr(cli.tempfile, "NamedTemporaryFile", InterruptedWrite)
        assert main(args) == 1

    assert set(config_dir.iterdir()) == {categories}
    assert categories.read_bytes() == user_categories
    assert main(args) == 0
    config, _ = load_config(config_dir)
    assert config["youtube"]["privacy_status"] == "private"
    assert categories.read_bytes() == user_categories
    assert set(config_dir.iterdir()) == {categories, target}


def test_init_preserves_a_racing_destination_and_unrelated_temp(tmp_path, monkeypatch):
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    target = config_dir / "config.yaml"
    unrelated = config_dir / ".init-unrelated"
    unrelated.write_bytes(b"another writer's data")

    real_link = cli.os.link
    racing_content = b"synthetic racing destination"
    published = []

    def link(source, destination):
        assert source.parent == config_dir
        assert source != unrelated
        if destination == target:
            assert not target.exists()
            with target.open("xb") as handle:
                handle.write(racing_content)
        published.append(destination.name)
        real_link(source, destination)

    monkeypatch.setattr(cli.os, "link", link)
    assert main(["--root", str(tmp_path), "init"]) == 0
    categories = config_dir / "categories.yaml"
    assert published == ["config.yaml", "categories.yaml"]
    assert target.read_bytes() == racing_content
    assert unrelated.read_bytes() == b"another writer's data"
    assert set(config_dir.iterdir()) == {target, categories, unrelated}
