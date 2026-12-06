"""Strict local configuration and operational path validation."""
import os
import re
import stat
from dataclasses import dataclass
from pathlib import Path

import yaml


class ConfigError(ValueError):
    pass


def validate_mapping_keys(root):
    pending = [root]
    seen = set()
    while pending:
        node = pending.pop()
        if node in seen:
            continue
        seen.add(node)
        if isinstance(node, yaml.MappingNode):
            keys = set()
            for key, value in node.value:
                if (not isinstance(key, yaml.ScalarNode)
                        or key.tag != "tag:yaml.org,2002:str" or key.value in keys):
                    raise ConfigError("YAML mapping keys must be unique strings")
                keys.add(key.value)
                pending.append(value)
        elif isinstance(node, yaml.SequenceNode):
            pending.extend(node.value)


def load_yaml(path, label):
    try:
        require_file(path)
        content = path.read_text(encoding="utf-8")
        validate_mapping_keys(yaml.compose(content, Loader=yaml.SafeLoader))
        return yaml.safe_load(content)
    except (OSError, ValueError, KeyError, AttributeError, TypeError,
            OverflowError, yaml.YAMLError, RecursionError):
        raise ConfigError(f"Invalid or unavailable {label}") from None


def nonblank(value):
    return type(value) is str and bool(value.strip())


def number(low, high=2**31 - 1):
    return lambda value: type(value) is int and low <= value <= high


def boolean(value):
    return type(value) is bool


def private(value):
    return type(value) is str and value == "private"


# Includes the leading dot and leaves room for the collision marker,
# sidecar suffixes, and a shortened stem within the NTFS component limit.
MAX_SOURCE_EXTENSION_UNITS = 16


def extensions(value):
    return (
        type(value) is list and bool(value)
        and all(
            type(item) is str
            and len(item) <= MAX_SOURCE_EXTENSION_UNITS  # ASCII uses one UTF-16 unit per character.
            and re.fullmatch(r"\.[A-Za-z0-9]+", item)
            for item in value
        )
        and len({item.lower() for item in value}) == len(value)
    )


SCHEMA = {
    "youtube": {
        "channel_id": lambda value: value is None or (
            type(value) is str and re.fullmatch(r"UC[A-Za-z0-9_-]{22}", value)
        ),
        "account_label": nonblank,
        "privacy_status": private,
        "made_for_kids": lambda value: value is None or boolean(value),
    },
    "source": {"recursive": boolean, "extensions": extensions, "stable_seconds": number(0)},
    "upload": {
        "parallelism": number(1, 1),
        "max_uploads_per_day": lambda value: value is None or number(1)(value),
        "interval_seconds": number(0), "max_retries": number(0),
        "chunk_mib": number(1), "limit_cooldown_hours": number(1),
        "processing_poll_seconds": number(1), "processing_wait_minutes": number(1),
    },
    "metadata": {
        "default_category": nonblank, "auto_year_tags": boolean, "auto_season_tags": boolean,
        "auto_year_playlist": boolean, "use_ffprobe": boolean,
    },
    "playlist": {"auto_create": boolean, "privacy_status": private, "max_per_video": number(0)},
    "logging": {
        "level": lambda value: type(value) is str and value in
        {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"},
        "retention_days": number(1),
    },
}


def fields(value, expected, label):
    if type(value) is not dict or value.keys() != expected.keys():
        raise ConfigError(f"Missing or unknown fields in {label}")


def load_config(directory):
    config = load_yaml(directory / "config.yaml", "config.yaml")
    fields(config, SCHEMA, "config.yaml")
    for section, rules in SCHEMA.items():
        fields(config[section], rules, section)
        for key, validate in rules.items():
            if not validate(config[section][key]):
                raise ConfigError(f"Invalid setting: {section}.{key}")

    document = load_yaml(directory / "categories.yaml", "categories.yaml")
    fields(document, {"categories": None}, "categories.yaml")
    categories = document["categories"]
    if type(categories) is not dict or not categories:
        raise ConfigError("Expected a nonempty categories mapping")
    for category, entry in categories.items():
        if not nonblank(category) or type(entry) is not dict or entry.keys() - {
            "tags", "hashtags", "playlists"
        }:
            raise ConfigError("Invalid category definition")
        for values in entry.values():
            if type(values) is not list or not all(nonblank(item) for item in values):
                raise ConfigError("Invalid category list")
    if config["metadata"]["default_category"] not in categories:
        raise ConfigError("Default category missing from categories.yaml")
    return config, categories


def linked(info):
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


def checked_stat(path):
    for ancestor in reversed(path.parents):
        info = ancestor.lstat()
        if linked(info) or not stat.S_ISDIR(info.st_mode):
            raise ConfigError("Unsafe path ancestor")
    info = path.lstat()
    if linked(info):
        raise ConfigError("Linked or reparse path")
    return info


def require_file(path):
    if not stat.S_ISREG(checked_stat(path).st_mode):
        raise ConfigError("Expected a regular file")


def require_directory(path):
    info = checked_stat(path)
    if not stat.S_ISDIR(info.st_mode):
        raise ConfigError("Expected an ordinary directory")
    return info


def absolute(value):
    if not os.fspath(value).strip():
        raise ConfigError("Path arguments must not be empty or blank")
    path = Path(value)
    if ".." in path.parts or (path.anchor and not path.is_absolute()):
        raise ConfigError("Use a fully qualified or relative path without parent traversal")
    result = Path(os.path.abspath(path))
    if os.name == "nt" and (
        result.drive.startswith("\\\\") or any(
            ":" in part or part.endswith((".", " ")) or Path(part).is_reserved()
            for part in result.parts[1:]
        )
    ):
        raise ConfigError("Use an ordinary local Windows path")
    return result


@dataclass(frozen=True)
class Layout:
    root: Path
    income: Path

    @property
    def config(self):
        return self.root / "config"

    def directories(self):
        return (self.root, self.income, self.root / "done", self.root / "error",
                self.root / "logs", self.config)


def layout_for(root_arg, income_arg):
    income = absolute(income_arg) if income_arg is not None else None
    root = absolute(root_arg) if root_arg is not None else income.parent if income else None
    if root is None or root == root.parent:
        raise ConfigError("Specify a non-drive-root --root or --income")
    if income is None:
        income = root / "income"
    if str(income.parent) != str(root):
        try:
            root_info = require_directory(root)
            parent_info = require_directory(income.parent)
        except (OSError, ConfigError):
            raise ConfigError("Cannot verify that --root matches the parent of --income") from None
        if not root_info.st_ino or not os.path.samestat(root_info, parent_info):
            raise ConfigError("--root must match the parent of --income")
    if income.name.casefold() in {"config", "done", "error", "logs"}:
        raise ConfigError("--income conflicts with an operational directory")
    return Layout(root, income)
