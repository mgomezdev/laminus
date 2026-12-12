"""Orca Cloud sync through the external-app API (app/orca_cloud_api.py) and the preset
converter (app/orca_preset_convert.py), against an in-memory fake Orca Cloud."""
import asyncio
import json
import os
import stat
import time
from urllib.parse import parse_qsl, urlparse

import pytest

from app.orca_cloud_api import OrcaCloudPairing, safe_filename
from app.orca_preset_convert import cloud_to_native, convert_value, unescape_strings_cstyle

USER = "11111111-2222-3333-4444-555555555555"


def rec(i, name, typ="filament", **content):
    return {"id": f"id-{i}", "name": name, "updated_time": 1,
            "content": {"name": name, "type": typ, "inherits": "Base", **content}}


class FakeCloud:
    """Mimics the Orca Cloud external-app API: device codes, rotating refresh tokens
    (replay revokes), bearer-protected pull."""

    def __init__(self):
        self.profiles = [rec(1, "My PLA", nozzle_temperature="215,220"),
                         rec(2, "Fine", "print", layer_height="0.16"),
                         rec(3, "My Printer", "printer", printable_area="0x0,250x0,250x250,0x250")]
        self.pending = {}
        self.access = self.refresh = None
        self.revoked = False
        self.n = 0
        self.ttl = 86400
        self.calls = []
        self.fail_pull_once = None  # status code to answer the next pull with
        self.pull_body = None
        self.always_401 = False
        self.user = USER

    def _tokens(self):
        self.n += 1
        self.access, self.refresh = f"oc_ext_{self.n}", f"oc_ext_rt_{self.n}"
        return {"access_token": self.access, "refresh_token": self.refresh, "expires_in": self.ttl}

    def approve(self):
        for d in self.pending.values():
            d["ok"] = True

    def __call__(self, method, url, headers, body, timeout):
        path = urlparse(url).path
        form = dict(parse_qsl((body or b"").decode()))
        self.calls.append((method, path, form.get("grant_type")))
        assert headers["User-Agent"].startswith("Laminus/")
        out = lambda code, obj: (code, json.dumps(obj).encode())
        if path == "/oauth/device/code":
            assert form["client_id"].startswith("oc_app_") and form["scope"] == "sync:read"
            self.pending["dc"] = {"ok": False}
            return out(200, {"device_code": "dc", "user_code": "ABCD-1234", "verification_uri": "https://x/connect",
                             "verification_uri_complete": "https://x/connect?code=ABCD-1234",
                             "expires_in": 600, "interval": 1})
        if path == "/oauth/token":
            if form["grant_type"].endswith("device_code"):
                d = self.pending.get(form["device_code"])
                if d is None:
                    return out(400, {"error": "expired_token"})
                if d == "denied":
                    return out(400, {"error": "access_denied"})
                if not d["ok"]:
                    return out(400, {"error": "authorization_pending"})
                del self.pending[form["device_code"]]
                self.revoked = False
                return out(200, self._tokens())
            if self.revoked or form["refresh_token"] != self.refresh:
                self.revoked = True
                return out(400, {"error": "invalid_grant", "error_description": "revoked or already used"})
            return out(200, self._tokens())
        tok = headers.get("Authorization", "")[7:]
        if self.revoked or tok != self.access:
            return out(401, {"error": "invalid_token"})
        if path == "/api/v1/external-apps/me":
            return out(200, {"user_id": self.user, "email": "t@example.invalid"})
        if path == "/api/v1/external/sync/pull":
            assert "cursor" not in url
            if self.fail_pull_once:
                code, self.fail_pull_once = self.fail_pull_once, None
                return out(code, {"error": "x"})
            if self.always_401:
                return out(401, {"error": "invalid_token"})
            if self.pull_body is not None:
                return 200, self.pull_body
            return out(200, {"next_cursor": 5, "upserts": self.profiles, "deletes": []})
        return out(404, {})


async def _fast_sleep(_s):
    await asyncio.sleep(0)


@pytest.fixture
def cloud(tmp_path):
    fake = FakeCloud()
    changes = []
    p = OrcaCloudPairing(datadir=str(tmp_path / "oc"), synced_user_dir=str(tmp_path / "user" / "orca-cloud"),
                         on_changed=lambda: changes.append(1), transport=fake, sleep=_fast_sleep)
    return {"p": p, "fake": fake, "changes": changes, "tmp": tmp_path,
            "acct": tmp_path / "user" / "orca-cloud" / USER}


async def _pair(c):
    st = await c["p"].start_pairing("http://laminus.local")
    assert st["state"] == "pairing" and st["pairing"]["user_code"] == "ABCD-1234"
    c["fake"].approve()
    await asyncio.wait_for(c["p"]._pairing.task, 5)


# ------------------------------------------------------------------ converter

def test_unescape_strings_matches_orca():
    assert unescape_strings_cstyle('"My PLA (cloud)"') == ["My PLA (cloud)"]
    assert unescape_strings_cstyle('a;b') == ["a", "b"]
    assert unescape_strings_cstyle('"x;y";"q\\"z"') == ["x;y", 'q"z']
    assert unescape_strings_cstyle('"; start\\nM104"') == ["; start\nM104"]
    assert unescape_strings_cstyle('"a\\tb"') == ["atb"]  # Orca unescapes only \n and \r
    assert unescape_strings_cstyle("") == []
    assert unescape_strings_cstyle('""') == [""]
    assert unescape_strings_cstyle("a;") == ["a", ""]
    assert unescape_strings_cstyle('"open') is None
    assert unescape_strings_cstyle('"a" b') is None


def test_convert_value_by_option_type():
    assert convert_value("nozzle_temperature", "215,220") == ["215", "220"]
    assert convert_value("printable_area", "0x0,250x0") == ["0x0", "250x0"]
    assert convert_value("compatible_printers", "") == []
    assert convert_value("filament_settings_id", '"My PLA"') == ["My PLA"]
    assert convert_value("layer_height", "0.16") == "0.16"  # scalar
    assert convert_value("some_future_option", "1,2") == "1,2"  # unknown: Orca still parses it
    assert convert_value("filament_settings_id", '"broken') == ['"broken']  # malformed: kept whole
    assert convert_value("nozzle_temperature", [215, 220]) == ["215", "220"]  # already structured
    assert convert_value("enable_x", True) == "1"


def test_cloud_to_native_shape():
    kind, name, preset = cloud_to_native({"id": "i", "content": {
        "name": "P", "type": "print", "inherits": "0.20mm Standard @BBL X1C", "wall_loops": "3",
        "updated_time": "9", "setting_id": "i", "user_id": "u", "base_id": "GP004", "from": "cloud"}})
    assert kind == "process" and name == "P"
    assert preset == {"inherits": "0.20mm Standard @BBL X1C", "wall_loops": "3", "name": "P", "from": "User"}
    assert cloud_to_native(rec(1, "x", "printer"))[0] == "machine"
    assert cloud_to_native(rec(1, "x", "plate")) is None
    assert cloud_to_native({"id": "i", "content": "not json"}) is None
    assert cloud_to_native({"id": "i", "content": json.dumps({"name": "S", "type": "filament"})})[1] == "S"


def test_safe_filename():
    assert safe_filename("../../evil/PLA") == "PLA"
    assert safe_filename("..") == "preset"
    assert safe_filename('a:b*"c') == "abc"
    assert safe_filename("x\\y") == "y"


# ------------------------------------------------------------------ pairing + sync

@pytest.mark.asyncio
async def test_pair_then_presets_written(cloud):
    await _pair(cloud)
    p, acct = cloud["p"], cloud["acct"]
    st = p.status()
    assert st["connected"] and st["state"] == "idle" and st["pairing"] is None
    assert st["profile_counts"] == {"machine": 1, "process": 1, "filament": 1}
    pla = json.loads((acct / "filament" / "My PLA.json").read_text())
    assert pla["nozzle_temperature"] == ["215", "220"] and pla["from"] == "User" and "type" not in pla
    machine = json.loads((acct / "machine" / "My Printer.json").read_text())
    assert machine["printable_area"] == ["0x0", "250x0", "250x250", "0x250"]
    sess_path = cloud["tmp"] / "oc" / "api-session.json"
    assert stat.S_IMODE(os.stat(sess_path).st_mode) == 0o600
    assert json.loads(sess_path.read_text())["account"] == USER
    assert cloud["changes"] == [1]


@pytest.mark.asyncio
async def test_resync_reconciles_edits_deletes_renames(cloud):
    await _pair(cloud)
    p, fake, acct = cloud["p"], cloud["fake"], cloud["acct"]
    r = await p.sync()
    assert r.ok and not r.changed  # nothing new: no rewrite, no catalog rebuild
    fake.profiles[0]["content"]["nozzle_temperature"] = "205,205"
    fake.profiles[0]["content"]["name"] = "Renamed PLA"
    del fake.profiles[1]
    fake.profiles.append(rec(4, "../../evil/PLA"))
    fake.profiles.append({"id": "x", "content": {"type": "plate", "name": "nope"}})
    r = await p.sync()
    assert r.ok and r.changed and "skipped 1" in r.message
    files = sorted(str(f.relative_to(acct)) for f in acct.rglob("*") if f.is_file())
    assert files == ["filament/PLA.json", "filament/Renamed PLA.json", "machine/My Printer.json"]
    assert json.loads((acct / "filament" / "Renamed PLA.json").read_text())["nozzle_temperature"] == ["205", "205"]
    assert not (cloud["tmp"] / "user" / "evil").exists()


@pytest.mark.asyncio
async def test_name_clash_keeps_both(cloud):
    await _pair(cloud)
    cloud["fake"].profiles.append(rec("dup12345", "My PLA"))
    await cloud["p"].sync()
    names = sorted(f.name for f in (cloud["acct"] / "filament").iterdir())
    assert names == ["My PLA (id-dup12).json", "My PLA.json"]


@pytest.mark.asyncio
async def test_bad_pull_answer_changes_nothing(cloud):
    await _pair(cloud)
    before = sorted(cloud["acct"].rglob("*.json"))
    cloud["fake"].pull_body = b'{"oops": true}'
    r = await cloud["p"].sync()
    assert not r.ok and "unexpected shape" in r.message
    assert sorted(cloud["acct"].rglob("*.json")) == before
    cloud["fake"].pull_body = b"<html>cloudflare</html>"
    r = await cloud["p"].sync()
    assert not r.ok and sorted(cloud["acct"].rglob("*.json")) == before


@pytest.mark.asyncio
async def test_expiring_token_refreshed_and_saved_before_use(cloud):
    await _pair(cloud)
    p, fake = cloud["p"], cloud["fake"]
    sess = p._load()
    sess["expires_at"] = time.time() + 10  # inside the refresh leeway
    p._save(sess)
    old_rt = sess["refresh_token"]
    fake.fail_pull_once = 500  # the pull after the refresh fails...
    r = await p.sync()
    assert not r.ok
    # ...but the rotated pair is already on disk, so the spent token is never replayed
    saved = p._load()
    assert saved["refresh_token"] == fake.refresh != old_rt
    r = await p.sync()
    assert r.ok and not fake.revoked


@pytest.mark.asyncio
async def test_401_on_pull_refreshes_once_and_retries(cloud):
    await _pair(cloud)
    cloud["fake"].fail_pull_once = 401
    r = await cloud["p"].sync()
    assert r.ok
    grants = [g for (_m, path, g) in cloud["fake"].calls if path == "/oauth/token"]
    assert grants.count("refresh_token") == 1


@pytest.mark.asyncio
async def test_401_after_refresh_means_pair_again(cloud):
    await _pair(cloud)
    cloud["fake"].always_401 = True
    r = await cloud["p"].sync()
    assert not r.ok and r.auth_rejected and cloud["p"].needs_signin


@pytest.mark.asyncio
async def test_revoked_pairing_needs_pair_again_and_keeps_presets(cloud):
    await _pair(cloud)
    p, fake = cloud["p"], cloud["fake"]
    fake.revoked = True
    r = await p.sync()
    assert not r.ok and r.auth_rejected and "pair again" in r.message
    st = p.status()
    assert st["needs_signin"] and not st["connected"]
    assert st["profile_counts"]["filament"] == 1
    # background sync stays quiet while the pairing is dead
    calls = len(fake.calls)
    task = asyncio.create_task(p.run_periodic(0, initial_delay_s=0, sleep=_fast_sleep))
    await asyncio.sleep(0.3)  # long enough for a sync through the worker thread
    task.cancel()
    assert len(fake.calls) == calls
    # pairing again clears it
    await _pair(cloud)
    assert p.status()["connected"] and not p.needs_signin


@pytest.mark.asyncio
async def test_pairing_denied_or_expired_reports_error(cloud):
    p, fake = cloud["p"], cloud["fake"]
    await p.start_pairing()
    fake.pending["dc"] = "denied"
    await asyncio.wait_for(p._pairing.task, 5)
    st = p.status()
    assert st["state"] == "idle" and st["pairing"] is None and "declined" in st["pairing_error"]
    await p.start_pairing()
    fake.pending.clear()
    await asyncio.wait_for(p._pairing.task, 5)
    assert "expired" in p.status()["pairing_error"] and not p.has_session()


@pytest.mark.asyncio
async def test_cancel_pairing(cloud):
    p = cloud["p"]
    await p.start_pairing()
    task = p._pairing.task
    st = await p.stop_login()
    assert st["state"] == "idle" and st["pairing"] is None
    with pytest.raises(asyncio.CancelledError):
        await task


@pytest.mark.asyncio
async def test_other_account_replaces_old_folder(cloud):
    await _pair(cloud)
    assert cloud["acct"].is_dir()
    cloud["fake"].user = "99999999-0000-0000-0000-000000000000"
    await _pair(cloud)
    assert not cloud["acct"].exists()
    assert cloud["p"].status()["accounts"] == ["99999999-0000-0000-0000-000000000000"]


@pytest.mark.asyncio
async def test_sign_out_removes_only_its_files(cloud):
    await _pair(cloud)
    other = cloud["tmp"] / "user" / "orca-cloud" / "keep-me.json"
    other.write_text("{}")
    st = await cloud["p"].sign_out()
    assert not st["has_session"] and not cloud["acct"].exists() and other.exists()
    assert not (cloud["tmp"] / "oc" / "api-session.json").exists()


@pytest.mark.asyncio
async def test_sign_out_does_not_follow_symlinked_account(cloud, tmp_path):
    await _pair(cloud)
    import shutil
    shutil.rmtree(cloud["acct"])
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "precious.json").write_text("{}")
    os.symlink(outside, cloud["acct"])
    await cloud["p"].sign_out()
    assert (outside / "precious.json").exists()


@pytest.mark.asyncio
async def test_network_error_is_reported_not_raised(cloud):
    await _pair(cloud)

    def down(*_a):
        raise OSError("connection refused")
    cloud["p"].transport = down
    r = await cloud["p"].sync()
    assert not r.ok and "cannot reach Orca Cloud" in r.message and not cloud["p"].needs_signin


# ------------------------------------------------------------------ HTTP API (api mode)

@pytest.fixture
def client(cloud, monkeypatch):
    from fastapi.testclient import TestClient
    import app.main as m
    monkeypatch.setattr(m, "orca_cloud", cloud["p"])
    monkeypatch.setattr(m, "ORCA_CLOUD_MODE", "api")
    return TestClient(m.app)


def test_api_pairing_flow(client, cloud):
    st = client.get("/api/v1/orca-cloud/status").json()
    assert st["mode"] == "api" and not st["connected"]
    assert client.post("/api/v1/orca-cloud/sync").status_code == 400
    body = client.post("/api/v1/orca-cloud/login/start").json()
    assert body["pairing"]["user_code"] == "ABCD-1234" and "viewer_url" not in body
    # the device code is a secret: never sent to the browser
    assert "dc" not in json.dumps(body["pairing"]).replace("ABCD", "")
    assert client.post("/api/v1/orca-cloud/login/stop").json()["pairing"] is None
    r = client.get("/orca-cloud/login", follow_redirects=False)
    assert r.status_code in (302, 307) and r.headers["location"] == "/#orca-cloud"


def test_api_pairing_start_error_is_502(client, cloud):
    def down(*_a):
        raise OSError("no route")
    cloud["p"].transport = down
    r = client.post("/api/v1/orca-cloud/login/start")
    assert r.status_code == 502 and "cannot reach" in r.json()["error"]["message"]
