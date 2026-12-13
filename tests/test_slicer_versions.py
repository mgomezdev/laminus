"""Slicer version pinning (BIZ-416): extra OrcaSlicer installs under ORCA_VERSIONS_DIR are listed, a slice can name one
with `slicer_version`, and an uninstalled release is a 422 before any job exists."""
import stat

import pytest
from fastapi.testclient import TestClient

import app.main as main_mod
from app.profile_catalog import ProfileCatalog


def _install(root, version):
    d = root / version
    d.mkdir(parents=True)
    b = d / "orcaslicer"
    b.write_text("#!/bin/sh\n")
    b.chmod(b.stat().st_mode | stat.S_IXUSR)
    return str(b)


@pytest.fixture
def versions(tmp_path, monkeypatch):
    root = tmp_path / "versions"
    root.mkdir()
    pinned = _install(root, "2.2.0")
    (root / "broken").mkdir()                          # no binary: not an install
    monkeypatch.setattr(main_mod, "ORCA_VERSIONS_DIR", str(root))
    monkeypatch.setattr(main_mod, "_orca_version", lambda: "2.5.1")
    return {"pinned": pinned}


def test_versions_lists_default_and_extra_installs(versions):
    r = TestClient(main_mod.app).get("/api/v1/slicer/versions")
    assert r.status_code == 200
    assert r.json() == {"default": "2.5.1", "versions": ["2.5.1", "2.2.0"]}


def test_versions_without_extra_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(main_mod, "ORCA_VERSIONS_DIR", str(tmp_path / "missing"))
    monkeypatch.setattr(main_mod, "_orca_version", lambda: "2.5.1")
    assert main_mod._slicer_versions() == {"default": "2.5.1", "versions": ["2.5.1"]}


def test_binary_resolution(versions):
    assert main_mod._orca_binary_for(None) == main_mod.ORCA_BINARY
    assert main_mod._orca_binary_for("2.5.1") == main_mod.ORCA_BINARY      # naming the default = the default install
    assert main_mod._orca_binary_for(" 2.2.0 ") == versions["pinned"]
    with pytest.raises(ValueError):
        main_mod._orca_binary_for("1.0.0")


def _catalog(profile_tree):
    cat = ProfileCatalog(system_dir=profile_tree["system_dir"], user_dir=profile_tree["user_dir"])
    cat.build()
    data = cat.as_dict()
    process = next(p for p in data["process"] if p["name"] == "0.20mm Standard @BBL X1E")
    return cat, data["machine"][0]["uuid"], process["uuid"], data["filament"][0]["uuid"]


def _stl():
    import struct
    tri = struct.pack("<12fH", 0, 0, 1, 0, 0, 0, 10, 0, 0, 0, 10, 0, 0)
    return b"\0" * 80 + struct.pack("<I", 1) + tri


def test_pinned_slice_runs_the_pinned_binary(versions, profile_tree, monkeypatch):
    cat, m, p, f = _catalog(profile_tree)
    monkeypatch.setattr(main_mod, "catalog", cat)
    seen = {}

    async def fake_task(**kw):
        seen.update(kw)
    monkeypatch.setattr(main_mod, "run_orcaslicer_task", fake_task)
    data = {"machine_uuid": m, "process_uuid": p, "filament_uuids": f'["{f}"]', "plate": "1"}
    client = TestClient(main_mod.app)
    r = client.post("/api/v1/jobs", files={"file": ("m.stl", _stl(), "application/octet-stream")},
                    data={**data, "slicer_version": "2.2.0"})
    assert r.status_code == 202, r.text
    assert seen["binary"] == versions["pinned"]
    r = client.post("/api/v1/jobs", files={"file": ("m.stl", _stl(), "application/octet-stream")}, data=data)
    assert r.status_code == 202
    assert seen["binary"] is None                                           # unpinned: the default install


def test_unknown_version_is_422_and_creates_no_job(versions, profile_tree, monkeypatch):
    cat, m, p, f = _catalog(profile_tree)
    monkeypatch.setattr(main_mod, "catalog", cat)
    before = set(main_mod.jobs)
    r = TestClient(main_mod.app).post(
        "/api/v1/jobs", files={"file": ("m.stl", _stl(), "application/octet-stream")},
        data={"machine_uuid": m, "process_uuid": p, "filament_uuids": f'["{f}"]', "plate": "1", "slicer_version": "9.9"})
    assert r.status_code == 422
    assert "not installed" in r.json()["error"]["message"]
    assert set(main_mod.jobs) == before


def test_prepared_slice_rejects_unknown_version(versions):
    r = TestClient(main_mod.app).post(
        "/api/v1/slice/prepared", files={"file": ("m.3mf", b"PK", "application/octet-stream")},
        data={"plate": "1", "slicer_version": "9.9"})
    assert r.status_code == 422
