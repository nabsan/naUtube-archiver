from pathlib import Path, PureWindowsPath
import stat
from types import SimpleNamespace

import pytest
import yaml

from nautube_archiver import config as config_module
from nautube_archiver.config import ConfigError, load_config, layout_for


EXAMPLES = Path(__file__).resolve().parents[2] / "config_examples"


@pytest.fixture
def documents(tmp_path):
    for name in ("config.yaml", "categories.yaml"):
        (tmp_path / name).write_bytes((EXAMPLES / name).read_bytes())
    return tmp_path


@pytest.mark.parametrize(("section", "key", "value"), [
    ("youtube", "privacy_status", "unlisted"), ("playlist", "privacy_status", "public"),
    ("upload", "parallelism", 2), ("upload", "parallelism", True),
    ("upload", "max_uploads_per_day", 0), ("upload", "max_retries", False),
    ("source", "stable_seconds", -1), ("source", "stable_seconds", 3.5),
    ("source", "extensions", ["mp4"]), ("source", "extensions", [".mp4", ".MP4"]),
    ("source", "extensions", ["../mp4"]), ("youtube", "made_for_kids", 0),
    ("youtube", "channel_id", "synthetic-invalid"), ("logging", "retention_days", 0),
    ("upload", "chunk_mib", 0), ("metadata", "date_guessing", True),
])
def test_invalid_settings(documents, section, key, value):
    config, _ = load_config(documents)
    config[section][key] = value
    (documents / "config.yaml").write_text(yaml.safe_dump(config), encoding="utf-8")
    with pytest.raises(ConfigError):
        load_config(documents)


@pytest.mark.parametrize("content", [
    "source: {recursive: true, recursive: false}",
    "source: {recursive: true}\nsource: {recursive: false}",
    "youtube: !!python/object/apply:builtins.print ['synthetic-marker']",
    "youtube: [synthetic-marker",
    "youtube: 2026-99-99 # synthetic-marker",
    "youtube: !!bool synthetic-marker",
    "youtube: !!timestamp synthetic-marker",
    "youtube: !!int synthetic-marker",
    "youtube: !!float synthetic-marker",
    "youtube: {synthetic-marker: x}",
    "- synthetic-marker",
])
def test_yaml_errors_do_not_display_values(documents, content):
    (documents / "config.yaml").write_text(content, encoding="utf-8")
    with pytest.raises(ConfigError) as error:
        load_config(documents)
    assert "synthetic-marker" not in str(error.value)


def test_categories_are_validated(documents):
    (documents / "categories.yaml").write_text("categories: {dance: {tags: [true]}}")
    with pytest.raises(ConfigError, match="Invalid category list"):
        load_config(documents)


def test_path_semantics(tmp_path):
    income = tmp_path / "custom"
    assert layout_for(None, income).root == tmp_path
    assert layout_for(tmp_path, income).income == income
    with pytest.raises(ConfigError):
        layout_for(tmp_path / "other", income)
    with pytest.raises(ConfigError):
        layout_for(tmp_path.anchor, None)
    with pytest.raises(ConfigError):
        layout_for(tmp_path, tmp_path / "done")
    with pytest.raises(ConfigError):
        layout_for(tmp_path / ".." / "other", None)



@pytest.mark.parametrize(("parent_info", "accepted"), [
    ((2, 101), True),
    ((2, 102), False),
    ((3, 101), False),
    (None, False),
])
def test_windows_root_spelling_requires_directory_identity(monkeypatch, parent_info, accepted):
    root = PureWindowsPath("C:/synthetic/Archive")
    income = PureWindowsPath("C:/synthetic/archive/income")
    assert root == income.parent
    assert str(root) != str(income.parent)
    observations = {
        str(root): (2, 101),
        str(income.parent): parent_info,
    }

    def checked_stat(path):
        identity = observations[str(path)]
        if identity is None:
            raise FileNotFoundError
        device, inode = identity
        return SimpleNamespace(st_mode=stat.S_IFDIR, st_dev=device, st_ino=inode)

    monkeypatch.setattr(config_module, "absolute", PureWindowsPath)
    monkeypatch.setattr(config_module, "checked_stat", checked_stat)
    if accepted:
        assert layout_for(root, income).income == income
    else:
        with pytest.raises(ConfigError, match="parent of --income"):
            layout_for(root, income)


def test_identical_new_root_spelling_needs_no_identity_lookup(tmp_path):
    root = tmp_path / "Archive"
    income = root / "income"
    assert not root.exists()
    assert layout_for(root, income).root == root
