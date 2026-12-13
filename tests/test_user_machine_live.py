"""A custom-named user machine slices with vendor presets that list only its parent, on real OrcaSlicer.

Laminus accepts a process/filament whose `compatible_printers` names a user machine's direct `inherits`
parent (OrcaSlicer's own rule). This proves the real engine slices that combination too, not just that
Laminus lets it through.
"""

import json
import time

import pytest

from tests.test_api_live import BASE, PRESETS, live_api  # noqa: F401  (fixture)
from tests.test_pack_quantities_live import cube_stl

pytestmark = pytest.mark.skipif(not BASE, reason="requires a live Laminus and OrcaSlicer")

PARENT = PRESETS["machine"]
CUSTOM = "Laminus Live Custom CC"
PREFIX = "/api/v1"


def _wait_for(client, name, kind, timeout=120):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        health = client.get(f"{PREFIX}/health").json()
        if health["catalog_loaded"] and not health["catalog_building"]:
            data = client.get(f"{PREFIX}/profiles", params={"type": kind, "q": name}).json()["data"]
            matches = [item for item in data if item["name"] == name]
            if matches:
                return matches
        time.sleep(2)
    pytest.fail(f"{kind} {name!r} never appeared in the catalog")


def _uuid(client, kind, name):
    matches = _wait_for(client, name, kind)
    assert len(matches) == 1, (name, matches)
    return matches[0]["uuid"]


def test_custom_named_user_machine_slices_with_parent_listed_presets(live_api):  # noqa: F811
    profile = {"type": "machine", "name": CUSTOM, "inherits": PARENT, "from": "user", "instantiation": "true"}
    upload = live_api.post(f"{PREFIX}/profiles/upload", data={"type": "machine"},
                           files={"file": (f"{CUSTOM}.json", json.dumps(profile), "application/json")})
    assert upload.status_code == 200, upload.text
    machine_uuid = _uuid(live_api, "machine", CUSTOM)
    process_uuid = _uuid(live_api, "process", PRESETS["process"])
    filament_uuid = _uuid(live_api, "filament", PRESETS["filament"])

    # The presets list only the parent, never the custom name: the parent rule is what admits them.
    for uuid in (process_uuid, filament_uuid):
        compat = live_api.get(f"{PREFIX}/profiles/{uuid}").json().get("compatible_printers") or []
        assert PARENT in compat and CUSTOM not in compat, compat

    ref = f"machine:{CUSTOM.lower().replace(' ', '-')}"
    listed = live_api.get(f"{PREFIX}/profiles/machines/{ref}/presets")
    assert listed.status_code == 200, listed.text
    names = {p["name"] for p in listed.json()["presets"]}
    assert {PRESETS["process"], PRESETS["filament"]} <= names, sorted(names)[:20]

    cube = ("cube.stl", cube_stl(20), "application/octet-stream")
    job = live_api.post(f"{PREFIX}/jobs", files={"file": cube}, data={
        "machine_uuid": machine_uuid, "process_uuid": process_uuid,
        "filament_uuids": json.dumps([filament_uuid]), "plate": 1,
    })
    assert job.status_code == 202, job.text
    location = job.headers["Location"]
    deadline = time.monotonic() + 120
    while time.monotonic() < deadline:
        status = live_api.get(location).json()
        if status["status"] in {"completed", "failed"}:
            break
        time.sleep(1)
    assert status["status"] == "completed", status
    artifact = live_api.get(status["links"]["artifact"])
    assert artifact.status_code == 200, artifact.text
    assert b"G1 " in artifact.content
