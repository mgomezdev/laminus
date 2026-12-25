"""Find meshes OrcaSlicer would slice wrongly without repair: holes and flipped facets.

Edges shared by three or more facets are left alone: Orca slices those correctly, detailed models often have a few,
and repairing them rewrites thousands of facets.

A 3MF is read as Orca reads it: by vertex index, with no joining of coincident vertices.
"""
import re
import zipfile
from collections import Counter

_MESH_RE = re.compile(r"<mesh\b[^>]*>(.*?)</mesh>", re.S)
_TRIANGLE_RE = re.compile(r"<triangle\b([^>]*?)/?>")
_CORNER_RE = re.compile(r'\b(v[123])="(\d+)"')


def bad_edge_count(threemf_path: str) -> int:
    """Edges, over every mesh, that bound one facet only (a hole) or two facets running the same way (one is flipped)."""
    bad = 0
    with zipfile.ZipFile(threemf_path) as zf:
        for name in zf.namelist():
            if not name.lower().endswith(".model"):
                continue
            for mesh in _MESH_RE.finditer(zf.read(name).decode("utf-8", "replace")):
                edges: Counter = Counter()
                for tri in _TRIANGLE_RE.finditer(mesh.group(1)):
                    c = dict(_CORNER_RE.findall(tri.group(1)))
                    a, b, d = c.get("v1"), c.get("v2"), c.get("v3")
                    if a is None or b is None or d is None:
                        continue
                    edges.update(((a, b), (b, d), (d, a)))
                seen = set()
                for (u, v), n in edges.items():
                    key = (u, v) if u < v else (v, u)
                    if key in seen:
                        continue
                    seen.add(key)
                    other = edges.get((v, u), 0)
                    if n + other == 1 or (n + other == 2 and n != other):
                        bad += 1
    return bad
