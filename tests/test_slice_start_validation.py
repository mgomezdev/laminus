"""Validation-failure edge cases for POST /api/v1/jobs that must return 422,
not an unhandled 500, before any OrcaSlicer subprocess is ever launched.

TestClient(app) without a `with` block does not run the FastAPI lifespan (see
test_mock_contract.py, where the same pattern leaves `catalog` as None and the
"real" client parametrization skips) — so it's safe to inject a real,
fixture-built ProfileCatalog directly onto app.main.catalog without it being
raced or clobbered by the background catalog-build task.
"""
import pytest
from fastapi.testclient import TestClient

import app.main as main_mod
from app.profile_catalog import ProfileCatalog
from tests.conftest import write_json


def _catalog_and_uuids(profile_tree):
    cat = ProfileCatalog(system_dir=profile_tree["system_dir"], user_dir=profile_tree["user_dir"])
    cat.build()
    data = cat.as_dict()
    machine = data["machine"][0]
    process = next(p for p in data["process"] if p["name"] == "0.20mm Standard @BBL X1E")
    filament = data["filament"][0]
    return cat, machine["uuid"], process["uuid"], filament["uuid"]


def test_slice_start_rejects_malformed_stl(profile_tree):
    """An STL that fails to parse (truncated/malformed) must 422, not 500
    (regression: struct.error / ValueError from _stl_to_3mf was unhandled)."""
    cat, machine_uuid, process_uuid, filament_uuid = _catalog_and_uuids(profile_tree)
    main_mod.catalog = cat
    client = TestClient(main_mod.app)
    resp = client.post(
        "/api/v1/jobs",
        files={"file": ("bad.stl", b"", "application/octet-stream")},
        data={
            "machine_uuid": machine_uuid,
            "process_uuid": process_uuid,
            "filament_uuids": f'["{filament_uuid}"]',
            "plate": "1",
        },
    )
    assert resp.status_code == 422
    assert "STL" in resp.json()["error"]["message"]


def test_slice_start_rejects_malformed_3mf(profile_tree):
    """A .3mf upload that isn't a valid ZIP (corrupt, truncated, zero-byte) must 422,
    not 500 (regression: zipfile.BadZipFile from embed_project_settings was unhandled)."""
    cat, machine_uuid, process_uuid, filament_uuid = _catalog_and_uuids(profile_tree)
    main_mod.catalog = cat
    client = TestClient(main_mod.app)
    resp = client.post(
        "/api/v1/jobs",
        files={"file": ("bad.3mf", b"not a zip file", "application/octet-stream")},
        data={
            "machine_uuid": machine_uuid,
            "process_uuid": process_uuid,
            "filament_uuids": f'["{filament_uuid}"]',
            "plate": "1",
        },
    )
    assert resp.status_code == 422
    assert "3MF" in resp.json()["error"]["message"]


def test_slice_start_rejects_zero_byte_3mf(profile_tree):
    cat, machine_uuid, process_uuid, filament_uuid = _catalog_and_uuids(profile_tree)
    main_mod.catalog = cat
    client = TestClient(main_mod.app)
    resp = client.post(
        "/api/v1/jobs",
        files={"file": ("empty.3mf", b"", "application/octet-stream")},
        data={
            "machine_uuid": machine_uuid,
            "process_uuid": process_uuid,
            "filament_uuids": f'["{filament_uuid}"]',
            "plate": "1",
        },
    )
    assert resp.status_code == 422


ESCAPING_EXPORT_NAMES = [
    "/config/user/default/machine/evil.json",
    "../../../data/jobs.json",
    "..\\..\\data\\jobs.json",
]


@pytest.mark.parametrize("export_name", ESCAPING_EXPORT_NAMES)
def test_slice_start_rejects_escaping_export_3mf(profile_tree, export_name):
    """export_3mf is passed to OrcaSlicer as --export-3mf and joined onto output_dir.
    An absolute path replaces output_dir outright, so an unvalidated value writes
    anywhere on disk — including the scanned profile volume and /data/jobs.json."""
    cat, machine_uuid, process_uuid, filament_uuid = _catalog_and_uuids(profile_tree)
    main_mod.catalog = cat
    client = TestClient(main_mod.app)
    resp = client.post(
        "/api/v1/jobs",
        files={"file": ("model.3mf", b"not a zip file", "application/octet-stream")},
        data={
            "machine_uuid": machine_uuid,
            "process_uuid": process_uuid,
            "filament_uuids": f'["{filament_uuid}"]',
            "plate": "1",
            "export_3mf": export_name,
        },
    )
    # Rejected before the upload is even parsed, so this cannot be the 3MF-parse 422.
    assert resp.status_code == 422
    assert "3MF" not in resp.json()["error"]["message"]


@pytest.mark.parametrize("export_name", ESCAPING_EXPORT_NAMES)
def test_slice_prepared_rejects_escaping_export_3mf(export_name):
    """/api/v1/slice/prepared takes the same export_3mf field and needs the same guard."""
    client = TestClient(main_mod.app)
    resp = client.post(
        "/api/v1/slice/prepared",
        files={"file": ("model.3mf", b"not a zip file", "application/octet-stream")},
        data={"plate": "1", "export_3mf": export_name},
    )
    assert resp.status_code == 422
    assert "export_3mf" in resp.json()["error"]["message"] or "Filename" in resp.json()["error"]["message"]


def test_slice_start_rewrites_bambu_auto_values_that_arrive_through_extra_config(profile_tree, tmp_path, monkeypatch):
    """A client carrying a Bambu 3MF's own changes (Themis) can send Bambu's "-1 = auto"; Orca rejects it (BIZ-352), so it
    is rewritten to Orca's default after the extra_config merge, like the file's own settings are."""
    import io
    import json
    import struct
    import zipfile as _zip
    cat, machine_uuid, process_uuid, filament_uuid = _catalog_and_uuids(profile_tree)
    original_catalog = main_mod.catalog
    main_mod.catalog = cat
    before = set(main_mod.jobs)
    monkeypatch.setattr(main_mod, "JOBS_DIR", str(tmp_path / "jobs"))
    monkeypatch.setattr(main_mod, "run_orcaslicer_task", lambda **kw: None)     # never launch the slicer
    stl = io.BytesIO()
    stl.write(b"t".ljust(80))
    stl.write(struct.pack("<I", 1))
    for f in (0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 10.0, 0.0, 0.0, 0.0, 10.0, 0.0):
        stl.write(struct.pack("<f", f))
    stl.write(struct.pack("<H", 0))
    try:
        resp = TestClient(main_mod.app).post(
            "/api/v1/jobs",
            files={"file": ("m.stl", stl.getvalue(), "application/octet-stream")},
            data={"machine_uuid": machine_uuid, "process_uuid": process_uuid, "filament_uuids": f'["{filament_uuid}"]',
                  "plate": "1", "extra_config": json.dumps({"raft_first_layer_expansion": "-1", "brim_type": "no_brim"})},
        )
        assert resp.status_code == 202, resp.text
        (prepared,) = (tmp_path / "jobs").glob("*/input/prepared.3mf")
        with _zip.ZipFile(prepared) as zf:
            cfg = json.loads(zf.read("Metadata/project_settings.config"))
        assert (cfg["raft_first_layer_expansion"], cfg["brim_type"]) == ("2", "no_brim")
    finally:
        main_mod.catalog = original_catalog
        for jid in set(main_mod.jobs) - before:
            main_mod.jobs.pop(jid, None)


def test_slice_start_3mf_path_hands_the_rewritten_settings_to_the_slice_task(profile_tree, tmp_path, monkeypatch):
    """The 3MF path (the one Themis sends carried settings on) embeds `target_settings` later, in the slice task: the
    Bambu "-1 = auto" rewrite must already be in what it is handed."""
    import io
    import json
    import zipfile as _zip
    cat, machine_uuid, process_uuid, filament_uuid = _catalog_and_uuids(profile_tree)
    original_catalog = main_mod.catalog
    main_mod.catalog = cat
    before = set(main_mod.jobs)
    seen = {}
    monkeypatch.setattr(main_mod, "JOBS_DIR", str(tmp_path / "jobs"))
    monkeypatch.setattr(main_mod, "run_orcaslicer_task", lambda **kw: seen.update(kw))
    buf = io.BytesIO()
    with _zip.ZipFile(buf, "w") as zf:
        zf.writestr("3D/3dmodel.model", "<model/>")
    try:
        resp = TestClient(main_mod.app).post(
            "/api/v1/jobs",
            files={"file": ("m.3mf", buf.getvalue(), "application/octet-stream")},
            data={"machine_uuid": machine_uuid, "process_uuid": process_uuid, "filament_uuids": f'["{filament_uuid}"]',
                  "plate": "1", "extra_config": json.dumps({"tree_support_wall_count": "-1", "brim_type": "no_brim"})},
        )
        assert resp.status_code == 202, resp.text
        assert (seen["target_settings"]["tree_support_wall_count"], seen["target_settings"]["brim_type"]) == ("0", "no_brim")
    finally:
        main_mod.catalog = original_catalog
        for jid in set(main_mod.jobs) - before:
            main_mod.jobs.pop(jid, None)


def test_slice_start_accepts_a_process_naming_the_user_machines_parent(profile_tree, monkeypatch):
    """A user machine built on a system machine may slice with that machine's processes (Orca's parent-printer rule);
    a process naming some other printer is still refused."""
    import json, os
    cat = ProfileCatalog(system_dir=profile_tree["system_dir"], user_dir=profile_tree["user_dir"])
    cat.build()
    parent = cat.as_dict()["machine"][0]["name"]
    write_json(os.path.join(profile_tree["user_dir"], "default", "machine", "My Printer.json"),
               {"name": "My Printer", "inherits": parent})
    write_json(os.path.join(profile_tree["user_dir"], "default", "process", "Other Only.json"),
               {"name": "Other Only", "layer_height": 0.2, "compatible_printers": ["Someone Else"]})
    cat = ProfileCatalog(system_dir=profile_tree["system_dir"], user_dir=profile_tree["user_dir"])
    cat.build()
    data = cat.as_dict()
    mine = next(m for m in data["machine"] if m["name"] == "My Printer")
    ok = next(p for p in data["process"] if parent in (p.get("compatible_printers") or []))
    bad = next(p for p in data["process"] if p["name"] == "Other Only")
    main_mod.catalog = cat
    client = TestClient(main_mod.app)

    def start(process):
        return client.post("/api/v1/jobs", files={"file": ("bad.stl", b"", "application/octet-stream")},
                           data={"machine_uuid": mine["uuid"], "process_uuid": process["uuid"],
                                 "filament_uuids": f'["{data["filament"][0]["uuid"]}"]', "plate": "1"})
    refused = start(bad)
    assert refused.status_code == 422 and "not compatible" in refused.json()["error"]["message"]
    passed = start(ok)          # gets past the compatibility check; the empty STL then fails to parse
    assert passed.status_code == 422 and "STL" in passed.json()["error"]["message"]
