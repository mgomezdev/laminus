"""Profile catalog: discovery, inheritance resolution, UUID assignment, caching."""
from __future__ import annotations

import json
import logging
import os
import re
import uuid
from collections import OrderedDict
from typing import Optional, Tuple

logger = logging.getLogger("orcaslicer-api.catalog")

_CATALOG_NS = uuid.UUID("a7f3c2e1-84b0-4d9e-b1f2-3c8a5d6e7f01")


def _fs_safe_names(name: str) -> list[str]:
    """Candidate on-disk spellings of a profile name.

    `inherits` references a profile's `name`, but the file is named after it with
    the filesystem-illegal "/" substituted — and OrcaSlicer is not consistent about
    what it substitutes. Both spellings ship in the same tree:
      "Bambu Support For PLA/PETG @base" -> "Bambu Support For PLA-PETG @base.json"
      "Bambu Support For PA/PET @base"   -> "Bambu Support For PA PET @base.json"
    Indexing by filename stem alone therefore misses every such parent.
    """
    if "/" not in name:
        return []
    return [name.replace("/", "-"), name.replace("/", " ")]


# Shared system library other vendors' filaments inherit from (e.g. "Generic PLA @System").
_SHARED_LIBRARY = "OrcaFilamentLibrary"
# Index key prefixes. Plain stems are global (first root wins); scoped keys pin a name to
# the vendor folder (top-level dir under a root) that ships it.
_VENDOR_KEY = "\x00vendor\x00"
_LIBRARY_KEY = "\x00library\x00"


def _build_name_index(roots: list[str]) -> dict[str, str]:
    """Single-pass index of all JSON profile names → absolute paths.

    BIZ-350: base names (`fdm_machine_common`, `fdm_process_common`, ...) ship in dozens of
    vendor folders, so a name alone is ambiguous. Each file is also indexed under its vendor
    folder, and `_lookup_parent` tries the child's own vendor before the shared library and
    the global, first-root-wins name."""
    index: dict[str, str] = {}
    for root in roots:
        if not os.path.isdir(root):
            continue
        for dirpath, _dirs, files in os.walk(root):
            rel = os.path.relpath(dirpath, root)
            vendor = rel.split(os.sep)[0] if rel != "." else None
            vendor_dir = os.path.normpath(os.path.join(root, vendor)) if vendor else None
            for filename in files:
                if filename.endswith(".json") and not filename.startswith("."):
                    stem = os.path.splitext(filename)[0]
                    path = os.path.join(dirpath, filename)
                    index.setdefault(stem, path)
                    if vendor_dir:
                        index.setdefault(f"{_VENDOR_KEY}{vendor_dir}\x00{stem}", path)
                        if vendor == _SHARED_LIBRARY:
                            index.setdefault(f"{_LIBRARY_KEY}{stem}", path)
    return index


def _path_key(path: str) -> str:
    """Identity of a profile file, from its path alone. `os.path.realpath` would lstat every path
    component: 345,000 calls per build, the larger half of the time on a slow bind mount. It is not
    needed: child and parent paths both come from walking the same roots, which never follows
    directory symlinks, so one file has one spelling."""
    return os.path.abspath(path)


def _lookup_parent(name_index: dict[str, str], parent_name: str, child_path: Optional[str] = None) -> Optional[str]:
    """Resolve an `inherits` value to a path, allowing for on-disk name escaping.

    Order: the child's own vendor folder, the shared filament library, then any root.
    The child itself is never its own parent (see the self-named case in resolve_inheritance)."""
    names = [parent_name, *_fs_safe_names(parent_name)]
    prefixes: list[str] = []
    if child_path:
        # Only vendor folders carry scoped keys, so the first ancestor that matches is the vendor.
        d = os.path.dirname(os.path.normpath(child_path))
        while True:
            prefixes.append(f"{_VENDOR_KEY}{d}\x00")
            parent = os.path.dirname(d)
            if parent == d:
                break
            d = parent
    prefixes += [_LIBRARY_KEY, ""]
    child_key = _path_key(child_path) if child_path else None
    for prefix in prefixes:
        for name in names:
            path = name_index.get(prefix + name)
            if path is not None and (child_key is None or _path_key(path) != child_key):
                return path
    return None


def _name_of(filepath: str) -> Optional[str]:
    """Best-effort read of a profile's declared `name`, for reporting a broken profile
    that could not be resolved (and so has no catalog entry to read the name from)."""
    try:
        with open(filepath, "r", encoding="utf-8") as fh:
            return json.load(fh).get("name")
    except (OSError, ValueError):
        return None


def make_profile_uuid(source: str, rel_path: str) -> str:
    """Stable UUID for process/filament profiles derived from source and path."""
    return str(uuid.uuid5(_CATALOG_NS, f"{source}\x00{rel_path}"))


def make_machine_uuid(manufacturer: str, model: str, nozzle: str) -> str:
    """Stable UUID for machine profiles derived from the (manufacturer, model, nozzle) tuple."""
    return str(uuid.uuid5(_CATALOG_NS, f"{manufacturer}|{model}|{nozzle}"))


def _previous_profile_uuids(rel_path: str, renamed_from: str):
    """Translate upstream rename metadata into UUIDs for the former filenames."""
    parent = rel_path.rsplit("/", 1)[0]
    for old_name in filter(None, map(str.strip, renamed_from.split(";"))):
        for stem in _fs_safe_names(old_name) or [old_name]:
            yield make_profile_uuid("system", f"{parent}/{stem}.json")


_MACHINE_NAME_RE = re.compile(
    r"^(?P<mfr>\S.*?)\s+(?P<model>\S+(?:\s+\S+)*?)\s+(?P<nozzle>\d+\.\d+)\s+nozzle\s*$",
    re.IGNORECASE,
)
# Snapmaker uses "Brand Model (X.Y nozzle)" with parentheses
_MACHINE_NAME_PAREN_RE = re.compile(
    r"^(?P<mfr>\S.*?)\s+(?P<model>\S+(?:\s+\S+)*?)\s+\((?P<nozzle>\d+\.\d+)\s+nozzle\)\s*$",
    re.IGNORECASE,
)


def parse_machine_name(name: str) -> Optional[Tuple[str, str, str]]:
    """Parse 'Manufacturer Model X.Y nozzle' (or parenthesised variant) into (manufacturer, model, nozzle) or None."""
    m = _MACHINE_NAME_RE.match(name.strip()) or _MACHINE_NAME_PAREN_RE.match(name.strip())
    if not m:
        return None
    full_prefix = f"{m.group('mfr')} {m.group('model')}"
    nozzle = m.group("nozzle")
    tokens = full_prefix.split()
    mfr_tokens: list[str] = []
    model_tokens: list[str] = []
    for tok in tokens:
        if model_tokens or re.search(r"[\d\-]", tok):
            model_tokens.append(tok)
        else:
            mfr_tokens.append(tok)
    if not mfr_tokens:
        mfr_tokens = [tokens[0]]
        model_tokens = tokens[1:]
    if not model_tokens:
        if len(mfr_tokens) >= 2:
            # All-alpha name: treat first token as manufacturer, rest as model
            model_tokens = mfr_tokens[1:]
            mfr_tokens = mfr_tokens[:1]
        else:
            return None
    return " ".join(mfr_tokens), " ".join(model_tokens), nozzle


def resolve_inheritance(
    filepath: str,
    _name_index: dict[str, str],
    _visited: Optional[set[str]] = None,
    _resolved_cache: Optional[dict[str, dict]] = None,
) -> dict:
    """Return fully merged (flattened) profile dict. Child values override parent."""
    if _visited is None:
        _visited = set()
    real = _path_key(filepath)
    if _resolved_cache is not None and real in _resolved_cache:
        return _resolved_cache[real]
    if real in _visited:
        raise ValueError(f"Circular inheritance detected at '{filepath}'")
    _visited.add(real)

    with open(filepath, "r", encoding="utf-8") as fh:
        data: dict = json.load(fh)

    parent_name: Optional[str] = data.get("inherits")
    if parent_name:
        # A self-named `inherits` (parent name equal to this profile's own name) means
        # "the system profile of this name" - _lookup_parent never returns the file itself,
        # or a legitimate system base gets misdiagnosed as circular inheritance.
        parent_path = _lookup_parent(_name_index, parent_name, filepath)
        if parent_path is None:
            raise ValueError(f"Parent profile '{parent_name}' not found")
        parent_data = resolve_inheritance(
            parent_path, _name_index, set(_visited), _resolved_cache,
        )
        merged = {**parent_data, **data}
        merged.pop("inherits", None)
        if "renamed_from" not in data:
            merged.pop("renamed_from", None)
        result = merged
    else:
        result = dict(data)
        result.pop("inherits", None)

    if _resolved_cache is not None:
        _resolved_cache[real] = result
    return result


# Bump when catalog entries gain/change fields, so a cache written by older code is rebuilt
# rather than served without them (the cache key only tracks profile *files*).
_CACHE_SCHEMA = 7  # 7: machine entries carry their direct parent (`inherits`) for Orca's parent-printer compatibility

SYSTEM_PROFILE_TYPES = ("machine", "process", "filament")


def names_machine(entry: dict, machine: dict) -> bool:
    """Does `entry`'s `compatible_printers` name `machine`? OrcaSlicer's rule (Preset.cpp `is_compatible_with_printer` /
    `is_compatible_with_parent_printer`): the machine's own name, or - for a user (non-system) machine only - its *direct*
    parent's name (`inherits`). Orca checks one level only, so a user machine built on another user machine gets no more."""
    compat = entry.get("compatible_printers") or []
    if machine.get("name") in compat:
        return True
    parent = machine.get("inherits")
    return machine.get("source") == "user" and bool(parent) and parent in compat


def compatible_with(entry: dict, machine: dict) -> bool:
    """An empty `compatible_printers` is compatible with every machine; otherwise `names_machine`."""
    return not entry.get("compatible_printers") or names_machine(entry, machine)


def _direct_parent(filepath: str) -> Optional[str]:
    """The `inherits` written in the file itself (resolution drops it); None when absent or unreadable."""
    try:
        with open(filepath, "r", encoding="utf-8") as fh:
            parent = json.load(fh).get("inherits")
    except (OSError, ValueError, AttributeError):
        return None
    return parent if isinstance(parent, str) and parent.strip() else None

# Upper bound on lazily-resolved presets held in memory. A slice job touches a machine,
# a process and a handful of filaments, so this is generous; it exists only to stop a
# long-lived container from accumulating every preset it has ever sliced with.
_RESOLVED_MEMO_MAX = 256


def _display_name(name: str) -> str:
    at = name.find(" @")
    return name[:at].strip() if at != -1 else name.strip()


def _bed_size(resolved: dict) -> tuple:
    """(x, y) bed extents in mm: explicit bed_size_x/y if present, else the bounding box of
    `printable_area` ("0x0", "256x0", ...), which is what real vendor machine presets use."""
    x, y = resolved.get("bed_size_x"), resolved.get("bed_size_y")
    if x is not None and y is not None:
        return x, y
    try:
        pts = [tuple(float(v) for v in p.split("x")) for p in resolved.get("printable_area") or []]
        return max(p[0] for p in pts), max(p[1] for p in pts)
    except (ValueError, AttributeError, IndexError):
        return x, y


def _bed_height(resolved: dict) -> Optional[float]:
    """Printable height in mm (`printable_height`, the Z a part may reach), or None."""
    v = _first_or_default(resolved.get("printable_height"), None)
    try:
        h = float(v)
    except (TypeError, ValueError):
        return None
    return h if h > 0 else None


def _first_or_default(raw, default):
    """Unwrap a possibly-list-valued profile field. Empty lists fall back to *default*."""
    if isinstance(raw, list):
        return raw[0] if raw else default
    return raw


class ProfileCatalog:
    """Scanned, inheritance-resolved, UUID-annotated profile catalog."""

    def __init__(self, system_dir: str, user_dir: str):
        self._system_dir = system_dir
        self._user_dir = user_dir
        self._by_uuid: dict[str, dict] = {}
        self._aliases: dict[str, str] = {}
        self._catalog: dict[str, list[dict]] = {"machine": [], "process": [], "filament": []}
        self._built = False
        self._dict_cache: dict | None = None
        self._broken: list[dict] = []
        self._name_index: dict[str, str] = {}
        # Lazily-resolved full presets, keyed by uuid. build() no longer retains the
        # merged dict for every profile (37 MB of an 87 MB cache file was these blobs);
        # slicing needs only the handful of presets it actually uses.
        self._resolved_memo: "OrderedDict[str, dict]" = OrderedDict()
        self._neutral = None

    def build(self) -> None:
        catalog: dict[str, list[dict]] = {"machine": [], "process": [], "filament": []}
        by_uuid: dict[str, dict] = {}
        alias_targets: dict[str, set[str]] = {}
        search_roots = [self._system_dir, self._user_dir]
        broken: list[dict] = []

        # Pre-build name→path index and resolved-profile cache so parent lookups
        # are O(1) and shared base profiles are loaded only once (critical for
        # large profile directories mounted via Docker volume on Windows/WSL2).
        name_index = _build_name_index(search_roots)
        resolved_cache: dict[str, dict] = {}

        for source, root in [("system", self._system_dir), ("user", self._user_dir)]:
            # system first, user second — user entries overwrite system entries by UUID
            if not os.path.isdir(root):
                continue
            for dirpath, _dirs, files in os.walk(root):
                # OrcaSlicer vendors nest machine/process/filament profiles in
                # subdirectories (e.g. Elegoo/machine/ECC/).  Find the nearest
                # ancestor whose name matches a profile type rather than only
                # looking at the immediate parent directory.
                path_parts = os.path.relpath(dirpath, root).replace("\\", "/").split("/")
                ptype = next((p for p in path_parts if p in SYSTEM_PROFILE_TYPES), None)
                if ptype is None:
                    continue
                for filename in files:
                    if not filename.endswith(".json") or filename.startswith("."):
                        continue
                    filepath = os.path.join(dirpath, filename)
                    rel_path = os.path.relpath(filepath, root).replace("\\", "/")
                    try:
                        resolved = resolve_inheritance(
                            filepath, name_index, _resolved_cache=resolved_cache,
                        )
                        entry = self._make_entry(resolved, ptype, source, rel_path)
                        if ptype == "machine" and (parent := _direct_parent(filepath)):
                            entry["inherits"] = parent
                    except Exception as exc:
                        logger.warning("Skipping '%s': %s", filepath, exc)
                        broken.append({
                            "rel_path": rel_path, "source": source, "type": ptype,
                            "name": _name_of(filepath) or os.path.splitext(filename)[0],
                            "reason": str(exc),
                        })
                        continue
                    by_uuid[entry["uuid"]] = entry
                    renamed_from = resolved.get("renamed_from")
                    if source == "system" and ptype != "machine" and isinstance(renamed_from, str):
                        for alias in _previous_profile_uuids(rel_path, renamed_from):
                            alias_targets.setdefault(alias, set()).add(entry["uuid"])

        for entry in by_uuid.values():
            catalog[entry["type"]].append(entry)
        self._catalog = catalog
        self._by_uuid = by_uuid
        self._aliases = {
            alias: next(iter(targets))
            for alias, targets in alias_targets.items()
            if alias not in by_uuid and len(targets) == 1
        }
        self._name_index = name_index
        self._resolved_memo.clear()
        self._dict_cache = None  # invalidate on rebuild
        self._neutral = None
        self._built = True
        self._broken = broken
        if broken:
            logger.warning("Catalog built: %s (%d profile(s) skipped - see warnings above)",
                            {k: len(v) for k, v in catalog.items()}, len(broken))
        else:
            logger.info("Catalog built: %s", {k: len(v) for k, v in catalog.items()})

    def _make_entry(self, resolved: dict, ptype: str, source: str, rel_path: str) -> dict:
        name: str = resolved.get("name", os.path.splitext(os.path.basename(rel_path))[0])

        if ptype == "machine":
            parsed = parse_machine_name(name)
            manufacturer, model, nozzle = parsed if parsed else (None, None, None)
            entry_uuid = (
                make_machine_uuid(manufacturer, model, nozzle)
                if parsed else make_profile_uuid(source, rel_path)
            )
            bed_x, bed_y = _bed_size(resolved)
            return {
                "uuid": entry_uuid, "type": "machine", "name": name, "source": source,
                "rel_path": rel_path, "manufacturer": manufacturer, "model": model, "nozzle": nozzle,
                "nozzle_diameter": resolved.get("nozzle_diameter"),
                "bed_size_x": bed_x, "bed_size_y": bed_y, "bed_size_z": _bed_height(resolved),
                "extruder_count": resolved.get("extruder_count", 1),
                "instantiation": resolved.get("instantiation"),
            }

        if ptype == "filament":
            colour = _first_or_default(resolved.get("filament_colour", "#FFFFFF"), "#FFFFFF")
            filament_type = _first_or_default(resolved.get("filament_type", ""), "")
            filament_diameter = _first_or_default(resolved.get("filament_diameter", 1.75), 1.75)
            filament_vendor = _first_or_default(resolved.get("filament_vendor", ""), "")
            return {
                "uuid": make_profile_uuid(source, rel_path), "type": "filament",
                "name": name, "display_name": _display_name(name), "source": source,
                "rel_path": rel_path,
                "filament_type": filament_type,
                "filament_colour": colour,
                "filament_vendor": filament_vendor,
                "filament_diameter": filament_diameter,
                "filament_density": resolved.get("filament_density"),
                "nozzle_temperature": resolved.get("nozzle_temperature"),
                "nozzle_temperature_range_low": resolved.get("nozzle_temperature_range_low"),
                "nozzle_temperature_range_high": resolved.get("nozzle_temperature_range_high"),
                "bed_temperature": resolved.get("bed_temperature"),
                "bed_temperature_initial_layer": resolved.get("bed_temperature_initial_layer"),
                "compatible_printers": resolved.get("compatible_printers", []),
                "instantiation": resolved.get("instantiation"),
            }

        return {
            "uuid": make_profile_uuid(source, rel_path), "type": "process",
            "name": name, "source": source, "rel_path": rel_path,
            "layer_height": resolved.get("layer_height"),
            "speed": resolved.get("speed"),
            "compatible_printers": resolved.get("compatible_printers", []),
            "instantiation": resolved.get("instantiation"),
        }

    def get_by_uuid(self, uid: str) -> Optional[dict]:
        return self._by_uuid.get(self._aliases.get(uid, uid))

    # ---- lazy full-preset resolution ----

    def _abs_path(self, entry: dict) -> str:
        root = self._system_dir if entry.get("source") == "system" else self._user_dir
        return os.path.join(root, entry["rel_path"].replace("/", os.sep))

    def _ensure_name_index(self) -> dict[str, str]:
        """The name index is persisted with the cache, so a cache hit does not pay for
        an os.walk of the whole profile tree. Rebuild it only if it is genuinely absent."""
        if not self._name_index:
            self._name_index = _build_name_index([self._system_dir, self._user_dir])
        return self._name_index

    def resolved(self, uid: str) -> dict:
        """Fully merged preset for *uid*, resolved on demand and memoised.

        build() keeps only the display fields it needs for the catalog listing; the
        complete merged dict is materialised here, for the two or three presets a
        slice job actually uses. Because resolution happens against the profile tree
        as it exists *now*, an updated vendor base rolls through into user profiles
        that inherit from it without any reflattening step.
        """
        uid = self._aliases.get(uid, uid)
        memo = self._resolved_memo
        hit = memo.get(uid)
        if hit is not None:
            memo.move_to_end(uid)
            return hit
        entry = self._by_uuid.get(uid)
        if entry is None:
            raise KeyError(f"Unknown profile uuid: {uid}")
        result = resolve_inheritance(self._abs_path(entry), self._ensure_name_index())
        memo[uid] = result
        while len(memo) > _RESOLVED_MEMO_MAX:
            memo.popitem(last=False)
        return result

    def get_machine(self, manufacturer: str, model: str, nozzle: str) -> Optional[dict]:
        entry = self._by_uuid.get(make_machine_uuid(manufacturer, model, nozzle))
        if entry:
            return entry
        for m in self._catalog["machine"]:
            if m.get("manufacturer") == manufacturer and m.get("model") == model and m.get("nozzle") == nozzle:
                return m
        return None

    def as_dict(
        self,
        manufacturer: Optional[str] = None,
        model: Optional[str] = None,
        nozzle: Optional[str] = None,
    ) -> dict:
        if manufacturer or model or nozzle:
            # filtered view — not cached
            result = {ptype: [self._public(e) for e in entries] for ptype, entries in self._catalog.items()}
        elif self._dict_cache is not None:
            return self._dict_cache
        else:
            result = {ptype: [self._public(e) for e in entries] for ptype, entries in self._catalog.items()}
            self._dict_cache = result
        if manufacturer and model and nozzle:
            machine_entry = self.get_machine(manufacturer, model, nozzle)
            for ptype in ("process", "filament"):
                result[ptype] = [
                    e for e in result[ptype]
                    if not e.get("compatible_printers")
                    or (machine_entry is not None and names_machine(e, machine_entry))
                ]
        return result

    @property
    def neutral(self):
        """Ref/model-keyed views (see app.neutral_profiles), built lazily per catalog."""
        if self._neutral is None:
            from app.neutral_profiles import NeutralIndex
            self._neutral = NeutralIndex(self)
        return self._neutral

    @property
    def is_built(self) -> bool:
        return self._built

    @property
    def counts(self) -> dict:
        return {k: len(v) for k, v in self._catalog.items()}

    @property
    def skipped_count(self) -> int:
        """Number of profiles excluded from the last build() (unresolvable inheritance,
        unparseable JSON, etc.) - see `broken` for which and why."""
        return len(self._broken)

    @property
    def broken(self) -> list[dict]:
        """Profiles excluded from the last build(), each with the reason it failed.

        An unresolvable `inherits` here is the signal that an OrcaSlicer update renamed
        or removed a vendor base a user profile was building on."""
        return list(self._broken)

    def save_to_cache(self, path: str, cache_key: str) -> None:
        """Write catalog state to a JSON file keyed by cache_key.

        `by_uuid` is not persisted — it holds the same entry dicts as `catalog` and
        doubled the file size. It is rebuilt on load.
        """
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({
                "cache_key": cache_key, "schema": _CACHE_SCHEMA, "catalog": self._catalog,
                "broken": self._broken, "name_index": self._name_index,
                "aliases": self._aliases,
            }, f)
        os.replace(tmp, path)

    @classmethod
    def load_from_cache(cls, path: str, expected_key: Optional[str], system_dir: str, user_dir: str) -> "ProfileCatalog | None":
        """Return a pre-built ProfileCatalog from cache, or None if stale/missing.

        `expected_key=None` accepts a cache of any key - for serving read-only neutral
        lookups from a stale cache while a fresh build is pending."""
        try:
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, ValueError):
            return None
        if expected_key is not None and (
            data.get("cache_key") != expected_key or data.get("schema") != _CACHE_SCHEMA
        ):
            return None
        cat = cls(system_dir=system_dir, user_dir=user_dir)
        cat._catalog = data["catalog"]
        cat._by_uuid = {
            e["uuid"]: e for entries in cat._catalog.values() for e in entries
        }
        cat._built = True
        cat._broken = data.get("broken", [])
        cat._name_index = data.get("name_index", {})
        cat._aliases = data.get("aliases", {})
        return cat

    @staticmethod
    def _public(entry: dict) -> dict:
        return {k: v for k, v in entry.items() if not k.startswith("_")}
