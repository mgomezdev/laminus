# Orca Cloud preset sync

Presets a user saves in desktop OrcaSlicer (2.4+, signed in to Orca Cloud) become slicable
profiles in laminus, and from there in Themis.

## How it works: OrcaSlicer does the syncing

laminus does not implement the Orca Cloud protocol. It runs the OrcaSlicer it already
installs (the GUI, under Xvfb) against a dedicated datadir and lets Orca sign in, pull,
and convert presets with its own code. laminus only reads the native preset files Orca
writes. When Orca Cloud changes its API or format, bumping `ORCA_VERSION` brings the
matching client. laminus has nothing to update.

```
/config/orca-cloud/                    Orca's --datadir for sync runs (durable)
    OrcaSlicer.conf                    laminus sets the few keys a headless run needs
    orca_refresh_token.sec             Orca's own encrypted session
    machine-id                         see "Container recreate" below
    user -> /config/user/orca-cloud    so Orca writes straight into the catalog's tree
/config/user/orca-cloud/<account-uuid>/{machine,process,filament}/<name>.json (+ .info)
```

The catalog already walks `/config/user` and resolves `inherits`. Synced presets are thin
diffs against vendor bases, so they pick up vendor updates like any thin user preset.
Their `rel_path` is `orca-cloud/<account>/<type>/<name>.json`. UUIDs stay stable across
syncs. A preset renamed in the cloud gets a new UUID.

**Sign-in (once).** `POST /api/orca-cloud/login/start` starts Orca on a private display.
x11vnc shares that display, and laminus relays it to the browser over one websocket
(`/orca-cloud/vnc-ws`) to the noVNC page at `/orca-cloud/login`, so no extra port is
needed. The user clicks **Login / Register** in Orca's own window and signs in as on the
desktop. laminus closes the session once Orca has stored the session and written the
account folder. A session that is never completed times out after 15 min.

**Sync.** `POST /api/orca-cloud/sync` starts Orca headless. laminus waits for the log
line Orca writes when its startup pull is done (`get_setting_list2 ret = N`), then waits
for `reload_settings restore printer`, which Orca logs on its main thread after it has
saved the files. Then laminus stops Orca. This takes about 5 s once Orca is warm. The
catalog rebuilds when any file changed. A background sync runs 60 s after boot and then
every `ORCA_CLOUD_SYNC_INTERVAL_MINUTES` (30 by default; 0 turns it off).

**Sign out.** `POST /api/orca-cloud/signout` deletes Orca's token files and the
`orca-cloud/<account>/` folders. It deletes nothing else, and it never follows a symlink
out of the synced dir.

## What was verified, and how

Verified against a real OrcaSlicer 2.4.2 AppImage, headless, pointed at
`scripts/orca_cloud_fake_server.py` through Orca's own `orca_api_url` / `orca_auth_url` /
`orca_cloud_url` config keys:

| Check | Result |
|---|---|
| GUI starts headless with the seeded config (no setup wizard, no stealth-mode prompt) | yes |
| Sign-in through laminus's `/orca-cloud/login` page, with a click in Orca's streamed window | yes: PKCE code exchanged, session stored |
| First pull writes native presets (vectors sized per extruder variant, `.info` with `setting_id`) | yes |
| Preset whose vendor is not installed (Creality, with only BBL installed) | still written |
| Restart with no interaction reuses the stored session | yes |
| Cloud edit propagates (215 → 205 °C) | yes |
| Cloud delete removes the file | yes |
| Orca pushes anything back during a sync run | no push requests seen |
| Synced presets appear in `GET /api/profiles` | yes |

`tests/test_orca_cloud.py` pins the laminus side with a fake `orcaslicer` script. That
includes a regression test for stopping Orca before its main-thread save, which happened
during development.

### Re-check after bumping ORCA_VERSION

```bash
python3 scripts/orca_cloud_fake_server.py 8765 &
ORCA_CLOUD_API_URL=http://127.0.0.1:8765 ORCA_CLOUD_AUTH_URL=http://127.0.0.1:8765 \
ORCA_CLOUD_WEB_URL=http://127.0.0.1:8765 ORCA_CLOUD_SYNC_INTERVAL_MINUTES=0 \
  uvicorn app.main:app --port 5000
# open /orca-cloud/login, click Login / Register: it signs in by itself
# restart the fake server with `v2`, then POST /api/orca-cloud/sync and check
# "My PLA (cloud)" is 205 °C and "0.16mm Fine (cloud)" is gone
```

Use a scratch `/config` for this. The run signs that datadir in to the fake account.

## Not verified, and risks

- **Real Orca Cloud sign-in.** This sandbox cannot reach `*.orcaslicer.com`. Unknown: does
  Google/GitHub OAuth complete inside Orca's embedded WebKit when the redirect goes to
  `localhost:<port>` inside the container? It does on the desktop, with the same webview,
  but Google sometimes blocks embedded webviews. Email sign-in (if Orca Cloud offers it)
  avoids that.
- **Container recreate.** Orca derives its token-file key from `/etc/machine-id`.
  `entrypoint.sh` keeps one id in `/config/orca-cloud/machine-id` and installs it at each
  start. If `/etc/machine-id` is not writable, each recreate signs laminus out.
- **Orca log markers are not an API.** If a new Orca stops logging `get_setting_list2 ret`,
  syncs fail with "did not finish its preset pull in time". They fail loudly; nothing is
  corrupted. The re-check above catches it before release.
- **Name clashes.** A synced preset with the same `name` as a hand-made one in
  `/config/user/default` makes `inherits` lookups by that name ambiguous: the first one
  found wins. Both still list in the catalog under separate UUIDs.
- **Resources.** A sync run starts the full GUI: about 0.9 GB peak RSS for about 5 s
  (measured with 2.4.2). Make sure the container's memory limit has room for that next to
  concurrent slices. Orca also leaves `system/`, `ota/` and `printers/` in
  `/config/orca-cloud` (26 MB in total, measured). laminus keeps only the last 3 Orca logs
  there.
- **The sign-in viewer has no password**, like the rest of the laminus API. Anyone who can
  reach laminus while a sign-in session is open can use that Orca window.
- **Pull only.** laminus never edits synced presets, so Orca has nothing to push. Two-way
  sync (presets created in laminus going to the cloud) is not built.
