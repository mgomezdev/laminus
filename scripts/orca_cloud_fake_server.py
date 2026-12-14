"""Fake Orca Cloud for checking laminus's Orca Cloud sync against a real OrcaSlicer build.

Serves just enough of Orca Cloud for two clients:

* OrcaSlicer's own client (laminus ORCA_CLOUD_MODE=gui): the sign-in page (it signs in by
  itself, no clicks inside the page), the Supabase-style token endpoint, /api/v1/sync/pull.
* The external-app API (laminus ORCA_CLOUD_MODE=api, the default): device-code pairing
  (/oauth/device/code, /oauth/token), /api/v1/external-apps/me and
  /api/v1/external/sync/pull. Approve a pairing code by opening the verification link
  (http://127.0.0.1:8765/connect?code=...) and pressing Approve. Test-only helpers:
  GET /fake/mode?v=v2|v3|v1 switches the preset set live, GET /fake/revoke disconnects the
  paired app, as a user would in Orca Cloud's connected-apps list.

Every request is printed as one JSON line, so a run shows exactly what a client asked for.

    python3 scripts/orca_cloud_fake_server.py 8765        # 3 presets
    python3 scripts/orca_cloud_fake_server.py 8765 v2 --adopt   # one edited, one deleted
    python3 scripts/orca_cloud_fake_server.py 8765 v3 --adopt   # one renamed, one odd name
    (without --adopt a restarted server treats the stored session as revoked)

Point laminus at it with ORCA_CLOUD_API_URL=http://127.0.0.1:8765 (gui mode also needs
ORCA_CLOUD_AUTH_URL and ORCA_CLOUD_WEB_URL set to the same).
Options: --ext-ttl N gives external access tokens an N-second life (default 86400). Recipe: docs/orca-cloud-sync.md.
Never point a real account's OrcaSlicer at it.
"""
import json, secrets, sys, time
from urllib.parse import parse_qsl
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

PORT = int(sys.argv[1]) if len(sys.argv) > 1 else 8765
USER_ID = "11111111-2222-3333-4444-555555555555"
NOW = int(time.time())

def build_profiles(mode):
    PROFILES = [
        {"id": "aaaaaaaa-0000-0000-0000-000000000001", "name": "My PLA (cloud)", "updated_time": NOW, "created_time": NOW,
         "content": {"name": "My PLA (cloud)", "type": "filament", "inherits": "Bambu PLA Basic @BBL X1C",
                     "nozzle_temperature": "215,215", "filament_settings_id": "\"My PLA (cloud)\"",
                     "compatible_printers": "", "version": "2.4.0.0", "updated_time": str(NOW),
                     "filament_start_gcode": "\"; my start\\nM104 S{nozzle_temperature[0]}\""}},
        {"id": "aaaaaaaa-0000-0000-0000-000000000002", "name": "0.16mm Fine (cloud)", "updated_time": NOW, "created_time": NOW,
         "content": {"name": "0.16mm Fine (cloud)", "type": "print", "inherits": "0.20mm Standard @BBL X1C",
                     "layer_height": "0.16", "wall_loops": "3", "print_settings_id": "0.16mm Fine (cloud)",
                     "version": "2.4.0.0", "updated_time": str(NOW)}},
        {"id": "aaaaaaaa-0000-0000-0000-000000000003", "name": "My Ender (cloud)", "updated_time": NOW, "created_time": NOW,
         "content": {"name": "My Ender (cloud)", "type": "printer", "inherits": "Creality Ender-3 V3 SE 0.4 nozzle",
                     "printable_height": "260", "printer_settings_id": "My Ender (cloud)",
                     "version": "2.4.0.0", "updated_time": str(NOW)}},
    ]
    DELETES = []
    if mode == "v3":
        # rename "My PLA (cloud)" (same cloud id) and add a preset with an awkward name
        NOW3 = NOW + 2000
        PROFILES[0]["updated_time"] = NOW3
        PROFILES[0]["name"] = PROFILES[0]["content"]["name"] = "My PLA renamed"
        PROFILES.append({"id": "aaaaaaaa-0000-0000-0000-000000000004", "name": "../../evil/PLA",
                         "updated_time": NOW3, "created_time": NOW3,
                         "content": {"name": "../../evil/PLA", "type": "filament",
                                     "inherits": "Bambu PLA Basic @BBL X1C", "version": "2.4.0.0"}})
    if mode == "v2":
        NOW2 = NOW + 1000
        PROFILES[0]["updated_time"] = NOW2
        PROFILES[0]["content"]["nozzle_temperature"] = "205,205"
        PROFILES[0]["content"]["updated_time"] = str(NOW2)
        DELETES = [PROFILES[1]["id"]]
        PROFILES.pop(1)
    return PROFILES, DELETES


PROFILES, DELETES = build_profiles(sys.argv[2] if len(sys.argv) > 2 else "v1")

LOGIN_PAGE = """<!doctype html><html><body><h1>fake orca login</h1><pre id=o></pre><script>
function log(s){document.getElementById('o').textContent+=s+'\\n';}
window.addEventListener('message', function(e){
  var d = e.data; if (typeof d === 'string') { try { d = JSON.parse(d); } catch(x){} }
  log('got '+JSON.stringify(d).slice(0,200));
  if (d && d.action === 'login_config') {
    window.wx.postMessage(JSON.stringify({command:'user_login', data:{code:'fakecode', state:d.pkce.state}}));
  }
});
setTimeout(function(){ log('asking'); window.wx.postMessage(JSON.stringify({command:'get_login_cmd'})); }, 500);
</script></body></html>"""


# Refresh tokens rotate like Supabase's: each use returns a new one, and replaying a spent
# one revokes the whole session (every later refresh fails too).
# --adopt: after a restart, accept the first refresh token presented (keeps an existing
# signed-in datadir working). Without it, any stored session is treated as revoked.
TOKENS = {"current": None, "revoked": False, "n": 0, "adopt": "--adopt" in sys.argv}


def session():
    TOKENS["n"] += 1
    TOKENS["current"] = "fake-refresh-%d-%d" % (int(time.time()), TOKENS["n"])
    return {"access_token": "fake-access-" + str(int(time.time())), "token_type": "bearer", "expires_in": 3600,
            "expires_at": int(time.time()) + 3600, "refresh_token": TOKENS["current"],
            "user": {"id": USER_ID, "email": "tester@example.invalid",
                     "user_metadata": {"username": "tester", "display_name": "Fake Tester"}}}


# External-app pairing state. Refresh tokens rotate; replaying a spent one revokes the pairing.
EXT = {"pending": {}, "access": None, "refresh": None, "revoked": False, "n": 0,
       "ttl": int(sys.argv[sys.argv.index("--ext-ttl") + 1]) if "--ext-ttl" in sys.argv else 86400}
CONNECT_PAGE = """<!doctype html><html><body style="font-family:sans-serif"><h1>Fake Orca Cloud</h1>
<p>An app wants read access to your presets. Code: <b>%s</b></p>
<form method=post action="/connect/approve"><input type=hidden name=code value="%s">
<button>Approve</button></form></body></html>"""


def ext_tokens():
    EXT["n"] += 1
    EXT["access"] = "oc_ext_fake_%d_%s" % (EXT["n"], secrets.token_hex(4))
    EXT["refresh"] = "oc_ext_rt_fake_%d_%s" % (EXT["n"], secrets.token_hex(4))
    EXT["revoked"] = False
    return {"access_token": EXT["access"], "token_type": "Bearer", "expires_in": EXT["ttl"],
            "refresh_token": EXT["refresh"], "scope": "sync:read"}


def set_mode(v):
    global PROFILES, DELETES
    PROFILES, DELETES = build_profiles(v)


class H(BaseHTTPRequestHandler):
    def _send(self, code, body, ctype="application/json"):
        data = body.encode() if isinstance(body, str) else json.dumps(body).encode()
        self.send_response(code); self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data))); self.end_headers(); self.wfile.write(data)

    def _log(self, body=b""):
        print(json.dumps({"m": self.command, "p": self.path, "auth": bool(self.headers.get("Authorization")),
                          "body": body[:300].decode(errors="replace")}), flush=True)

    def do_GET(self):
        self._log(); u = urlparse(self.path)
        if u.path.startswith("/orcaslicer-login"): return self._send(200, LOGIN_PAGE, "text/html")
        if u.path == "/api/v1/health": return self._send(200, {"status": "ok"})
        if u.path == "/connect":
            code = parse_qs(u.query).get("code", [""])[0].replace("<", "")
            return self._send(200, CONNECT_PAGE % (code, code), "text/html")
        if u.path == "/fake/mode":
            set_mode(parse_qs(u.query).get("v", ["v1"])[0]); return self._send(200, {"profiles": len(PROFILES)})
        if u.path == "/fake/revoke":
            EXT["revoked"] = True; return self._send(200, {"revoked": True})
        if u.path.startswith("/api/v1/external"):
            tok = (self.headers.get("Authorization") or "")[7:]
            if EXT["revoked"] or not tok or tok != EXT["access"]:
                return self._send(401, {"error": "invalid_token"})
            if u.path == "/api/v1/external-apps/me":
                return self._send(200, {"user_id": USER_ID, "client_id": "fake", "scope": "sync:read",
                                        "email": "tester@example.invalid"})
            if u.path == "/api/v1/external/sync/pull":
                if "cursor" in parse_qs(u.query) and parse_qs(u.query)["cursor"][0] == "0":
                    return self._send(410, {"error": "cursor_too_old"})
                return self._send(200, {"next_cursor": max([p["updated_time"] for p in PROFILES] + [0]),
                                        "upserts": PROFILES, "deletes": []})
            return self._send(404, {"error": "not_found"})
        if u.path.startswith("/api/") and u.path != "/api/v1/health" and not self.headers.get("Authorization"):
            return self._send(401, {"error": "unauthorized"})
        if u.path == "/api/v1/sync/pull":
            cursor = int(parse_qs(u.query).get("cursor", ["0"])[0])
            ups = [p for p in PROFILES if p["updated_time"] > cursor]
            return self._send(200, {"next_cursor": max([p["updated_time"] for p in PROFILES] + [cursor]),
                                    "upserts": ups, "deletes": DELETES})
        return self._send(200, [] if "plugins" in u.path or "printers" in u.path or "subscriptions" in u.path else {})

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0); body = self.rfile.read(n); self._log(body)
        u = urlparse(self.path)
        form = dict(parse_qsl(body.decode(errors="replace")))
        if u.path == "/oauth/device/code":
            if not form.get("client_id", "").startswith("oc_app_"):
                return self._send(400, {"error": "invalid_client"})
            dc, uc = secrets.token_hex(16), "%04X-%04X" % (secrets.randbelow(65536), secrets.randbelow(65536))
            EXT["pending"][dc] = {"user_code": uc, "approved": False, "exp": time.time() + 600}
            base = "http://127.0.0.1:%d/connect" % PORT
            return self._send(200, {"device_code": dc, "user_code": uc, "verification_uri": base,
                                    "verification_uri_complete": base + "?code=" + uc,
                                    "expires_in": 600, "interval": 1})
        if u.path == "/connect/approve":
            for d in EXT["pending"].values():
                if d["user_code"] == form.get("code"):
                    d["approved"] = True
                    return self._send(200, "<h1>Approved. You can close this tab.</h1>", "text/html")
            return self._send(404, "<h1>Unknown code</h1>", "text/html")
        if u.path == "/oauth/token":
            if not form.get("client_id", "").startswith("oc_app_"):
                return self._send(400, {"error": "invalid_client"})
            if form.get("grant_type") == "urn:ietf:params:oauth:grant-type:device_code":
                d = EXT["pending"].get(form.get("device_code"))
                if not d or time.time() > d["exp"]:
                    return self._send(400, {"error": "expired_token"})
                if not d["approved"]:
                    return self._send(400, {"error": "authorization_pending"})
                del EXT["pending"][form["device_code"]]
                return self._send(200, ext_tokens())
            if form.get("grant_type") == "refresh_token":
                if EXT["revoked"] or form.get("refresh_token") != EXT["refresh"]:
                    EXT["revoked"] = True
                    print(json.dumps({"REJECTED_EXT_REFRESH": form.get("refresh_token")}), flush=True)
                    return self._send(400, {"error": "invalid_grant", "error_description": "refresh token revoked or already used"})
                return self._send(200, ext_tokens())
            return self._send(400, {"error": "unsupported_grant_type"})
        if u.path == "/auth/v1/token":
            if "grant_type=refresh_token" in u.query:
                given = json.loads(body or b"{}").get("refresh_token")
                if TOKENS["adopt"] and TOKENS["current"] is None:
                    TOKENS["current"], TOKENS["adopt"] = given, False
                if TOKENS["revoked"] or given != TOKENS["current"]:
                    TOKENS["revoked"] = True
                    print(json.dumps({"REJECTED_REFRESH": given}), flush=True)
                    return self._send(400, {"error_code": "refresh_token_already_used",
                                            "msg": "Invalid Refresh Token: Already Used"})
            else:  # pkce: a fresh sign-in starts a new session
                TOKENS["revoked"] = False
            return self._send(200, session())
        if u.path == "/api/v1/sync/push":
            return self._send(200, {"success": True, "updated_time": int(time.time())})
        return self._send(200, {})

    do_PUT = do_POST
    def do_DELETE(self): self._log(); self._send(200, {})
    def log_message(self, *a): pass


ThreadingHTTPServer(("127.0.0.1", PORT), H).serve_forever()
