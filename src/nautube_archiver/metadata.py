"""Read-only planning for metadata on scanned local videos."""
from datetime import date, datetime, timedelta, timezone
import re

from .config import ConfigError, checked_stat, load_yaml, nonblank, require_file


TITLE_LIMIT = 100
DESCRIPTION_LIMIT = 5000
TAG_LIMIT = 500
LIST_FIELDS = ("tags", "hashtags", "playlists")
TEXT_FIELDS = ("title_prefix", "description")
DATE_TOKEN = re.compile(r"(?<![0-9])([0-9]{4}-[0-9]{2}-[0-9]{2})(?![0-9])")
AMBIGUOUS_DATE_TOKEN = re.compile(r"(?<![0-9])[0-9]{1,2}[._-][0-9]{1,2}[._-][0-9]{2,4}(?![0-9])")
TIMESTAMP = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}"
    r"(?:\.[0-9]+)?(?:Z|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])"
)
ABSOLUTE_PATH = re.compile(r"[A-Za-z]:[/\\]|\\\\|file:|(?<![\w:/])[/\\](?=\S)", re.I)


def read_layers(income, relative, warnings):
    sidecars = [relative.with_name(relative.name + ".metadata.yaml")]
    sidecars.extend(parent / "metadata.yaml" for parent in relative.parents)
    layers = []
    for sidecar in sidecars:
        try:
            require_file(income / sidecar)
            fields = load_yaml(income / sidecar, "metadata sidecar")
            if type(fields) is not dict:
                raise ConfigError("Expected metadata mapping")
        except FileNotFoundError:
            continue
        except (OSError, ConfigError):
            warnings.append(f"Metadata sidecar unavailable: {sidecar.as_posix()}")
            layers.append((sidecar, {"recording_date": None}))
        else:
            warnings.append(f"Metadata sidecar read: {sidecar.as_posix()}")
            layers.append((sidecar, fields))
    return layers


def explicit_date(value):
    if type(value) is date:
        return value.isoformat(), value
    if type(value) is datetime:
        value = value.isoformat()
    if type(value) is not str:
        return None, None
    try:
        if DATE_TOKEN.fullmatch(value):
            return value, date.fromisoformat(value)
        if TIMESTAMP.fullmatch(value) and not value.endswith("-00:00"):
            return value, datetime.fromisoformat(value).date()
    except ValueError:
        pass
    return None, None


def recording_date(relative, layers, warnings):
    for sidecar, fields in layers:
        if "recording_date" in fields:
            value, day = explicit_date(fields["recording_date"])
            if day is None:
                warnings.append(f"Recording date unknown: invalid or ambiguous date in {sidecar.as_posix()}")
                return None, None, "unknown"
            return value, day, sidecar.as_posix()

    names = [(relative.stem, "filename")]
    names.extend((parent.name, "folder") for parent in relative.parents if parent.name)
    for name, source in names:
        matches = set(DATE_TOKEN.findall(name))
        ambiguous = AMBIGUOUS_DATE_TOKEN.search(DATE_TOKEN.sub('', name))
        if not matches and not ambiguous:
            continue
        if len(matches) == 1 and not ambiguous:
            value, day = explicit_date(matches.pop())
            if day is not None:
                return value, day, source
        warnings.append(f"Recording date unknown: invalid or conflicting {source} dates")
        return None, None, "unknown"
    warnings.append("Recording date unknown: no unambiguous date found")
    return None, None, "unknown"


def clean_text(value, field, warnings):
    if ABSOLUTE_PATH.search(value):
        warnings.append(f"Omitted {field} containing an absolute path")
        return ""
    cleaned = "".join(char for char in value if char not in "<>" and (
        char.isprintable() or (field == "description" and char == "\n")
    )).strip()
    if cleaned != value.strip():
        warnings.append(f"Removed unsupported characters from {field}")
    return cleaned


def inherited_text(field, layers, warnings):
    for _, fields in layers:
        if field in fields:
            if type(fields[field]) is str:
                return clean_text(fields[field], field, warnings)
            warnings.append(f"Ignored invalid {field}")
    return ""


def inherited_list(field, layers, defaults, warnings):
    result = []
    for _, fields in layers:
        values = fields.get(field, [])
        replace = fields.get("replace", [])
        if type(values) is not list or not all(nonblank(value) for value in values):
            warnings.append(f"Ignored invalid {field} list")
            continue
        result.extend(values)
        if type(replace) is list and field in replace:
            break
    else:
        result.extend(defaults)
    cleaned = (clean_text(value, field, warnings) for value in result)
    return list(dict.fromkeys(value for value in cleaned if value))


def bounded_tags(tags, warnings):
    result = []
    used = 0
    for tag in tags:
        cost = len(tag) + (2 if " " in tag else 0) + bool(result)
        if used + cost > TAG_LIMIT:
            warnings.append("Omitted tags that exceed the 500-character tag budget")
            break
        result.append(tag)
        used += cost
    return result


def automatic_title(income, relative, warnings):
    """Use filesystem birth time for display only, never as a recording date."""
    created = None
    try:
        info = checked_stat(income / relative)
        birth = getattr(info, "st_birthtime", None)
        if birth is not None:
            created = datetime.fromtimestamp(birth, timezone(timedelta(hours=9))).date().isoformat()
    except (OSError, ConfigError, ValueError, OverflowError):
        pass
    if created is None:
        warnings.append("File creation date unavailable; title uses date-unknown")
    day = created or "date-unknown"
    folders = [clean_text(part, "title", warnings) for part in relative.parts[:-1]]
    folder = " / ".join(part for part in folders if part) or "income"
    basename = clean_text(relative.stem, "title", warnings) or "Video"
    # Reserve enough space for a useful filename even with deeply nested folders.
    folder_budget = max(1, TITLE_LIMIT - len(day) - 4 - min(len(basename), 60))
    if len(folder) > folder_budget:
        folder = folder[:max(0, folder_budget - 1)] + "…"
    title = f"{day}: {folder}: {basename}"
    if len(title) > TITLE_LIMIT:
        title = title[:TITLE_LIMIT].rstrip()
    if len(folder) < len(" / ".join(part for part in folders if part)) or not title.endswith(basename):
        warnings.append("Truncated planned title to 100 characters")
    return title, created


def preview(income, relative, config, categories):
    settings = config["metadata"]
    category = settings["default_category"]
    if len(relative.parts) > 1:
        category = relative.parts[0] if relative.parts[0] in categories else "未分類"

    warnings = []
    plan_warnings = []
    layers = read_layers(income, relative, warnings)
    defaults = categories.get(category, {})
    lists = {
        field: inherited_list(field, layers, defaults.get(field, []), plan_warnings)
        for field in LIST_FIELDS
    }
    value, day, source = recording_date(relative, layers, plan_warnings)
    if day is not None:
        if settings["auto_year_tags"]:
            lists["tags"].append(str(day.year))
        if settings["auto_season_tags"]:
            lists["tags"].append(("winter", "spring", "summer", "autumn")[day.month % 12 // 3])

    prefix, description = (inherited_text(field, layers, plan_warnings) for field in TEXT_FIELDS)
    basename = clean_text(relative.stem, "title", plan_warnings) or "Video"
    automatic, created = automatic_title(income, relative, plan_warnings)
    title = f"{prefix} {basename}" if prefix else automatic
    if len(title) > TITLE_LIMIT:
        plan_warnings.append("Truncated planned title to 100 characters")
        title = title[:TITLE_LIMIT].rstrip()

    hashtags = dict.fromkeys("#" + "".join(tag.lstrip("#").split()) for tag in lists["hashtags"])
    hashtags.pop("#", None)
    description = "\n\n".join(part for part in (description, " ".join(hashtags)) if part)
    encoded = description.encode("utf-8")
    if len(encoded) > DESCRIPTION_LIMIT:
        plan_warnings.append("Truncated planned description to 5000 UTF-8 bytes")
        description = encoded[:DESCRIPTION_LIMIT].decode("utf-8", errors="ignore").rstrip()

    audience = config["youtube"]["made_for_kids"]
    for _, fields in layers:
        if "made_for_kids" in fields:
            if type(fields["made_for_kids"]) is bool:
                audience = fields["made_for_kids"]
                break
            plan_warnings.append("Ignored invalid made_for_kids setting")

    limit = config["playlist"]["max_per_video"]
    if len(lists["playlists"]) > limit:
        plan_warnings.append("Omitted playlists above the configured limit")

    return {
        "path": relative.as_posix(), "title": relative.stem, "category": category,
        "video_privacy": "private", "playlist_privacy": "private", "warnings": warnings,
        "planned_title": title, "description": description,
        "tags": bounded_tags(dict.fromkeys(lists["tags"]), plan_warnings),
        "playlists": lists["playlists"][:limit], "made_for_kids": audience,
        "recording_date": value, "recording_date_source": source,
        "file_created_date": created, "file_created_date_timezone": "Asia/Tokyo",
        "file_created_date_source": "filesystem_birthtime" if created else "unknown",
        "title_source": "title_prefix" if prefix else "file_creation_date_and_relative_path",
        "metadata_warnings": list(dict.fromkeys(plan_warnings)),
    }
