"""Fake Orca Cloud for checking laminus's Orca Cloud sync against a real OrcaSlicer build.

Serves just enough of Orca Cloud for OrcaSlicer's own client: the sign-in page (it signs
in by itself, no clicks inside the page), the token endpoint, and the preset pull feed.
Every request is printed as one JSON line, so a run shows exactly what Orca asked for.

    python3 scripts/orca_cloud_fake_server.py 8765        # 3 presets
    python3 scripts/orca_cloud_fake_server.py 8765 v2 --adopt   # one edited, one deleted
    python3 scripts/orca_cloud_fake_server.py 8765 v3 --adopt   # one renamed, one odd name
    (without --adopt a restarted server treats the stored session as revoked)

Point laminus (and so its OrcaSlicer) at it with ORCA_CLOUD_API_URL, ORCA_CLOUD_AUTH_URL
and ORCA_CLOUD_WEB_URL all set to http://127.0.0.1:8765. Recipe: docs/orca-cloud-sync.md.
Never point a real account's OrcaSlicer at it.
"""
import json, sys, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

PORT = int(sys.argv[1]) if len(sys.argv) > 1 else 8765
USER_ID = "11111111-2222-3333-4444-555555555555"
NOW = int(time.time())

PROFILES = [
    {"id": "aaaaaaaa-0000-0000-0000-000000000001", "name": "My PLA (cloud)", "updated_time": NOW, "created_time": NOW,
     "content": {"name": "My PLA (cloud)", "type": "filament", "inherits": "Bambu PLA Basic @BBL X1C",
                 "nozzle_temperature": "215,215", "filament_settings_id": "\"My PLA (cloud)\"",
                 "compatible_printers": "", "version": "2.4.0.0", "updated_time": str(NOW),
                 "filament_start_gcode": "; my start\nM104 S{nozzle_temperature[0]}"}},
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
if len(sys.argv) > 2 and sys.argv[2] == "v3":
    # rename "My PLA (cloud)" (same cloud id) and add a preset with an awkward name
    NOW3 = NOW + 2000
    PROFILES[0]["updated_time"] = NOW3
    PROFILES[0]["name"] = PROFILES[0]["content"]["name"] = "My PLA renamed"
    PROFILES.append({"id": "aaaaaaaa-0000-0000-0000-000000000004", "name": "../../evil/PLA",
                     "updated_time": NOW3, "created_time": NOW3,
                     "content": {"name": "../../evil/PLA", "type": "filament",
                                 "inherits": "Bambu PLA Basic @BBL X1C", "version": "2.4.0.0"}})
if len(sys.argv) > 2 and sys.argv[2] == "v2":
    NOW2 = NOW + 1000
    PROFILES[0]["updated_time"] = NOW2
    PROFILES[0]["content"]["nozzle_temperature"] = "205,205"
    PROFILES[0]["content"]["updated_time"] = str(NOW2)
    DELETES = [PROFILES[1]["id"]]
    PROFILES.pop(1)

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
