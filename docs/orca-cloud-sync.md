# Orca Cloud preset sync

Presets a user saves in desktop OrcaSlicer (2.4+, signed in to Orca Cloud) become slicable
profiles in laminus, and from there in Themis. Two modes, set with `ORCA_CLOUD_MODE`:

| | `api` (default) | `gui` (fallback) |
|---|---|---|
| How | Pair once with a code; laminus reads Orca Cloud's external-app API | laminus runs the installed OrcaSlicer GUI headless and lets it sync |
| Sign-in | Approve a short code in your Orca Cloud account | Sign in inside Orca's own window, streamed to the browser |
| Sync cost | One HTTPS request, about 0.1 s | Full Orca start, about 0.9 GB RAM for 5-6 s |
| Breaks when | Orca Cloud changes its external API | Orca stops writing the log lines laminus waits for |
| Code | `app/orca_cloud_api.py`, `app/orca_preset_convert.py` | `app/orca_cloud.py` |

Both write the same tree, so the catalog does not care which one ran:

```
/config/user/orca-cloud/<account>/{machine,process,filament}/<name>.json
```

## api mode: pairing with a code

This is the mechanism Bambuddy and BamDude use (OAuth 2.0 device authorization, RFC 8628).
Orca Cloud has no public developer guide yet; the details below come from those projects'
code and from OrcaSlicer issue #14028, where the Orca team said they welcome third-party
integrations.

- **App ID.** Every pairing and refresh call carries a public `client_id` (`oc_app_...`)
  issued by the Orca team. **laminus currently reuses Bambuddy's**, with the owner's
  consent, so the Orca Cloud approval screen and connected-apps list may name Bambuddy.
  TODO: when the Orca team issues an ID for laminus, change `DEFAULT_CLIENT_ID` in
  `app/orca_cloud_api.py` (or set `ORCA_CLOUD_CLIENT_ID`). Every install then pairs again.
- **Pair.** `POST /api/v1/orca-cloud/login/start` asks `POST /oauth/device/code` (scope
  `sync:read`, read-only) for a code. The card shows the code and a link to Orca Cloud; the
  owner approves it there. laminus polls `POST /oauth/token` until it gets a token pair
  (codes live 10 min), looks up the account id (`GET /api/v1/external-apps/me`) and runs
  the first sync.
- **Tokens.** Stored in `/config/orca-cloud/api-session.json` (mode 0600). The access token
  lives about 24 h; the refresh token is single-use and rotates. Replaying a spent one
  revokes the pairing, so laminus writes each new pair to disk before using it. A pull
  answered 401 gets one refresh and one retry.
- **Sync.** `GET /api/v1/external/sync/pull` with no cursor returns the full snapshot, as
  OrcaSlicer itself does at startup. laminus writes each preset and removes any file in the
  account folder the snapshot no longer has (cloud deletes and renames). An answer of the
  wrong shape changes nothing. Background sync: 60 s after boot, then every
  `ORCA_CLOUD_SYNC_INTERVAL_MINUTES`.
- **Format.** Orca Cloud stores each preset as a flat map of strings in Orca's serialized
  form (`"215,220"`, string lists as `"a";"b"` with C escapes). OrcaSlicer reads a string
  for any option, so a value kept as text still slices correctly. laminus turns list
  options into JSON lists anyway, so the catalog and the neutral API see the same shape as
  a preset saved by desktop Orca. Which options are lists comes from
  `app/orca_option_types.json`, generated from Orca's `PrintConfig.cpp` by
  `scripts/gen_orca_option_types.py`. Regenerate it after bumping `ORCA_VERSION`; an
  option missing from it stays a string. Desktop Orca drops a start G-code whose cloud
  value starts with `;`; laminus keeps it.
- **Revoked.** If the owner removes the app in Orca Cloud, or a refresh is refused, the
  sync reports "pair again", `needs_signin` turns true, background syncs pause and the
  synced presets stay. **Disconnect** deletes the tokens and the account folder. It does
  not tell Orca Cloud, so the owner also removes the app from their connected apps.
- **Cloudflare** in front of `api.orcaslicer.com` rejects Python's default User-Agent;
  laminus sends `Laminus/1.0`.

### Verified (api mode)

Against `scripts/orca_cloud_fake_server.py`, which implements the same endpoints, with
laminus running and a real browser on the card:

| Check | Result |
|---|---|
| Pair: code shown, approve in the "cloud" tab, card turns connected | yes, first sync ran on its own |
| Presets in `GET /api/v1/profiles` | yes (3) |
| Cloud edit / delete / rename / `../../evil/PLA` | 205 °C written / file removed / old name gone / `filament/PLA.json` |
| Revoke on the cloud side, then sync | fails with "pair again", presets kept |
| Pair again | yes, sync ok |
| Restart laminus, sync | yes, stored pairing reused |
| Disconnect | tokens and folder gone |
| Slice a cube: built-in X1C + cloud process + cloud filament, real Orca 2.4.2 | 0.16 mm layers, 215 °C, the cloud start G-code ran |

`tests/test_orca_cloud_api.py` pins this with an in-memory fake, including token rotation
(the new pair is on disk even when the pull after the refresh fails).

**Not verified: the real Orca Cloud.** This sandbox cannot reach `*.orcaslicer.com`. The
endpoints, parameters and token rules match Bambuddy's working client, but laminus has
not paired with a real account yet. First real pairing will show it.

## gui mode: OrcaSlicer does the syncing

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

**Sign-in (once).** `POST /api/v1/orca-cloud/login/start` starts Orca on a private display.
x11vnc shares that display, and laminus relays it to the browser over one websocket
(`/orca-cloud/vnc-ws`) to the noVNC page at `/orca-cloud/login`, so no extra port is
needed. The user clicks **Login / Register** in Orca's own window and signs in as on the
desktop. laminus closes the session once Orca has rewritten its session file and the
account's `sync_state` (compared with their state when the session opened, so signing in
again over a stale session works too). A session that is never completed times out after
15 min. The viewer page and its websocket need the one-time token that `login/start`
returns in `viewer_url`, and the websocket refuses a browser Origin that is not this host.
The `/config/orca-cloud` layout is created by the first sign-in, not at boot.

**Sync.** `POST /api/v1/orca-cloud/sync` starts Orca headless. laminus waits for the log
line Orca writes when its startup pull is done (`get_setting_list2 ret = N`), then waits
for `reload_settings restore printer`, which Orca logs on its main thread after it has
saved the files. Before stopping Orca, laminus waits (up to 15 s) for Orca to rewrite its
session file: Orca Cloud refresh tokens rotate on every use, and stopping Orca before it
saves the new one would replay a spent token next time, which revokes the session. Then
laminus stops Orca. This takes about 5–6 s once Orca is warm. The
catalog rebuilds when any file changed. A background sync runs 60 s after boot and then
every `ORCA_CLOUD_SYNC_INTERVAL_MINUTES` (30 by default; 0 turns it off).

**Session refused.** When Orca logs `[auth] event=refresh_rejected`, the sync stops at once
with "Orca Cloud refused the stored session; sign in again" and `needs_signin` turns true
(also after two pulls in a row that did not finish). Background syncs then pause, existing
presets stay, and the UI button reads **Sign in again**. In the sign-in window Orca first
shows "Login information expired": click OK, then Login / Register.

**Sign out.** `POST /api/v1/orca-cloud/signout` deletes Orca's token files and the
`orca-cloud/<account>/` folders. It deletes nothing else, and it never follows a symlink
out of the synced dir.

## What was verified in gui mode, and how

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
| Cloud rename (new name, old file gone) | yes |
| Odd name `../../evil/PLA` | stays inside the account folder (`filament/PLA.json`) |
| Rotating refresh tokens over 3 syncs in a row | 17 refreshes, 0 reuse rejections |
| Revoked session (server restarted without `--adopt`) | sync fails in 0.5 s, `needs_signin`, presets kept |
| Sign in again over the revoked session, then sync | yes, 0 rejections after sign-in |
| Orca pushes anything back during a sync run | no push requests seen |
| Synced presets appear in `GET /api/v1/profiles` | yes |

`tests/test_orca_cloud.py` pins the laminus side with a fake `orcaslicer` script. That
includes a regression test for stopping Orca before its main-thread save, which happened
during development.

### Re-check after bumping ORCA_VERSION

```bash
python3 scripts/orca_cloud_fake_server.py 8765 &   # add --adopt after a restart to keep the session
ORCA_CLOUD_MODE=gui ORCA_CLOUD_API_URL=http://127.0.0.1:8765 ORCA_CLOUD_AUTH_URL=http://127.0.0.1:8765 \
ORCA_CLOUD_WEB_URL=http://127.0.0.1:8765 ORCA_CLOUD_SYNC_INTERVAL_MINUTES=0 \
  uvicorn app.main:app --port 5000
# open /orca-cloud/login, click Login / Register: it signs in by itself
# restart the fake server with `v2`, then POST /api/v1/orca-cloud/sync and check
# "My PLA (cloud)" is 205 °C and "0.16mm Fine (cloud)" is gone
```

Use a scratch `/config` for this. The run signs that datadir in to the fake account.

## gui mode: not verified, and risks

- **Real Orca Cloud sign-in.** This sandbox cannot reach `*.orcaslicer.com`. Unknown: does
  Google/GitHub OAuth complete inside Orca's embedded WebKit when the redirect goes to
  `localhost:<port>` inside the container? It does on the desktop, with the same webview,
  but Google sometimes blocks embedded webviews. Email sign-in (if Orca Cloud offers it)
  avoids that.
- **Container recreate.** Orca derives its token-file key from `/etc/machine-id`.
  `entrypoint.sh` keeps one id in `/config/orca-cloud/machine-id` and installs it at each
  start. If `/etc/machine-id` is not writable, each recreate signs laminus out.
- **Orca log markers are not an API.** laminus reads `get_setting_list2 ret = N`,
  `reload_settings restore printer` and `[auth] event=refresh_rejected`. If a new Orca stops
  logging the first, syncs fail with "did not finish its preset pull in time". They fail loudly; nothing is
  corrupted. The re-check above catches it before release.
- **Name clashes.** A synced preset with the same `name` as a hand-made one in
  `/config/user/default` makes `inherits` lookups by that name ambiguous: the first one
  found wins. Both still list in the catalog under separate UUIDs.
- **Resources.** A sync run starts the full GUI: about 0.9 GB peak RSS for about 5 s
  (measured with 2.4.2). Make sure the container's memory limit has room for that next to
  concurrent slices. Orca also leaves `system/`, `ota/` and `printers/` in
  `/config/orca-cloud` (26 MB in total, measured). laminus keeps only the last 3 Orca logs
  there.
- **The sign-in viewer has no password**, like the rest of the laminus API. It needs the
  one-time token from `login/start`, but anyone who can call `login/start` gets one.
- **Pull only.** laminus never edits synced presets, so Orca has nothing to push. Two-way
  sync (presets created in laminus going to the cloud) is not built.
