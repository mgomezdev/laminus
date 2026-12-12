"""Orca Cloud preset sync routes: pairing / sign-in, manual sync, status, disconnect.

Purely internal to laminus: synced presets land in USER_CONFIG_DIR/orca-cloud/<account>/ and
reach clients only as ordinary user profiles in the catalog. See docs/orca-cloud-sync.md.
"""
import asyncio
import os

from fastapi import HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse

import app.main as main
from app.orca_cloud import OrcaCloudSync
from app.orca_cloud_api import CloudError, OrcaCloudPairing


def _make_orca_cloud():
    synced = os.path.join(main.USER_CONFIG_DIR, "orca-cloud")
    if main.ORCA_CLOUD_MODE == "gui":
        return OrcaCloudSync(
            datadir=main.ORCA_CLOUD_DATADIR,
            synced_user_dir=synced,
            on_changed=lambda: main._trigger_catalog_rebuild(),
            url_overrides={
                "orca_api_url": os.environ.get("ORCA_CLOUD_API_URL", ""),
                "orca_auth_url": os.environ.get("ORCA_CLOUD_AUTH_URL", ""),
                "orca_cloud_url": os.environ.get("ORCA_CLOUD_WEB_URL", ""),
            },
        )
    return OrcaCloudPairing(
        datadir=main.ORCA_CLOUD_DATADIR,
        synced_user_dir=synced,
        on_changed=lambda: main._trigger_catalog_rebuild(),
        api_base=os.environ.get("ORCA_CLOUD_API_URL", ""),
        client_id=os.environ.get("ORCA_CLOUD_CLIENT_ID", ""),
    )


orca_cloud = _make_orca_cloud()


def _require_cloud():
    if not main.ORCA_CLOUD_ENABLED:
        raise HTTPException(status_code=404, detail="Orca Cloud sync is disabled (ORCA_CLOUD_ENABLED=0).")


@main.app.get(
    "/api/v1/orca-cloud/status",
    tags=["orca-cloud"],
    summary="Orca Cloud preset sync status",
    description=(
        "Whether laminus holds an Orca Cloud session, which account folders it has synced, "
        "how many presets of each kind, the last sync result, and any open sign-in session.\n\n"
        "Synced presets appear in `GET /api/v1/profiles` like any other user profile "
        "(`source: user`, `rel_path` under `orca-cloud/<account>/`)."
    ),
)
async def orca_cloud_status():
    _require_cloud()
    st = main.orca_cloud.status()
    st["sync_interval_minutes"] = main.ORCA_CLOUD_SYNC_INTERVAL // 60
    st["novnc_available"] = os.path.isfile(os.path.join(main.NOVNC_DIR, "vnc.html"))
    return st


@main.app.post(
    "/api/v1/orca-cloud/sync",
    tags=["orca-cloud"],
    summary="Pull Orca Cloud presets now",
    description=(
        "`api` mode (default): one full pull through Orca Cloud's external-app API, about 1 s. "
        "`gui` mode: runs OrcaSlicer headlessly until its startup preset pull finishes "
        "(about 5-60 s), then stops it. Blocks until done. A catalog rebuild starts "
        "automatically when any preset changed. 409 while a sign-in/pairing session or "
        "another sync is running; 400 when not signed in."
    ),
)
async def orca_cloud_sync():
    _require_cloud()
    if main.orca_cloud.status()["state"] != "idle":
        raise HTTPException(status_code=409, detail=f"Orca Cloud is busy ({main.orca_cloud.status()['state']}).")
    if not main.orca_cloud.has_session():
        raise HTTPException(status_code=400, detail="Not signed in to Orca Cloud. Start a sign-in session first.")
    result = await main.orca_cloud.sync()
    return {**result.as_dict(), "status": main.orca_cloud.status()}


@main.app.post(
    "/api/v1/orca-cloud/login/start",
    tags=["orca-cloud"],
    summary="Start pairing / open an Orca sign-in session",
    description=(
        "`api` mode (default): asks Orca Cloud for a pairing code and returns `pairing` "
        "(`user_code`, `verification_uri_complete`, `expires_at`). Approve that code in your "
        "Orca Cloud account; laminus polls, stores the read-only token pair and runs the first "
        "sync. `GET /api/v1/orca-cloud/status` shows progress and `pairing_error`.\n\n"
        "`gui` mode: starts OrcaSlicer's own window on a private display and shares it through the "
        "browser at `/orca-cloud/login`. Click **Login / Register** in that window and sign "
        "in as on the desktop. The session closes on its own once Orca has stored the "
        "sign-in and finished its first pull (or after 15 minutes)."
    ),
)
async def orca_cloud_login_start(request: Request):
    _require_cloud()
    if main.ORCA_CLOUD_MODE == "api":
        if main.orca_cloud.status()["state"] == "syncing":
            raise HTTPException(status_code=409, detail="Orca Cloud is busy (syncing).")
        try:
            return await main.orca_cloud.start_pairing(instance_url=str(request.base_url).rstrip("/"))
        except CloudError as e:
            raise HTTPException(status_code=502, detail=str(e))
    if not os.path.isfile(os.path.join(main.NOVNC_DIR, "vnc.html")):
        raise HTTPException(status_code=501, detail=f"noVNC is not installed ({main.NOVNC_DIR}).")
    try:
        st = await main.orca_cloud.start_login()
    except RuntimeError as e:
        raise HTTPException(status_code=409, detail=str(e))
    except FileNotFoundError as e:
        raise HTTPException(status_code=501, detail=f"Missing program for sign-in session: {e.filename}")
    return {**st, "viewer_url": f"/orca-cloud/login?t={main.orca_cloud.login_token()}"}


@main.app.post("/api/v1/orca-cloud/login/stop", tags=["orca-cloud"], summary="Close the sign-in session")
async def orca_cloud_login_stop():
    _require_cloud()
    return await main.orca_cloud.stop_login()


@main.app.post(
    "/api/v1/orca-cloud/signout",
    tags=["orca-cloud"],
    summary="Forget the Orca Cloud session and its synced presets",
    description=(
        "Deletes the stored session and the `orca-cloud/<account>/` preset folders. "
        "Nothing outside those is touched; the cloud account itself is not changed."
    ),
)
async def orca_cloud_signout():
    _require_cloud()
    return await main.orca_cloud.sign_out()


@main.app.get("/orca-cloud/login", response_class=HTMLResponse, include_in_schema=False)
async def orca_cloud_login_page(t: str = ""):
    _require_cloud()
    if main.ORCA_CLOUD_MODE != "gui":
        return RedirectResponse("/#orca-cloud")
    from urllib.parse import quote as _quote
    return HTMLResponse(_ORCA_LOGIN_PAGE.replace("__VNC_TOKEN__", _quote(t, safe="")))


@main.app.get("/orca-cloud/novnc/{path:path}", include_in_schema=False)
async def orca_cloud_novnc_static(path: str):
    _require_cloud()
    root = os.path.realpath(main.NOVNC_DIR)
    target = os.path.realpath(os.path.join(root, path or "vnc.html"))
    if not target.startswith(root + os.sep) or not os.path.isfile(target):
        raise HTTPException(status_code=404, detail="Not found")
    return FileResponse(target)


@main.app.websocket("/orca-cloud/vnc-ws")
async def orca_cloud_vnc_ws(ws: WebSocket):
    """Bridge noVNC's websocket to the sign-in session's VNC server (localhost only).

    The viewer shows Orca's whole window (file dialogs included) and carries what the owner
    types to sign in, so it needs more than "can reach laminus": the one-time token handed
    out by login/start, and a same-origin browser (CORS is open on the HTTP API, and
    browsers send Origin on cross-site websocket upgrades)."""
    import secrets as _secrets
    from urllib.parse import urlparse as _urlparse
    token = main.orca_cloud.login_token()
    given = ws.query_params.get("t", "")
    origin = ws.headers.get("origin")
    same_origin = origin is None or _urlparse(origin).netloc == ws.headers.get("host", "")
    if (not main.ORCA_CLOUD_ENABLED or token is None or not same_origin
            or not _secrets.compare_digest(given, token)):
        await ws.close(code=1008)
        return
    proto = ws.headers.get("sec-websocket-protocol", "")
    await ws.accept(subprotocol="binary" if "binary" in proto else None)
    try:
        reader, writer = await asyncio.open_connection("127.0.0.1", main.orca_cloud.vnc_port)
    except OSError:
        await ws.close(code=1011)
        return

    async def ws_to_tcp():
        try:
            while True:
                data = await ws.receive_bytes()
                writer.write(data)
                await writer.drain()
        except (WebSocketDisconnect, RuntimeError, ConnectionError):
            pass

    async def tcp_to_ws():
        try:
            while True:
                data = await reader.read(65536)
                if not data:
                    break
                await ws.send_bytes(data)
        except (WebSocketDisconnect, RuntimeError, ConnectionError):
            pass

    tasks = [asyncio.create_task(ws_to_tcp()), asyncio.create_task(tcp_to_ws())]
    await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    for t in tasks:
        t.cancel()
    writer.close()
    try:
        await ws.close()
    except RuntimeError:
        pass


_ORCA_LOGIN_PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8"><title>Sign in to Orca Cloud - Laminus</title>
<style>
 body{margin:0;font-family:system-ui,sans-serif;background:#0f1416;color:#e6eef0;display:flex;flex-direction:column;height:100vh}
 header{display:flex;align-items:center;gap:16px;padding:10px 16px;background:#172024;border-bottom:1px solid #26343a}
 header b{font-weight:600} header span{color:#9fb3b9;font-size:14px;flex:1}
 #state{font-size:13px;padding:4px 10px;border-radius:999px;background:#26343a}
 #state.ok{background:#0b6b5e} button{background:#26343a;color:#e6eef0;border:0;border-radius:6px;padding:6px 12px;cursor:pointer}
 iframe{flex:1;border:0;background:#000}
</style></head><body>
<header><b>Sign in to Orca Cloud</b>
<span>This is OrcaSlicer running inside Laminus. Click <b>Login / Register</b> in the left panel and sign in (if Orca says your login expired, click <b>OK</b> first). This window closes itself once your presets have synced.</span>
<span id="state">waiting for sign-in</span><button onclick="stopIt()">Cancel</button></header>
<iframe id="vnc" src="/orca-cloud/novnc/vnc.html?autoconnect=1&resize=scale&reconnect=1&path=orca-cloud/vnc-ws%3Ft%3D__VNC_TOKEN__"></iframe>
<script>
async function poll(){
  try{const r=await fetch('/api/v1/orca-cloud/status');const s=await r.json();const el=document.getElementById('state');
    if(!s.login){ if(s.connected){el.textContent='signed in - '+Object.values(s.profile_counts).reduce((a,b)=>a+b,0)+' presets synced';el.className='ok';
        document.getElementById('vnc').remove(); setTimeout(()=>{location.href='/#orca-cloud'},2500); return;}
      el.textContent='session closed'; return;}
  }catch(e){}
  setTimeout(poll,2000);
}
async function stopIt(){await fetch('/api/v1/orca-cloud/login/stop',{method:'POST'});location.href='/#orca-cloud';}
poll();
</script></body></html>
"""
