"""A broken mesh is repaired and reported; Orca's plate warnings reach the job."""
import asyncio
import json
import os
import struct

import pytest

import app.main as m
from app.mesh_check import bad_edge_count
from app.stl_to_3mf import stl_to_3mf
from tests.test_stl_to_3mf import _CUBE_FACES


def _stl(tmp_path, faces):
    corners = [(x, y, z) for x, y, z in
               [(0, 0, 0), (9, 0, 0), (9, 9, 0), (0, 9, 0), (0, 0, 9), (9, 0, 9), (9, 9, 9), (0, 9, 9)]]
    path = tmp_path / "m.stl"
    body = b"".join(struct.pack("<12fH", 0, 0, 0, *[c for i in f for c in corners[i]], 0) for f in faces)
    path.write_bytes(b"\0" * 80 + struct.pack("<I", len(faces)) + body)
    out = str(tmp_path / "m.3mf")
    stl_to_3mf(str(path), out)
    return out


def test_sound_mesh_has_no_bad_edges(tmp_path):
    assert bad_edge_count(_stl(tmp_path, _CUBE_FACES)) == 0


@pytest.mark.parametrize("faces, bad", [
    (_CUBE_FACES[1:], 3),                                   # one facet missing
    ([_CUBE_FACES[0][::-1], *_CUBE_FACES[1:]], 3),          # one facet flipped
])
def test_broken_mesh_is_counted(tmp_path, faces, bad):
    assert bad_edge_count(_stl(tmp_path, faces)) == bad


def test_edges_shared_by_three_facets_are_left_alone(tmp_path):
    assert bad_edge_count(_stl(tmp_path, [*_CUBE_FACES, _CUBE_FACES[0]])) == 0


class _Orca:
    def __init__(self, outdir, result, ok):
        self.outdir, self.result, self.ok = outdir, result, ok
        self.stdout = asyncio.StreamReader()
        self.stdout.feed_eof()
        self.returncode = None

    async def wait(self):
        with open(os.path.join(self.outdir, "result.json"), "w") as f:
            json.dump(self.result, f)
        if self.ok:
            open(os.path.join(self.outdir, "plate_1.gcode"), "w").write("G1\n")
        self.returncode = 0 if self.ok else 1
        return self.returncode


async def _slice(tmp_path, monkeypatch, faces, result, ok=True):
    out = tmp_path / "out"
    out.mkdir()
    src = _stl(tmp_path, faces)
    calls = []

    async def fake_exec(*argv, **kw):
        calls.append(argv)
        return _Orca(str(out), result, ok)

    monkeypatch.setattr(m.asyncio, "create_subprocess_exec", fake_exec)
    monkeypatch.setattr(m, "_save_jobs", lambda: None)
    monkeypatch.setattr(m, "_history_upsert", lambda *a, **k: None)
    monkeypatch.setitem(m.jobs, "j1", {"logger": m.JobLogger("j1"), "status": "pending"})
    await m.run_orcaslicer_task("j1", src, str(out))
    return m.jobs["j1"], calls[0]


@pytest.mark.asyncio
async def test_broken_mesh_is_repaired_and_reported(tmp_path, monkeypatch):
    job, cmd = await _slice(tmp_path, monkeypatch, _CUBE_FACES[1:], {})
    assert "--repair" in cmd
    assert job["status"] == "completed"
    assert job["warnings"] == ["Broken mesh (3 bad edges): repaired automatically. Check the preview before printing."]


@pytest.mark.asyncio
async def test_sound_mesh_is_not_repaired_and_keeps_orca_warnings(tmp_path, monkeypatch):
    result = {"sliced_plates": [{"warning_message": "floating\nregions"}]}
    job, cmd = await _slice(tmp_path, monkeypatch, _CUBE_FACES, result)
    assert "--repair" not in cmd
    assert job["warnings"] == ["floating regions"]


@pytest.mark.asyncio
async def test_failure_says_why(tmp_path, monkeypatch):
    result = {"error_string": "Failed slicing the model.",
              "sliced_plates": [{"warning_message": "empty layers between 8 and 10"}]}
    job, _ = await _slice(tmp_path, monkeypatch, _CUBE_FACES, result, ok=False)
    assert job["status"] == "failed"
    assert job["error"] == "OrcaSlicer: Failed slicing the model. empty layers between 8 and 10"
