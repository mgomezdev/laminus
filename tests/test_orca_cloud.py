"""Orca Cloud sync (app/orca_cloud.py), driven with a fake `orcaslicer` that behaves like
OrcaSlicer 2.4.2 does during a headless startup pull: it logs `get_setting_list2 ret = N`,
writes the pulled presets a moment later on its "main thread", then logs
`reload_settings restore printer` and keeps running until stopped.

The real binary was exercised end to end against a fake Orca Cloud with
scripts/orca_cloud_fake_server.py (see docs/orca-cloud-sync.md); these tests pin the
laminus side so it cannot regress without Orca present."""
import asyncio
import json
import os
import stat
import sys
import textwrap

import pytest

from app.orca_cloud import OrcaCloudSync
from app.profile_catalog import ProfileCatalog

ACCT = "11111111-2222-3333-4444-555555555555"

FAKE_ORCA = textwrap.dedent('''\
    #!{python}
    import json, os, sys, time
    datadir = sys.argv[sys.argv.index("--datadir") + 1]
    mode = os.environ.get("FAKE_ORCA_MODE", "ok")
    os.makedirs(os.path.join(datadir, "log"), exist_ok=True)
    log = open(os.path.join(datadir, "log", "debug_%d.log.0" % os.getpid()), "a", buffering=1)
    log.write("[info] startup\\n")
    if mode == "hang":
        time.sleep(600)
    acct = os.path.join(datadir, "user", "{acct}")
    log.write("[info] operator()6977 get_setting_list2 ret = %s m_is_closing = false\\n"
              % ("-3" if mode == "error" else "0"))
    log.write("[info] reload_settings6095 cloud user preset number is: 1\\n")
    time.sleep(1.5)  # Orca saves on its main thread, after the lines above
    os.makedirs(os.path.join(acct, "filament"), exist_ok=True)
    with open(os.path.join(acct, "filament", "My PLA (cloud).json"), "w") as f:
        json.dump({{"name": "My PLA (cloud)", "from": "User", "inherits": "Base PLA",
                   "nozzle_temperature": [os.environ.get("FAKE_ORCA_TEMP", "215")]}}, f)
    open(os.path.join(acct, "sync_state"), "w").write("1")
    log.write("[info] reload_settings restore printer: snap_name=x\\n")
    time.sleep(600)
''')


@pytest.fixture
def env(tmp_path, monkeypatch):
    bindir = tmp_path / "bin"
    bindir.mkdir()
    orca = bindir / "orcaslicer"
    orca.write_text(FAKE_ORCA.format(python=sys.executable, acct=ACCT))
    orca.chmod(orca.stat().st_mode | stat.S_IEXEC)
    user_dir = tmp_path / "config" / "user"
    hand = user_dir / "default" / "filament" / "Hand PLA.json"
    hand.parent.mkdir(parents=True)
    hand.write_text(json.dumps({"name": "Hand PLA", "inherits": "Base PLA"}))
    datadir = tmp_path / "config" / "orca-cloud"
    changed = []
    sync = OrcaCloudSync(
        datadir=str(datadir), synced_user_dir=str(user_dir / "orca-cloud"),
        orca_bin=str(orca), on_changed=lambda: changed.append(1),
        sync_timeout=15, display_wrapper=[],
    )
    return {"sync": sync, "datadir": datadir, "user_dir": user_dir, "hand": hand,
            "changed": changed, "tmp": tmp_path}


def _sign_in(datadir):
    datadir.mkdir(parents=True, exist_ok=True)
    (datadir / "orca_refresh_token.sec").write_text("v2:opaque")


def _tree(root):
    out = {}
    for dp, _d, files in os.walk(root):
        for f in files:
            p = os.path.join(dp, f)
            out[os.path.relpath(p, root)] = open(p, "rb").read()
    return out


# ------------------------------------------------------------------ layout / config

def test_layout_links_user_into_catalog_root_and_seeds_config(env):
    s = env["sync"]
    s.ensure_layout()
    link = env["datadir"] / "user"
    assert link.is_symlink()
    assert os.path.realpath(link) == os.path.realpath(env["user_dir"] / "orca-cloud")
    conf = json.loads((env["datadir"] / "OrcaSlicer.conf").read_text())
    assert conf["app"]["sync_user_preset"] is True
    assert conf["app"]["stealth_mode"] is False
    assert conf["app"]["use_encrypted_token_file"] is True
    assert conf["firstguide"]["finish"] is True
    assert conf["models"], "a real printer must be installed or Orca blocks on its setup wizard"


def test_seed_keeps_orca_keys_and_drops_stale_url_overrides(env):
    s = env["sync"]
    env["datadir"].mkdir(parents=True)
    (env["datadir"] / "OrcaSlicer.conf").write_text(json.dumps({
        "app": {"orca_api_url": "http://stale", "dark_color_mode": "1", "sync_user_preset": False},
        "models": [{"vendor": "Creality", "model": "Ender-3", "nozzle_diameter": "0.4"}],
    }))
    s.ensure_layout()
    conf = json.loads((env["datadir"] / "OrcaSlicer.conf").read_text())
    assert "orca_api_url" not in conf["app"]
    assert conf["app"]["dark_color_mode"] == "1"
    assert conf["app"]["sync_user_preset"] is True
    assert conf["models"][0]["vendor"] == "Creality"  # the owner's installed printers are kept


def test_url_overrides_are_written_for_test_servers(env):
    s = OrcaCloudSync(str(env["datadir"]), str(env["user_dir"] / "orca-cloud"),
                      url_overrides={"orca_api_url": "http://127.0.0.1:1", "orca_auth_url": ""})
    s.ensure_layout()
    app = json.loads((env["datadir"] / "OrcaSlicer.conf").read_text())["app"]
    assert app["orca_api_url"] == "http://127.0.0.1:1"
    assert "orca_auth_url" not in app


def test_layout_never_replaces_a_real_user_directory(env):
    real = env["datadir"] / "user" / "default"
    real.mkdir(parents=True)
    (real / "keep.json").write_text("{}")
    env["sync"].ensure_layout()
    assert not (env["datadir"] / "user").is_symlink()
    assert (real / "keep.json").exists()


# ------------------------------------------------------------------ sync runs

@pytest.mark.asyncio
async def test_sync_without_session_does_not_start_orca(env):
    r = await env["sync"].sync()
    assert not r.ok and "not signed in" in r.message
    assert not (env["datadir"] / "log").exists()


@pytest.mark.asyncio
async def test_sync_waits_for_orca_to_save_and_reports_change(env):
    _sign_in(env["datadir"])
    hand_before = env["hand"].read_bytes()
    r = await env["sync"].sync()
    assert r.ok, r.message
    assert r.changed
    pla = env["user_dir"] / "orca-cloud" / ACCT / "filament" / "My PLA (cloud).json"
    # Regression: stopping Orca at "cloud user preset number is" (before its main-thread
    # save) left this file unwritten.
    assert json.loads(pla.read_text())["nozzle_temperature"] == ["215"]
    assert env["changed"] == [1]
    assert env["hand"].read_bytes() == hand_before
    st = env["sync"].status()
    assert st["connected"] and st["accounts"] == [ACCT]
    assert st["profile_counts"] == {"machine": 0, "process": 0, "filament": 1}
    assert st["state"] == "idle"


@pytest.mark.asyncio
async def test_sync_reports_orca_pull_error(env, monkeypatch):
    _sign_in(env["datadir"])
    monkeypatch.setenv("FAKE_ORCA_MODE", "error")
    r = await env["sync"].sync()
    assert not r.ok and "-3" in r.message


@pytest.mark.asyncio
async def test_sync_times_out_and_stops_orca(env, monkeypatch):
    _sign_in(env["datadir"])
    monkeypatch.setenv("FAKE_ORCA_MODE", "hang")
    env["sync"].sync_timeout = 2
    r = await env["sync"].sync()
    assert not r.ok and "did not finish" in r.message
    assert env["sync"]._proc is None


@pytest.mark.asyncio
async def test_concurrent_sync_is_refused_not_queued(env):
    _sign_in(env["datadir"])
    first = asyncio.create_task(env["sync"].sync())
    await asyncio.sleep(0.3)
    second = await env["sync"].sync()
    assert not second.ok and "busy" in second.message
    assert (await first).ok


@pytest.mark.asyncio
async def test_old_logs_are_pruned(env):
    _sign_in(env["datadir"])
    logdir = env["datadir"] / "log"
    logdir.mkdir(parents=True)
    for i in range(6):
        p = logdir / f"debug_old{i}.log.0"
        p.write_text("x")
        os.utime(p, (1000 + i, 1000 + i))
    await env["sync"].sync()
    assert len(os.listdir(logdir)) <= 3


# ------------------------------------------------------------------ sign out (must not break)

@pytest.mark.asyncio
async def test_sign_out_removes_only_synced_accounts_and_token(env):
    _sign_in(env["datadir"])
    await env["sync"].sync()
    outside = env["tmp"] / "elsewhere"
    outside.mkdir()
    (outside / "precious.json").write_text("{}")
    # an account-looking symlink that points outside the synced dir must not be followed
    os.symlink(outside, env["user_dir"] / "orca-cloud" / "99999999-0000-0000-0000-000000000000")
    before_default = _tree(env["user_dir"] / "default")
    st = await env["sync"].sign_out()
    assert not st["has_session"]
    assert not (env["user_dir"] / "orca-cloud" / ACCT).exists()
    assert (outside / "precious.json").exists()
    assert _tree(env["user_dir"] / "default") == before_default
    assert (env["datadir"] / "OrcaSlicer.conf").exists()


@pytest.mark.asyncio
async def test_periodic_skips_when_signed_out_and_syncs_when_signed_in(env):
    calls = []

    async def fake_sleep(_s):
        calls.append(_s)
        if len(calls) == 2:
            _sign_in(env["datadir"])
        if len(calls) > 3:
            raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        await env["sync"].run_periodic(1800, initial_delay_s=60, sleep=fake_sleep)
    assert calls[0] == 60 and calls[1] == 1800
    assert env["sync"].status()["last_sync"]["ok"] is True


# ------------------------------------------------------------------ catalog

def test_synced_presets_reach_the_catalog_with_inheritance(tmp_path):
    sysdir = tmp_path / "system" / "V" / "filament"
    sysdir.mkdir(parents=True)
    (sysdir / "Base PLA.json").write_text(json.dumps(
        {"name": "Base PLA", "filament_type": ["PLA"], "nozzle_temperature": ["220"]}))
    acct = tmp_path / "user" / "orca-cloud" / ACCT / "filament"
    acct.mkdir(parents=True)
    (acct / "My PLA (cloud).json").write_text(json.dumps(
        {"name": "My PLA (cloud)", "from": "User", "inherits": "Base PLA",
         "nozzle_temperature": ["205"]}))
    (acct / "My PLA (cloud).info").write_text("setting_id = x\n")
    cat = ProfileCatalog(system_dir=str(tmp_path / "system"), user_dir=str(tmp_path / "user"))
    cat.build()
    entry = next(e for e in cat.as_dict()["filament"] if e["name"] == "My PLA (cloud)")
    assert entry["source"] == "user"
    resolved = cat.resolved(entry["uuid"])
    assert resolved["nozzle_temperature"] == ["205"]
    assert resolved["filament_type"] == ["PLA"]
    assert cat.broken == []


# ------------------------------------------------------------------ API

@pytest.fixture
def client(env, monkeypatch, tmp_path):
    from fastapi.testclient import TestClient
    import app.main as m
    monkeypatch.setattr(m, "orca_cloud", env["sync"])
    monkeypatch.setattr(m, "NOVNC_DIR", str(tmp_path / "no-novnc"))
    return TestClient(m.app)


def test_api_status_and_guards(client, env):
    st = client.get("/api/orca-cloud/status").json()
    assert st["connected"] is False and st["novnc_available"] is False
    r = client.post("/api/orca-cloud/sync")
    assert r.status_code == 400
    r = client.post("/api/orca-cloud/login/start")
    assert r.status_code == 501


def test_api_sync_runs_orca(client, env):
    _sign_in(env["datadir"])
    body = client.post("/api/orca-cloud/sync").json()
    assert body["ok"] and body["status"]["profile_counts"]["filament"] == 1


def test_novnc_static_rejects_traversal(client, monkeypatch, tmp_path):
    import app.main as m
    nov = tmp_path / "novnc"
    nov.mkdir()
    (nov / "vnc.html").write_text("<html>vnc</html>")
    (tmp_path / "secret.txt").write_text("no")
    monkeypatch.setattr(m, "NOVNC_DIR", str(nov))
    assert client.get("/orca-cloud/novnc/vnc.html").text == "<html>vnc</html>"
    assert client.get("/orca-cloud/novnc/..%2Fsecret.txt").status_code == 404
    assert client.get("/orca-cloud/novnc/%2E%2E/secret.txt").text != "no"
