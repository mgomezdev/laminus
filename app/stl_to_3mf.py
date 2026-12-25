"""Convert a bare STL (binary or ASCII) into a minimal valid 3MF."""
from __future__ import annotations

import os
import re
import struct
import zipfile

from app.project_config_builder import (
    ensure_extruder_reset_per_layer, normalize_filament_ids, replace_bambu_auto_sentinels,
)
from app.subset_3mf import MODEL_SETTINGS, pack_source_indices

_NS_CORE = "http://schemas.microsoft.com/3dmanufacturing/core/2015/02"
_NS_PROD = "http://schemas.microsoft.com/3dmanufacturing/production/2015/06"
_NS_BAMBU = "http://schemas.bambulab.com/package/2021"
_NS_REL = "http://schemas.openxmlformats.org/package/2006/relationships"
_REL_TYPE_3D = "http://schemas.microsoft.com/3dmanufacturing/2013/01/3dmodel"

_OBJ_MODEL_HEADER = (
    '<?xml version="1.0" encoding="UTF-8"?>\n'
    f'<model unit="millimeter" xml:lang="en-US"'
    f' xmlns="{_NS_CORE}"'
    f' xmlns:BambuStudio="{_NS_BAMBU}"'
    f' xmlns:p="{_NS_PROD}" requiredextensions="p">\n'
    f' <metadata name="BambuStudio:3mfVersion">1</metadata>\n'
)

_CONTENT_TYPES = '<?xml version="1.0" encoding="UTF-8"?>\n<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"><Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/><Default Extension="model" ContentType="application/vnd.ms-package.3dmanufacturing-3dmodel+xml"/></Types>'

_RELS = '<?xml version="1.0" encoding="UTF-8"?>\n<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Target="/3D/3dmodel.model" Id="rel0" Type="http://schemas.microsoft.com/3dmanufacturing/2013/01/3dmodel"/></Relationships>'


def _is_binary(path: str) -> bool:
    with open(path, "rb") as f:
        header = f.read(80)
        if not header.startswith(b"solid"):
            return True
        count_bytes = f.read(4)
        if len(count_bytes) < 4:
            return False
        count = struct.unpack("<I", count_bytes)[0]
    expected_size = 80 + 4 + count * 50
    actual_size = os.path.getsize(path)
    return actual_size == expected_size


def _parse_binary(path: str) -> list[tuple]:
    tris = []
    with open(path, "rb") as f:
        f.read(80)
        count = struct.unpack("<I", f.read(4))[0]
        for _ in range(count):
            f.read(12)
            verts = [struct.unpack("<fff", f.read(12)) for _ in range(3)]
            f.read(2)
            tris.append(tuple(verts))
    return tris


def _parse_ascii(path: str) -> list[tuple]:
    tris, verts = [], []
    with open(path, "r", encoding="utf-8", errors="replace") as f:
        for line in f:
            line = line.strip()
            if line.startswith("vertex"):
                parts = line.split()
                if len(parts) >= 4:
                    verts.append((float(parts[1]), float(parts[2]), float(parts[3])))
                    if len(verts) == 3:
                        tris.append(tuple(verts))
                        verts = []
    return tris


def _mesh_body(tris: list[tuple], indent: str) -> tuple[str, str]:
    """Return (vertices_block, triangles_block) as newline-joined lines at *indent*."""
    # STL stores three corners per facet. Orca does not join them when it loads a 3MF, so
    # corners at the same position must share one vertex or every mesh reads as non-manifold.
    vlines, tlines, ids = [], [], {}
    for tri in tris:
        corners = []
        for v in tri:
            i = ids.get(v)
            if i is None:
                i = ids[v] = len(vlines)
                vlines.append(f'{indent}<vertex x="{v[0]}" y="{v[1]}" z="{v[2]}"/>')
            corners.append(i)
        tlines.append(f'{indent}<triangle v1="{corners[0]}" v2="{corners[1]}" v3="{corners[2]}"/>')
    return "\n".join(vlines), "\n".join(tlines)


def _build_model_xml(tris: list[tuple]) -> str:
    verts, tris_xml = _mesh_body(tris, "          ")
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<model unit="millimeter" xml:lang="en-US" xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02">\n'
        '  <resources><object id="1" type="model"><mesh>\n'
        f'    <vertices>\n{verts}\n    </vertices>\n'
        f'    <triangles>\n{tris_xml}\n    </triangles>\n'
        '  </mesh></object></resources>\n'
        '  <build><item objectid="1"/></build>\n</model>'
    )


def stl_to_3mf(stl_path: str, out_path: str) -> None:
    """Convert stl_path to a minimal 3MF written at out_path."""
    tris = _parse_binary(stl_path) if _is_binary(stl_path) else _parse_ascii(stl_path)
    if not tris:
        raise ValueError(f"No triangles found in '{os.path.basename(stl_path)}' (empty or unparseable STL)")
    model_xml = _build_model_xml(tris)
    with zipfile.ZipFile(out_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", _CONTENT_TYPES)
        zf.writestr("_rels/.rels", _RELS)
        zf.writestr("3D/3dmodel.model", model_xml.encode("utf-8"))


def parse_stl_triangles(path: str) -> list[tuple]:
    """Return [(v0,v1,v2), ...] triangles from an STL file (binary or ASCII)."""
    return _parse_binary(path) if _is_binary(path) else _parse_ascii(path)


def _object_model_xml(tris: list[tuple], object_id: int = 1) -> str:
    """Build a 3D/Objects/*.model XML string for a single mesh."""
    verts, tris_xml = _mesh_body(tris, "     ")
    return (
        _OBJ_MODEL_HEADER
        + ' <resources>\n'
        + f'  <object id="{object_id}" type="model">\n'
          '   <mesh>\n'
          '    <vertices>\n'
        + verts
        + '\n    </vertices>\n'
          '    <triangles>\n'
        + tris_xml
        + '\n    </triangles>\n'
          '   </mesh>\n'
          '  </object>\n'
          ' </resources>\n'
          '</model>'
    )


def inject_stls_into_3mf(
    template_path: str,
    stl_paths: list[str],
    out_path: str,
    quantities: list[int] | None = None,
) -> None:
    """Build a 3MF that carries settings from *template_path* and geometry from *stl_paths*.

    The template's Metadata/project_settings.config (with all printer fields) is preserved
    verbatim. All geometry in the template is discarded and replaced with fresh objects
    built from the supplied STL files. The result is ready for OrcaSlicer --arrange.

    *quantities* (aligned with *stl_paths*, default 1 each) yields that many build items per
    STL; all copies of one STL reference a single shared mesh file.

    Raises ValueError if the template lacks Metadata/project_settings.config, or if
    *quantities* does not match *stl_paths* in length.
    """
    if quantities is None:
        quantities = [1] * len(stl_paths)
    if len(quantities) != len(stl_paths):
        raise ValueError("quantities must have the same length as stl_paths")

    with zipfile.ZipFile(template_path, "r") as src:
        names = src.namelist()
        if "Metadata/project_settings.config" not in names:
            raise ValueError("Template 3MF is missing Metadata/project_settings.config")
        project_settings = src.read("Metadata/project_settings.config")

    object_files: dict[str, bytes] = {}
    resources_parts: list[str] = []
    build_parts: list[str] = []
    rels_parts: list[str] = []

    wrapper_id = 0
    for i, (stl_path, qty) in enumerate(zip(stl_paths, quantities), start=1):
        stem = os.path.splitext(os.path.basename(stl_path))[0]
        obj_path = f"3D/Objects/{stem}_{i}.model"

        tris = parse_stl_triangles(stl_path)
        if not tris:
            raise ValueError(f"No triangles found in '{os.path.basename(stl_path)}' (empty or unparseable STL)")
        object_files[obj_path] = _object_model_xml(tris, i).encode("utf-8")

        for _ in range(qty):
            wrapper_id += 2  # 2, 4, 6, … — matches OrcaSlicer component/wrapper pattern
            resources_parts.append(
                f'  <object id="{wrapper_id}" type="model">\n'
                f'   <components>\n'
                f'    <component p:path="/{obj_path}" objectid="{i}"'
                f' transform="1 0 0 0 1 0 0 0 1 0 0 0"/>\n'
                f'   </components>\n'
                f'  </object>'
            )
            build_parts.append(f'  <item objectid="{wrapper_id}" printable="1"/>')
        rels_parts.append(
            f' <Relationship Target="/{obj_path}" Id="rel-{i}"'
            f' Type="{_REL_TYPE_3D}"/>'
        )

    main_model = (
        _OBJ_MODEL_HEADER
        + ' <resources>\n'
        + '\n'.join(resources_parts)
        + '\n </resources>\n'
          ' <build>\n'
        + '\n'.join(build_parts)
        + '\n </build>\n'
          '</model>'
    )

    model_rels = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        f'<Relationships xmlns="{_NS_REL}">\n'
        + '\n'.join(rels_parts)
        + '\n</Relationships>'
    )

    with zipfile.ZipFile(out_path, "w", compression=zipfile.ZIP_DEFLATED) as dst:
        dst.writestr("[Content_Types].xml", _CONTENT_TYPES)
        dst.writestr("_rels/.rels", _RELS)
        dst.writestr("Metadata/project_settings.config", project_settings)
        dst.writestr("3D/3dmodel.model", main_model.encode("utf-8"))
        dst.writestr("3D/_rels/3dmodel.model.rels", model_rels.encode("utf-8"))
        for path, content in object_files.items():
            dst.writestr(path, content)


# OrcaSlicer 2.3.x/2.4.x on Linux segfaults during --slice when certain metadata
# values in .model files contain version strings.  Two known triggers:
#   - <metadata name="Application">BambuStudio-2.3.2</metadata>  (dash-version suffix)
#   - <metadata name="OrcaSlicer">2.4.1</metadata>               (bare version, v2.4.1+)
# Application is NOT just informational: without it Orca treats a Bambu/Orca project as a
# generic 3MF, drops per-part filament assignments, and with several filaments can slice
# only the first layer while reporting success. So a slice on the default install keeps it
# (see keep_generator); the crash was never seen on 2.5.x.
_VERSION_META_RE = re.compile(
    r'[ \t]*<metadata\s+name="(?:Application|OrcaSlicer)"\s*>[^<]*</metadata>\r?\n?',
    re.IGNORECASE,
)
_ORCA_TAG_META_RE = re.compile(
    r'[ \t]*<metadata\s+name="OrcaSlicer"\s*>[^<]*</metadata>\r?\n?',
    re.IGNORECASE,
)


# Uncompressed-size ceiling for a 3MF we rewrite in memory (decompression-bomb guard).
MAX_3MF_UNCOMPRESSED_BYTES = int(os.environ.get("MAX_3MF_UNCOMPRESSED_BYTES", 2 * 1024**3))


def strip_application_version(src_path: str, dst_path: str, fix_settings: bool = True,
                              keep_generator: bool = False) -> list[str]:
    """Copy *src_path* to *dst_path* with two fixes for OrcaSlicer Linux slice bugs:

    1. Remove version-bearing metadata tags from .model files to avoid segfaults
       (triggered by Application/OrcaSlicer metadata in both v2.3.x and v2.4.x).
       With *keep_generator* only the OrcaSlicer tag goes; Application stays, and the
       caller must pass ``--allow-newer-file`` (Bambu versions read as newer than Orca's).

    2. Add the per-layer ``G92 E0`` OrcaSlicer requires for relative extrusion when
       project_settings.config lacks it (see ``ensure_extruder_reset_per_layer``).
       Also repairs ``filament_ids`` (see ``normalize_filament_ids``), whose absence
       segfaults ``--export-3mf``, and replaces Bambu "-1 = auto" values Orca rejects
       (see ``replace_bambu_auto_sentinels``).
       Skipped when *fix_settings* is False (e.g. arrange, whose output keeps its settings).

    Returns a note per rewritten setting value, for the job log.
    """
    import json as _json

    notes: list[str] = []
    with zipfile.ZipFile(src_path, "r") as src:
        infos = src.infolist()
        if len({i.filename for i in infos}) != len(infos):
            raise ValueError("3MF contains duplicate entry names")
        budget = MAX_3MF_UNCOMPRESSED_BYTES  # enforced on bytes actually decompressed, not zip headers
        with zipfile.ZipFile(dst_path, "w", compression=zipfile.ZIP_DEFLATED) as dst:
            for item in infos:
                chunks = []
                with src.open(item) as fh:
                    while chunk := fh.read(1024 * 1024):
                        budget -= len(chunk)
                        if budget < 0:
                            raise ValueError(f"3MF expands past {MAX_3MF_UNCOMPRESSED_BYTES} bytes")
                        chunks.append(chunk)
                data = b"".join(chunks)
                if item.filename.endswith(".model"):
                    text = data.decode("utf-8", errors="replace")
                    text = (_ORCA_TAG_META_RE if keep_generator else _VERSION_META_RE).sub("", text)
                    data = text.encode("utf-8")
                elif fix_settings and item.filename == "Metadata/project_settings.config":
                    try:
                        cfg = _json.loads(data.decode("utf-8"))
                        changed = normalize_filament_ids(cfg)
                        changed = ensure_extruder_reset_per_layer(cfg) or changed
                        sentinel_notes = replace_bambu_auto_sentinels(cfg)
                        if changed or sentinel_notes:
                            data = _json.dumps(cfg, ensure_ascii=False, indent=2).encode("utf-8")
                            notes.extend(sentinel_notes)
                    except Exception:
                        pass
                dst.writestr(item, data)
    return notes


def stl_min_z(stl_path: str) -> float:
    """Lowest Z coordinate of an STL's vertices (0.0 if it has no triangles)."""
    tris = parse_stl_triangles(stl_path)
    return min((v[2] for tri in tris for v in tri), default=0.0)


_BUILD_ITEM_RE = re.compile(r'(<item\b[^>]*?\btransform=")([^"]*)(")')


def restore_build_item_z(packed_path: str, z_offsets: list[float]) -> None:
    """Add z_offsets[k] to the Z translation of the build item for input instance k.

    OrcaSlicer re-seats every object at min Z = 0 on load; call this to put each
    instance back at its input STL's min Z. Valid only when no X/Y rotation was applied.
    Orca reorders and renumbers objects, so instance k is found via the
    `source_object_id` it records in Metadata/model_settings.config (the input position).
    Rewrites *packed_path* in place; raises ValueError if the 3MF doesn't match z_offsets.
    """
    with zipfile.ZipFile(packed_path, "r") as src:
        entries = [(info, src.read(info.filename)) for info in src.infolist()]
    files = {info.filename: data for info, data in entries}

    source_of = pack_source_indices(files.get(MODEL_SETTINGS, b"<config/>"))

    text = files["3D/3dmodel.model"].decode("utf-8")
    items = list(_BUILD_ITEM_RE.finditer(text))
    if len(items) != len(z_offsets):
        raise ValueError(f"packed 3MF has {len(items)} build items, expected {len(z_offsets)}")

    def _shift(m: re.Match) -> str:
        oid = re.search(r'objectid="(\d+)"', m.group(0)).group(1)
        k = source_of.get(oid)
        if k is None or not 0 <= k < len(z_offsets):
            raise ValueError(f"build item {oid} has no valid source_object_id")
        vals = m.group(2).split()
        vals[11] = repr(float(vals[11]) + z_offsets[k])
        return m.group(1) + " ".join(vals) + m.group(3)

    files["3D/3dmodel.model"] = _BUILD_ITEM_RE.sub(_shift, text).encode("utf-8")

    with zipfile.ZipFile(packed_path, "w", compression=zipfile.ZIP_DEFLATED) as dst:
        for info, _ in entries:
            dst.writestr(info.filename, files[info.filename])


def _build_item_worlds(path: str) -> list[tuple[str, str, list[tuple[float, float, float]]]]:
    """Per build item, in build order: (objectid, name, world-space vertices).

    Row-vector 3MF transforms (`v' = v·R + t`), nested components and the per-part
    `matrix` in Metadata/model_settings.config (matched to components by index) are applied.
    """
    from defusedxml import ElementTree as ET  # 3MFs are untrusted uploads: reject DTDs/entities

    def _tf(s: str | None) -> list[float]:
        return [float(x) for x in s.split()] if s else [1, 0, 0, 0, 1, 0, 0, 0, 1, 0, 0, 0]

    def _mul(a: list[float], b: list[float]) -> list[float]:
        """Apply a then b (row-vector convention)."""
        r = [sum(a[3 * i + k] * b[3 * k + j] for k in range(3)) for i in range(3) for j in range(3)]
        t = [sum(a[9 + k] * b[3 * k + j] for k in range(3)) + b[9 + j] for j in range(3)]
        return r + t

    def _part_matrix(s: str) -> list[float]:
        """Orca's 4x4 row-major column-vector matrix -> 12-number row-vector transform."""
        m = [float(x) for x in s.split()]
        return [m[0], m[4], m[8], m[1], m[5], m[9], m[2], m[6], m[10], m[3], m[7], m[11]]

    def _local(tag: str) -> str:
        return tag.rsplit("}", 1)[-1]

    with zipfile.ZipFile(path, "r") as z:
        def _root(name: str):
            return ET.fromstring(z.read(name.lstrip("/")))

        part_tf: dict[str, list[list[float]]] = {}
        names: dict[str, str] = {}
        if "Metadata/model_settings.config" in z.namelist():
            for o in _root("Metadata/model_settings.config").findall("object"):
                part_tf[o.get("id")] = [
                    _part_matrix(md.get("value"))
                    for p in o.findall("part") for md in p.findall("metadata") if md.get("key") == "matrix"
                ]
                names[o.get("id")] = next(
                    (md.get("value") for md in o.findall("metadata") if md.get("key") == "name"), "")

        models: dict[str, dict] = {}

        def _objects(name: str) -> dict:
            if name not in models:
                models[name] = {o.get("id"): o for el in _root(name) for o in el if _local(o.tag) == "object"}
            return models[name]

        def _verts(model: str, oid: str, tf: list[float], parts: list[list[float]], out: list) -> None:
            obj = _objects(model)[oid]
            mesh = next((c for c in obj if _local(c.tag) == "mesh"), None)
            if mesh is not None:
                for v in mesh.iter():
                    if _local(v.tag) == "vertex":
                        x, y, zz = float(v.get("x")), float(v.get("y")), float(v.get("z"))
                        out.append((x * tf[0] + y * tf[3] + zz * tf[6] + tf[9],
                                    x * tf[1] + y * tf[4] + zz * tf[7] + tf[10],
                                    x * tf[2] + y * tf[5] + zz * tf[8] + tf[11]))
            comps = next((c for c in obj if _local(c.tag) == "components"), None)
            if comps is not None:
                comp_list = list(comps)
                for i, c in enumerate(comp_list):
                    ctf = _tf(c.get("transform"))
                    if len(parts) == len(comp_list):
                        ctf = _mul(parts[i], ctf)
                    sub = next((v for k, v in c.attrib.items() if k.endswith("}path") or k == "path"), None)
                    _verts((sub or model).lstrip("/"), c.get("objectid"), _mul(ctf, tf), [], out)

        main = "3D/3dmodel.model"
        # Default matters: a bare StopIteration can't cross asyncio.to_thread on py3.12 and hangs the caller.
        build = next((el for el in _root(main) if _local(el.tag) == "build"), None)
        if build is None:
            raise ValueError(f"{main} has no <build> element")
        result = []
        for item in build:
            oid = item.get("objectid")
            verts: list = []
            _verts(main, oid, _tf(item.get("transform")), part_tf.get(oid, []), verts)
            result.append((oid, names.get(oid, ""), verts))
        return result


def _shape_key(name: str, verts: list[tuple[float, float, float]]) -> tuple:
    """Identity that survives rigid motion: object name + sorted vertex distances from the centroid."""
    uniq = sorted({(round(x, 3), round(y, 3), round(z, 3)) for x, y, z in verts})
    n = len(uniq) or 1
    cx, cy, cz = (sum(v[i] for v in uniq) / n for i in range(3))
    dists = sorted(round(((x - cx) ** 2 + (y - cy) ** 2 + (z - cz) ** 2) ** 0.5, 2) for x, y, z in uniq)
    return (name, hash(tuple(dists)))


def restore_z_from_source(source_path: str, packed_path: str) -> None:
    """Shift each object of *packed_path* up by its min Z in *source_path* (Orca re-seats at 0).

    Objects are matched across the two files by (name, shape): Orca reorders and renumbers
    objects, but keeps names and rigid geometry. Identical (name, shape) twins are paired in
    build order. Only valid when Orca applied no X/Y rotation. Rewrites *packed_path* in place;
    raises ValueError if the objects can't be paired.
    """
    from collections import defaultdict

    pending: dict[tuple, list[float]] = defaultdict(list)
    for _, name, verts in _build_item_worlds(source_path):
        pending[_shape_key(name, verts)].append(min((v[2] for v in verts), default=0.0))

    shifts: dict[str, float] = {}
    for oid, name, verts in _build_item_worlds(packed_path):
        zs = pending.get(_shape_key(name, verts))
        if not zs:
            raise ValueError(f"object {oid} ('{name}') has no counterpart in the source 3MF")
        shifts[oid] = zs.pop(0)

    with zipfile.ZipFile(packed_path, "r") as src:
        entries = [(info, src.read(info.filename)) for info in src.infolist()]
    files = {info.filename: data for info, data in entries}
    text = files["3D/3dmodel.model"].decode("utf-8")

    def _shift(m: re.Match) -> str:
        oid = re.search(r'objectid="(\d+)"', m.group(0)).group(1)
        vals = m.group(2).split()
        vals[11] = repr(float(vals[11]) + shifts[oid])
        return m.group(1) + " ".join(vals) + m.group(3)

    files["3D/3dmodel.model"] = _BUILD_ITEM_RE.sub(_shift, text).encode("utf-8")
    with zipfile.ZipFile(packed_path, "w", compression=zipfile.ZIP_DEFLATED) as dst:
        for info, _ in entries:
            dst.writestr(info.filename, files[info.filename])
