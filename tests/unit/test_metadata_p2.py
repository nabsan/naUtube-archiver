import json
from pathlib import Path

import pytest

from nautube_archiver.cli import main
from nautube_archiver.metadata import preview
from nautube_archiver import metadata
from datetime import datetime, timezone
from types import SimpleNamespace


@pytest.fixture
def config():
    return {
        "metadata": {"default_category": "dance", "auto_year_tags": True, "auto_season_tags": True},
        "youtube": {"made_for_kids": None},
        "playlist": {"max_per_video": 2},
    }


@pytest.fixture
def categories():
    return {"dance": {"tags": ["dance", "shared"], "hashtags": ["dance"], "playlists": ["Dance"]}}


def sidecar(income, relative, text):
    path = income / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def test_sidecar_inheritance_and_category_defaults(tmp_path, config, categories):
    sidecar(tmp_path, "metadata.yaml", """
title_prefix: Root
description: Root description
recording_date: 2020-01-02
tags: [shared, ancestor]
playlists: [Root]
""")
    sidecar(tmp_path, "dance/event/metadata.yaml", """
title_prefix: Nearest
description: Nearest description
recording_date: 2021-06-02
tags: [near, shared]
hashtags: [event]
playlists: [Event, Other]
made_for_kids: true
""")
    sidecar(tmp_path, "dance/event/clip.mp4.metadata.yaml", """
title_prefix: Individual
recording_date: 2022-09-03
tags: [first, shared]
hashtags: [event, individual]
made_for_kids: false
""")
    result = preview(tmp_path, Path("dance/event/clip.mp4"), config, categories)
    assert result["title"] == "clip"
    assert result["planned_title"] == "Individual clip"
    assert result["description"] == "Nearest description\n\n#event #individual #dance"
    assert result["recording_date"] == "2022-09-03"
    assert result["recording_date_source"] == "dance/event/clip.mp4.metadata.yaml"
    assert result["tags"] == ["first", "shared", "near", "ancestor", "dance", "2022", "autumn"]
    assert result["made_for_kids"] is False
    assert result["playlists"] == ["Event", "Other"]
    assert "Omitted playlists above the configured limit" in result["metadata_warnings"]
    root_result = preview(tmp_path, Path("clip.mp4"), config, categories)
    assert root_result["planned_title"] == "Root clip"
    assert root_result["tags"] == ["shared", "ancestor", "dance", "2020", "winter"]


def test_explicit_replacement_and_folder_inheritance(tmp_path, config, categories):
    sidecar(tmp_path, "metadata.yaml", "tags: [ancestor]\n")
    sidecar(tmp_path, "dance/event/metadata.yaml", "tags: [nearest]\nreplace: [tags]\n")
    result = preview(tmp_path, Path("dance/event/clip.mp4"), config, categories)
    assert result["tags"] == ["nearest"]
    assert result["description"] == "#dance"


@pytest.mark.parametrize(("filename", "metadata", "expected_date", "source"), [
    ("dance/2024-03-01/clip_2025-01-05.mp4", "", "2025-01-05", "filename"),
    ("dance/2024-03-01/clip.mp4", "", "2024-03-01", "folder"),
    ("dance/2024-03-01/clip_03-04-2025.mp4", "", None, "unknown"),
    ("dance/clip_2024-01-01_2025-01-05.mp4", "", None, "unknown"),
    ("dance/2024-03-01/clip_2025-02-30.mp4", "", None, "unknown"),
    ("dance/plain.mp4", "", None, "unknown"),
    ("dance/2024-03-01/clip.mp4", "recording_date: '03/04/2025'", None, "unknown"),
    ("dance/clip.mp4", "recording_date: '2025-01-05T12:30:00'", None, "unknown"),
    ("dance/clip.mp4", "recording_date: '2025-01-05T12:30:00+09:00'",
     "2025-01-05T12:30:00+09:00", "dance/clip.mp4.metadata.yaml"),
])
def test_date_precedence_and_unknown(tmp_path, config, categories, filename, metadata,
                                     expected_date, source):
    if metadata:
        sidecar(tmp_path, filename + ".metadata.yaml", metadata)
    result = preview(tmp_path, Path(filename), config, categories)
    assert result["recording_date"] == expected_date
    assert result["recording_date_source"] == source
    if expected_date is None:
        assert any(warning.startswith("Recording date unknown") for warning in result["metadata_warnings"])
        assert result["tags"] == ["dance", "shared"]


def test_limits_and_absolute_metadata_paths(tmp_path, config, categories):
    sidecar(tmp_path, "clip.mp4.metadata.yaml", (
        f"title_prefix: {'p' * 150}\n"
        f"tags: ['{'a' * 300}', 'C:/local/private', 'a b', '{'b' * 194}', next]\n"
        "description: 'Source was /home/private/clip.mp4'\n"
        "hashtags: ['file:///local/secret']\n"
    ))
    result = preview(tmp_path, Path("clip.mp4"), config, categories)
    assert result["planned_title"] == "p" * 100
    assert result["tags"] == ["a" * 300, "a b"]
    assert result["description"] == "#dance"
    assert any("tag budget" in warning for warning in result["metadata_warnings"])
    assert any("Truncated planned title" in warning for warning in result["metadata_warnings"])
    assert "private" not in result["description"]
    assert "local" not in " ".join(result["tags"])


def test_dry_run_exposes_local_plan_without_changing_files(tmp_path, capsys):
    root = tmp_path / "archive"
    assert main(["--root", str(root), "init"]) == 0
    capsys.readouterr()
    config_path = root / "config" / "config.yaml"
    original_config = config_path.read_bytes()
    config_path.write_bytes(original_config.replace(b"stable_seconds: 120", b"stable_seconds: 0"))
    income = root / "income"
    (income / "clip.mp4").write_bytes(b"synthetic")
    sidecar(income, "metadata.yaml", "title_prefix: Event\ndescription: Notes\ntags: [event]\n")
    before = {path: path.read_bytes() for path in root.rglob("*") if path.is_file()}
    assert main(["--root", str(root), "run", "--dry-run"]) == 0
    output = capsys.readouterr().out
    candidate, = json.loads(output)["candidates"]
    assert candidate["path"] == "clip.mp4"
    assert candidate["planned_title"] == "Event clip"
    assert candidate["description"].startswith("Notes")
    assert candidate["tags"][0] == "event"
    assert candidate["video_privacy"] == candidate["playlist_privacy"] == "private"
    assert str(root) not in output
    assert {path: path.read_bytes() for path in root.rglob("*") if path.is_file()} == before


def test_default_title_uses_birth_date_jst_path_and_filename(tmp_path, config, categories, monkeypatch):
    birth = datetime(2020, 1, 2, 18, tzinfo=timezone.utc).timestamp()
    monkeypatch.setattr(metadata, "checked_stat", lambda path: SimpleNamespace(st_birthtime=birth))
    result = preview(tmp_path, Path("dance/2019/event/clip.mp4"), config, categories)
    assert result["planned_title"] == "2020-01-03: dance / 2019 / event: clip"
    assert result["file_created_date"] == "2020-01-03"
    assert result["recording_date"] is None
    assert "2020" not in result["tags"]


def test_default_title_preserves_filename_with_long_folders(tmp_path, config, categories, monkeypatch):
    monkeypatch.setattr(metadata, "checked_stat", lambda path: SimpleNamespace(st_birthtime=0))
    relative = Path("dance") / ("event" * 40) / "important-filename.mp4"
    result = preview(tmp_path, relative, config, categories)
    assert len(result["planned_title"]) <= 100
    assert result["planned_title"].endswith(": important-filename")


def test_no_birthtime_does_not_use_unix_ctime(tmp_path, config, categories, monkeypatch):
    monkeypatch.setattr(metadata, "checked_stat", lambda path: SimpleNamespace(st_ctime=0, st_mtime=0))
    result = preview(tmp_path, Path("clip.mp4"), config, categories)
    assert result["planned_title"] == "date-unknown: income: clip"
    assert result["file_created_date"] is None
