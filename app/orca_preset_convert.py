"""Turn an Orca Cloud preset record into a native OrcaSlicer user preset file.

Orca Cloud stores each preset as a flat map of strings in Orca's own serialized form:
list options as "215,220", string lists as `"My PLA";"Other"` (C-style escapes). This is
the same form OrcaSlicer's `set_deserialize` reads, and Orca's JSON loader accepts a plain
string for any option, so a value kept as a string is still valid for the slicer. laminus
turns list options into JSON lists anyway, so its own code (catalog, compatibility,
neutral API) sees the same shape as a preset saved by desktop Orca.

Which options are lists comes from `orca_option_types.json`, generated from Orca's
PrintConfig.cpp (scripts/gen_orca_option_types.py). Unknown options stay strings.
"""
from __future__ import annotations

import json
import os
from functools import lru_cache
from typing import Optional

# Orca Cloud `content.type` -> laminus/Orca folder name. Orca Cloud uses printer/print;
# the machine/process aliases cover the older BambuStudio naming.
KIND_BY_TYPE = {
    "printer": "machine", "machine": "machine",
    "print": "process", "process": "process",
    "filament": "filament",
}

# Sync bookkeeping, not preset settings. Orca keeps these in the .info file beside a preset.
_META_KEYS = {"type", "updated_time", "setting_id", "user_id", "base_id", "sync_info"}


@lru_cache(maxsize=1)
def _option_types() -> tuple[frozenset, frozenset]:
    path = os.path.join(os.path.dirname(__file__), "orca_option_types.json")
    with open(path, encoding="utf-8") as f:
        d = json.load(f)
    return frozenset(d.get("strings", [])), frozenset(d.get("vectors", []))


def unescape_strings_cstyle(s: str) -> Optional[list[str]]:
    """Parse Orca's string-list form: items separated by ';', quoted items use C escapes.
    Mirrors Slic3r::unescape_strings_cstyle. Returns None on malformed input."""
    out: list[str] = []
    if s == "":
        return out
    i, n = 0, len(s)
    while True:
        while i < n and s[i] in " \t":
            i += 1
        if i == n:
            return out
        buf = []
        if s[i] == '"':
            i += 1
            while True:
                if i >= n:
                    return None  # unterminated quote
                c = s[i]
                if c == '"':
                    i += 1
                    break
                if c == "\\":
                    i += 1
                    if i >= n:
                        return None
                    c = {"n": "\n", "r": "\r"}.get(s[i], s[i])  # Orca unescapes only \n and \r
                buf.append(c)
                i += 1
        else:
            while i < n and s[i] != ";":
                buf.append(s[i])
                i += 1
            # Orca trims nothing inside unquoted items except the leading blanks above
        out.append("".join(buf))
        while i < n and s[i] in " \t":
            i += 1
        if i == n:
            return out
        if s[i] != ";":
            return None
        i += 1
        if i == n:
            out.append("")  # trailing separator means a final empty item
            return out


def convert_value(key: str, value):
    """One cloud value -> the value a native preset file holds."""
    strings, vectors = _option_types()
    if not isinstance(value, str):
        # Already structured (a newer server may send real JSON lists): keep lists, stringify scalars.
        if isinstance(value, list):
            return [v if isinstance(v, str) else json.dumps(v) if isinstance(v, (dict, list)) else str(v) for v in value]
        if isinstance(value, bool):
            return "1" if value else "0"
        return value if isinstance(value, dict) else str(value)
    if key in strings:
        parsed = unescape_strings_cstyle(value)
        return parsed if parsed is not None else [value]
    if key in vectors:
        return value.split(",") if value != "" else []
    return value


def cloud_to_native(record: dict) -> Optional[tuple[str, str, dict]]:
    """An Orca Cloud sync record ({id, name, content, updated_time}) ->
    (kind, preset name, native preset dict), or None when it is not a preset laminus can use."""
    content = record.get("content")
    if isinstance(content, str):
        try:
            content = json.loads(content)
        except ValueError:
            return None
    if not isinstance(content, dict):
        return None
    kind = KIND_BY_TYPE.get(str(content.get("type", "")).strip().lower())
    if kind is None:
        return None
    name = content.get("name") or record.get("name") or record.get("id")
    if not isinstance(name, str) or not name.strip():
        return None
    preset: dict = {}
    for key, value in content.items():
        if key in _META_KEYS or key in ("name", "from"):
            continue
        preset[key] = convert_value(key, value)
    preset["name"] = name
    preset["from"] = "User"
    return kind, name, preset
