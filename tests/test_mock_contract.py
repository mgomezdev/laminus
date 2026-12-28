"""Run the same HTTP contract assertions against the mock and a live Laminus.

Set LAMINUS_URL to a disposable Laminus with OrcaSlicer to also run the live cases.
"""
from __future__ import annotations

import importlib.util
import io
import json
import os
import struct
import time
import uuid
import zipfile
from pathlib import Path

import httpx
import pytest

fastapi = pytest.importorskip("fastapi", reason="fastapi required")
from fastapi.testclient import TestClient  # noqa: E402

_ROOT = Path(__file__).parent.parent

# ---------------------------------------------------------------------------
# Load real app and mock app
# ---------------------------------------------------------------------------

def _load_mock() -> object:
    """Load mock/server.py as a module."""
    p = _ROOT / "mock" / "server.py"
    spec = importlib.util.spec_from_file_location("laminus_mock_server", p)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


_mock_mod = _load_mock()

# ---------------------------------------------------------------------------
# Fixtures — parametrize the test suite over both clients
# ---------------------------------------------------------------------------

@pytest.fixture(scope="module", params=["mock", "real"])
def client(request):
    if request.param == "mock":
        with TestClient(_mock_mod.app) as mock_client:
            yield mock_client
        return
    url = os.environ.get("LAMINUS_URL")
    if not url:
        pytest.skip("LAMINUS_URL not set (needs live Laminus and OrcaSlicer)")
    with httpx.Client(base_url=url, timeout=60) as live_client:
        deadline = time.monotonic() + 120
        while not live_client.get("/api/v1/health").raise_for_status().json()["catalog_loaded"]:
            assert time.monotonic() < deadline, "Laminus catalog did not become ready"
            time.sleep(0.5)
        yield live_client


# ---------------------------------------------------------------------------
# Field sets — the contract
# ---------------------------------------------------------------------------

HEALTH_FIELDS = {"status", "orca_version", "catalog_loaded", "catalog_building", "active_jobs"}
MACHINE_FIELDS = {"uuid", "name", "manufacturer", "model", "nozzle", "bed_size_x", "bed_size_y", "extruder_count"}
PROCESS_FIELDS = {"uuid", "name", "layer_height", "compatible_printers"}
FILAMENT_FIELDS = {"uuid", "name", "filament_type", "compatible_printers"}
SLICE_START_FIELDS = {"id", "status"}
SLICE_STATUS_FIELDS = {"id", "status", "output_format", "artifact", "error"}
KNOWN_PROFILE_FIELDS = {"machine_uuid", "machine_name", "process_uuid", "process_name", "filament_uuid", "filament_name"}


def _missing(required: set, actual: dict) -> set:
    return required - actual.keys()


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _stl() -> bytes:
    buf = io.BytesIO()
    buf.write(b"contract-test".ljust(80))
    vertices = [(0, 0, 0), (10, 0, 0), (0, 10, 0), (0, 0, 10)]
    faces = [(0, 2, 1), (0, 1, 3), (0, 3, 2), (1, 2, 3)]
    buf.write(struct.pack("<I", len(faces)))
    for face in faces:
        buf.write(struct.pack("<3f", 0, 0, 0))
        for index in face:
            buf.write(struct.pack("<3f", *vertices[index]))
        buf.write(b"\0\0")
    return buf.getvalue()


def _slice_data(client) -> dict:
    profiles = {}
    for kind, name in (
        ("machine", "Elegoo Centauri Carbon 0.4 nozzle"),
        ("process", "0.16mm Optimal @Elegoo CC 0.4 nozzle"),
        ("filament", "Elegoo PLA @ECC"),
    ):
        response = client.get("/api/v1/profiles", params={"type": kind, "q": name})
        assert response.status_code == 200, response.text
        profiles[kind] = next(profile["uuid"] for profile in response.json()["data"] if profile["name"] == name)
    return {
        "machine_uuid": profiles["machine"],
        "process_uuid": profiles["process"],
        "filament_uuids": json.dumps([profiles["filament"]]),
    }


@pytest.fixture(scope="module")
def prepared_3mf(client) -> bytes:
    response = client.post("/api/v1/pack", data=_slice_data(client),
                           files=[("files", ("part.stl", _stl(), "application/octet-stream"))])
    assert response.status_code == 200, response.text
    return response.content


def _finished_job(client, job_id: str) -> dict:
    deadline = time.monotonic() + 60
    while True:
        response = client.get(f"/api/v1/jobs/{job_id}")
        assert response.status_code == 200, response.text
        job = response.json()
        if job["status"] in ("completed", "failed"):
            return job
        assert time.monotonic() < deadline, f"Job did not finish: {job}"
        time.sleep(0.2)


def _known_profile(client: httpx.Client) -> dict:
    r = client.get("/api/v1/test/known-profile")
    assert r.status_code == 200
    return r.json()


def _start_job(client) -> str:
    r = client.post(
        "/api/v1/jobs",
        files={"file": ("m.stl", _stl(), "application/octet-stream")},
        data={**_slice_data(client), "plate": "1"},
    )
    assert r.status_code == 202, f"jobs create failed: {r.text[:200]}"
    return r.json()["id"]


# ---------------------------------------------------------------------------
# Health
# ---------------------------------------------------------------------------

def test_health_200(client):
    assert client.get("/api/v1/health").status_code == 200


def test_health_fields(client):
    data = client.get("/api/v1/health").json()
    assert not _missing(HEALTH_FIELDS, data), _missing(HEALTH_FIELDS, data)


def test_health_catalog_ready(client):
    data = client.get("/api/v1/health").json()
    assert data["catalog_loaded"] is True
    assert data["catalog_building"] is False
    assert isinstance(data["active_jobs"], int)


# ---------------------------------------------------------------------------
# Profiles
# ---------------------------------------------------------------------------

def test_profiles_top_level_keys(client):
    data = client.get("/api/v1/profiles").json()
    assert {"data", "page"} <= data.keys()


def test_profiles_non_empty(client):
    for kind in ("machine", "process", "filament"):
        data = client.get("/api/v1/profiles", params={"type": kind, "limit": 1}).json()["data"]
        assert data and data[0]["type"] == kind


def test_profiles_machine_fields(client):
    m = client.get("/api/v1/profiles", params={"type": "machine"}).json()["data"][0]
    assert not _missing(MACHINE_FIELDS, m), _missing(MACHINE_FIELDS, m)


def test_profiles_process_fields(client):
    p = client.get("/api/v1/profiles", params={"type": "process"}).json()["data"][0]
    assert not _missing(PROCESS_FIELDS, p), _missing(PROCESS_FIELDS, p)


def test_profiles_filament_fields(client):
    f = client.get("/api/v1/profiles", params={"type": "filament"}).json()["data"][0]
    assert not _missing(FILAMENT_FIELDS, f), _missing(FILAMENT_FIELDS, f)


def test_profile_detail_by_uuid(client):
    kp = _known_profile(client)
    for uid in (kp["machine_uuid"], kp["process_uuid"], kp["filament_uuid"]):
        r = client.get(f"/api/v1/profiles/{uid}")
        assert r.status_code == 200
        assert r.json()["uuid"] == uid


def test_profile_detail_404(client):
    assert client.get("/api/v1/profiles/no-such-uuid").status_code == 404


def test_profiles_broken_fields(client):
    """Regression: /api/v1/profiles/broken must be registered before
    /api/v1/profiles/{profile_uuid} - if that ordering regresses, this 404s (swallowed as a
    UUID lookup) instead of 200ing."""
    r = client.get("/api/v1/profiles/broken")
    assert r.status_code == 200
    body = r.json()
    assert "count" in body and "broken" in body
    assert isinstance(body["broken"], list)


def test_profiles_rescan_starts(client):
    r = client.post("/api/v1/profiles/rescan")
    assert r.status_code == 200
    assert "status" in r.json()


def test_merged_config_returns_dict(client):
    kp = _known_profile(client)
    r = client.post(
        "/api/v1/profiles/merged-config",
        json={
            "machine_uuid": kp["machine_uuid"],
            "process_uuid": kp["process_uuid"],
            "filament_uuids": [kp["filament_uuid"]],
        },
    )
    assert r.status_code == 200
    assert isinstance(r.json(), dict)
    assert len(r.json()) > 0


# ---------------------------------------------------------------------------
# Known-profile helper endpoint
# ---------------------------------------------------------------------------

def test_known_profile_fields(client):
    r = client.get("/api/v1/test/known-profile")
    assert r.status_code == 200
    assert not _missing(KNOWN_PROFILE_FIELDS, r.json()), _missing(KNOWN_PROFILE_FIELDS, r.json())


def test_known_profile_uuids_in_catalog(client):
    kp = _known_profile(client)
    for field, uid in [("machine_uuid", kp["machine_uuid"]), ("process_uuid", kp["process_uuid"]), ("filament_uuid", kp["filament_uuid"])]:
        r = client.get(f"/api/v1/profiles/{uid}")
        assert r.status_code == 200, f"{field} {uid!r} not in catalog"


def test_known_profile_by_machine_name(client):
    """Requesting the default machine by name returns that same triple."""
    default = _known_profile(client)
    r = client.get("/api/v1/test/known-profile", params={"machine_name": default["machine_name"]})
    assert r.status_code == 200
    assert r.json() == default


def test_known_profile_unknown_machine_name_404s(client):
    r = client.get("/api/v1/test/known-profile", params={"machine_name": "No Such Printer Ever"})
    assert r.status_code == 404


# ---------------------------------------------------------------------------
# Slice lifecycle
# ---------------------------------------------------------------------------

def test_slice_start_fields(client):
    r = client.post(
        "/api/v1/jobs",
        files={"file": ("m.stl", _stl(), "application/octet-stream")},
        data={**_slice_data(client), "plate": "1"},
    )
    assert r.status_code == 202
    assert not _missing(SLICE_START_FIELDS, r.json())


@pytest.mark.parametrize(
    "export_name",
    ["/config/user/default/machine/evil.json", "../../../data/jobs.json", "nota3mf.txt"],
)
def test_slice_start_rejects_unsafe_export_3mf(client, export_name):
    """export_3mf reaches OrcaSlicer as --export-3mf and is joined onto the output
    dir, so a path component or a non-.3mf suffix must be refused. Mock and real
    must agree — otherwise a test passes against the mock while the real service
    rejects the identical request."""
    kp = _known_profile(client)
    r = client.post(
        "/api/v1/jobs",
        files={"file": ("m.stl", _stl(), "application/octet-stream")},
        data={
            "machine_uuid": kp["machine_uuid"],
            "process_uuid": kp["process_uuid"],
            "filament_uuids": json.dumps([kp["filament_uuid"]]),
            "plate": "1",
            "export_3mf": export_name,
        },
    )
    assert r.status_code == 422


def test_slice_prepared_fields(client, prepared_3mf):
    r = client.post(
        "/api/v1/slice/prepared",
        files={"file": ("m.3mf", prepared_3mf, "application/octet-stream")},
        data={"plate": "1"},
    )
    assert r.status_code == 200
    assert "job_id" in r.json()


def test_slice_prepared_rejects_unsafe_export_3mf(client, prepared_3mf):
    r = client.post(
        "/api/v1/slice/prepared",
        files={"file": ("m.3mf", prepared_3mf, "application/octet-stream")},
        data={"plate": "1", "export_3mf": "../../../data/jobs.json"},
    )
    assert r.status_code == 422


def test_slice_status_fields(client):
    data = _finished_job(client, _start_job(client))
    assert not _missing(SLICE_STATUS_FIELDS, data)
    assert data["error"] is None or isinstance(data["error"], str)


def test_slice_download_returns_bytes(client):
    job_id = _start_job(client)
    job = _finished_job(client, job_id)
    assert job["status"] == "completed", job
    r = client.get(f"/api/v1/jobs/{job_id}/artifact")
    assert r.status_code == 200
    assert len(r.content) > 0


def test_slice_status_404_unknown(client):
    assert client.get("/api/v1/jobs/nonexistent-id-xyz").status_code == 404


# ---------------------------------------------------------------------------
# Pack / Arrange
# ---------------------------------------------------------------------------

def test_pack_returns_zip(client):
    r = client.post(
        "/api/v1/pack",
        files=[("files", ("m.stl", _stl(), "application/octet-stream"))],
        data={"bed_x": "200", "bed_y": "200", "bed_z": "200"},
    )
    assert r.status_code == 200
    assert zipfile.ZipFile(io.BytesIO(r.content)).read("Metadata/plate_1.png").startswith(b"\x89PNG")


def test_arrange_returns_zip(client, prepared_3mf):
    r = client.post(
        "/api/v1/arrange",
        files={"file": ("m.3mf", prepared_3mf, "application/octet-stream")},
        data={"arrange": "true", "orient": "true"},
    )
    assert r.status_code == 200
    assert zipfile.is_zipfile(io.BytesIO(r.content))


# ---------------------------------------------------------------------------
# Neutral (model / nozzle-variant) API
# ---------------------------------------------------------------------------

CANDIDATE_FIELDS = {"ref", "uuid", "name", "nozzle_diameter_mm", "flow", "confidence", "match_reason"}
VARIANT_FIELDS = {"ref", "uuid", "name", "nozzle_diameter_mm", "flow", "is_default_guess"}
PRESET_FIELDS = {"ref", "uuid", "name", "kind"}


def _model_query(client: TestClient) -> dict:
    m = next(m for m in client.get("/api/v1/profiles", params={"type": "machine"}).json()["data"] if m.get("manufacturer") and m.get("model"))
    return {"manufacturer": m["manufacturer"], "model": m["model"]}


def _suggested_ref(client: TestClient) -> str:
    return client.post("/api/v1/profiles/machines/suggest", json=_model_query(client)).json()["candidates"][0]["ref"]


def test_neutral_suggest_fields_and_version_header(client):
    r = client.post("/api/v1/profiles/machines/suggest", json=_model_query(client))
    assert r.status_code == 200
    body = r.json()
    assert r.headers["X-Catalog-Version"] == body["catalog_version"]
    top = body["candidates"][0]
    assert not _missing(CANDIDATE_FIELDS, top)
    assert top["match_reason"] == "exact_model" and top["flow"] in ("standard", "high_flow")


def test_neutral_suggest_no_match_is_empty(client):
    r = client.post("/api/v1/profiles/machines/suggest", json={"manufacturer": "Nobody", "model": "Zzz9000"})
    assert r.status_code == 200 and r.json()["candidates"] == []


def test_neutral_variants_one_default(client):
    v = client.post("/api/v1/profiles/models/variants", json=_model_query(client)).json()["variants"]
    assert v and not _missing(VARIANT_FIELDS, v[0])
    assert sum(x["is_default_guess"] for x in v) == 1


def test_neutral_presets_fields_and_kind_filter(client):
    ref = _suggested_ref(client)
    presets = client.get(f"/api/v1/profiles/machines/{ref}/presets").json()["presets"]
    assert {p["kind"] for p in presets} == {"process", "filament"}
    assert not _missing(PRESET_FIELDS, presets[0])
    only = client.get(f"/api/v1/profiles/machines/{ref}/presets?kind=process").json()["presets"]
    assert only and {p["kind"] for p in only} == {"process"}


def test_neutral_presets_unknown_ref_404(client):
    r = client.get("/api/v1/profiles/machines/machine:nope/presets")
    assert r.status_code == 404 and r.json()["error"] == "unknown_machine_ref"


def test_neutral_supports(client):
    ref = _suggested_ref(client)
    ok = client.get(f"/api/v1/profiles/machines/{ref}/supports").json()
    assert ok["supported"] is True and ok["reason"] is None
    bad = client.get(f"/api/v1/profiles/machines/{ref}/supports?bed_x=1&bed_y=1").json()
    assert bad["reason"] == "bed_mismatch"
    unk = client.get("/api/v1/profiles/machines/machine:nope/supports")
    assert unk.status_code == 200 and unk.json()["reason"] == "unknown_machine_ref"


# ---------------------------------------------------------------------------
# /api/v1/v1
# ---------------------------------------------------------------------------

JOB_VIEW_FIELDS = {"id", "status", "filename", "output_format", "error", "artifact", "links"}


def _v1_create_job(client: httpx.Client, headers: dict | None = None) -> httpx.Response:
    return client.post(
        "/api/v1/jobs",
        files={"file": ("m.stl", _stl(), "application/octet-stream")},
        data={**_slice_data(client), "plate": "1"},
        headers=headers,
    )


def test_v1_health(client):
    r = client.get("/api/v1/health")
    assert r.status_code == 200
    assert not _missing(HEALTH_FIELDS, r.json())
    assert r.headers["API-Version"] == "v1" and r.headers["X-Request-ID"]


def test_v1_discovery(client):
    body = client.get("/api/v1").json()
    assert body["api_version"] == "v1" and "v1" in body["supported_versions"]
    assert "features" in body and "limits" in body


def test_v1_profiles_flat_typed_and_paginated(client):
    body = client.get("/api/v1/profiles").json()
    assert {"data", "page"} <= body.keys() and {"limit", "next_cursor"} <= body["page"].keys()
    assert body["data"]
    assert all("uuid" in p and p["type"] in {"machine", "process", "filament"} for p in body["data"])
    only = client.get("/api/v1/profiles", params={"type": "machine"}).json()["data"]
    assert only and {p["type"] for p in only} == {"machine"}


def test_v1_profiles_cursor_walk_has_no_gaps_or_repeats(client):
    seen, cursor = [], None
    for _ in range(500):
        params = {"limit": 1, **({"cursor": cursor} if cursor else {})}
        body = client.get("/api/v1/profiles", params=params).json()
        seen += [p["uuid"] for p in body["data"]]
        cursor = body["page"]["next_cursor"]
        if cursor is None:
            break
    assert len(seen) == len(set(seen)) >= 3


def test_v1_profiles_bad_cursor_is_enveloped_422(client):
    r = client.get("/api/v1/profiles", params={"cursor": "not-a-cursor"})
    assert r.status_code == 422 and r.json()["error"]["code"] == "invalid_cursor"


def test_v1_profile_detail_and_404_envelope(client):
    kp = _known_profile(client)
    assert client.get(f"/api/v1/profiles/{kp['machine_uuid']}").json()["uuid"] == kp["machine_uuid"]
    r = client.get("/api/v1/profiles/no-such-uuid")
    assert r.status_code == 404 and r.json()["error"]["code"] == "profile_not_found"
    assert r.json()["request_id"] == r.headers["X-Request-ID"]


def test_v1_profiles_broken_not_swallowed_by_uuid_route(client):
    r = client.get("/api/v1/profiles/broken")
    assert r.status_code == 200 and "broken" in r.json()


def test_v1_profiles_rescan_and_merged_config(client):
    assert client.post("/api/v1/profiles/rescan").status_code == 200
    kp = _known_profile(client)
    r = client.post("/api/v1/profiles/merged-config", json={
        "machine_uuid": kp["machine_uuid"], "process_uuid": kp["process_uuid"],
        "filament_uuids": [kp["filament_uuid"]]})
    assert r.status_code == 200 and isinstance(r.json(), dict) and r.json()


def test_v1_neutral_profile_routes(client):
    q = _model_query(client)
    cands = client.post("/api/v1/profiles/machines/suggest", json=q).json()["candidates"]
    assert cands and not _missing(CANDIDATE_FIELDS, cands[0])
    variants = client.post("/api/v1/profiles/models/variants", json=q).json()["variants"]
    assert variants and not _missing(VARIANT_FIELDS, variants[0])
    ref = cands[0]["ref"]
    presets = client.get(f"/api/v1/profiles/machines/{ref}/presets").json()["presets"]
    assert {p["kind"] for p in presets} == {"process", "filament"}
    assert client.get(f"/api/v1/profiles/machines/{ref}/supports").json()["supported"] is True


def test_v1_job_lifecycle(client):
    r = _v1_create_job(client)
    assert r.status_code == 202, r.text[:200]
    job = r.json()
    assert not _missing(JOB_VIEW_FIELDS, job)
    assert r.headers["Location"] == job["links"]["self"]
    view = _finished_job(client, job["id"])
    assert view["status"] == "completed" and view["artifact"]["name"], view
    a = client.get(f"/api/v1/jobs/{job['id']}/artifact")
    assert a.status_code == 200 and len(a.content) > 0
    # The live HTTP server finishes background cleanup after sending the response.
    deadline = time.monotonic() + 5
    while client.get(f"/api/v1/jobs/{job['id']}").raise_for_status().json()["artifact"]["available"]:
        assert time.monotonic() < deadline, "Downloaded artifact was not retired"
        time.sleep(0.05)
    again = client.get(f"/api/v1/jobs/{job['id']}/artifact")
    assert again.status_code == 404 and again.json()["error"]["code"] == "artifact_gone"


def test_v1_job_list_is_paginated(client):
    _v1_create_job(client)
    body = client.get("/api/v1/jobs", params={"limit": 1}).json()
    assert {"data", "page"} <= body.keys() and len(body["data"]) == 1


def test_v1_job_404_is_enveloped(client):
    r = client.get("/api/v1/jobs/nonexistent-id-xyz")
    assert r.status_code == 404 and r.json()["error"]["code"] == "job_not_found"


def test_v1_unknown_path_is_enveloped(client):
    r = client.get("/api/v1/definitely-not-a-route")
    assert r.status_code == 404 and "error" in r.json()


def test_v1_validation_error_is_enveloped(client):
    r = client.post("/api/v1/jobs", files={"file": ("m.stl", _stl())}, data={"plate": "1"})
    assert r.status_code == 422 and r.json()["error"]["code"] == "validation_error"


def test_v1_job_idempotency_replay(client):
    key = {"Idempotency-Key": f"contract-{uuid.uuid4()}"}
    first = _v1_create_job(client, key)
    second = _v1_create_job(client, key)
    assert first.status_code == second.status_code == 202
    assert second.json()["id"] == first.json()["id"]
    assert second.headers["Idempotent-Replay"] == "true"


def test_v1_slice_prepared(client, prepared_3mf):
    r = client.post("/api/v1/slice/prepared",
                    files={"file": ("m.3mf", prepared_3mf, "application/octet-stream")}, data={"plate": "1"})
    assert r.status_code == 200 and "job_id" in r.json()
    job_id = r.json()["job_id"]
    view = _finished_job(client, job_id)
    assert view["status"] == "completed", view
    artifact = client.get(f"/api/v1/jobs/{job_id}/artifact")
    assert artifact.status_code == 200 and artifact.content


def test_v1_pack_and_arrange_return_zip(client, prepared_3mf):
    r = client.post("/api/v1/pack", files=[("files", ("m.stl", _stl(), "application/octet-stream"))],
                    data={"bed_x": "200", "bed_y": "200", "bed_z": "200"})
    assert r.status_code == 200 and zipfile.is_zipfile(io.BytesIO(r.content))
    r = client.post("/api/v1/arrange", files={"file": ("m.3mf", prepared_3mf, "application/octet-stream")},
                    data={"arrange": "true", "orient": "true"})
    assert r.status_code == 200 and zipfile.is_zipfile(io.BytesIO(r.content))


# ---------------------------------------------------------------------------
# Slicer versions (BIZ-416)
# ---------------------------------------------------------------------------

def test_slicer_versions_fields(client):
    body = client.get("/api/v1/slicer/versions").raise_for_status().json()
    assert {"default", "versions"} <= body.keys()
    assert body["default"] in body["versions"]


def test_slice_start_accepts_default_slicer_version(client):
    default = client.get("/api/v1/slicer/versions").json()["default"]
    r = client.post("/api/v1/jobs", files={"file": ("m.stl", _stl(), "application/octet-stream")},
                    data={**_slice_data(client), "plate": "1", "slicer_version": default})
    assert r.status_code == 202


def test_slice_start_rejects_unknown_slicer_version(client):
    r = client.post("/api/v1/jobs", files={"file": ("m.stl", _stl(), "application/octet-stream")},
                    data={**_slice_data(client), "plate": "1", "slicer_version": "0.0.0-not-installed"})
    assert r.status_code == 422
