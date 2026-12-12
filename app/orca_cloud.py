"""Orca Cloud preset sync, done by OrcaSlicer itself.

laminus does not speak the Orca Cloud protocol. It runs the installed OrcaSlicer GUI
headlessly (Xvfb) against a dedicated datadir, lets Orca sign in, pull, and convert the
account's user presets with its own code, and then reads the native preset files Orca
wrote. A protocol change in Orca Cloud is therefore absorbed by bumping ORCA_VERSION.

Layout (all under the durable /config volume):

    /config/orca-cloud/                 Orca's --datadir for sync runs
        OrcaSlicer.conf                 seeded by laminus (keys in `_seed_config`)
        orca_refresh_token.sec          Orca's encrypted session (key: /etc/machine-id)
        user -> /config/user/orca-cloud symlink, so synced presets land in the catalog
    /config/user/orca-cloud/<account-uuid>/{machine,process,filament}/*.json

Two ways Orca is run:

* **sync run** - start the GUI, wait for the log line Orca writes when its startup pull
  finishes (`get_setting_list2 ret = N`), give it a moment to write the files, stop it.
* **login session** - start the GUI on a display that a VNC server shares; the owner
  clicks "Login" in Orca's own window (through noVNC, proxied by laminus) once. Orca
  stores the session; later sync runs reuse it with no interaction.

Only one Orca GUI runs on this datadir at a time (`_lock`).
"""
from __future__ import annotations

import asyncio
import glob
import json
import logging
import os
import re
import secrets
import shutil
import signal
import time
from dataclasses import dataclass, field
from typing import Awaitable, Callable, Optional

logger = logging.getLogger("orcaslicer-api.orca_cloud")

_SYNC_DONE_RE = re.compile(rb"get_setting_list2 ret = (-?\d+)")
# Logged on Orca's main thread after it has saved the pulled presets to disk. The
# "cloud user preset number is" line comes earlier, from the sync thread, before any
# file is written: stopping Orca on it loses the update (seen against 2.4.2).
_SETTLED_RE = re.compile(rb"reload_settings restore printer")
_TOKEN_WRITE_WAIT_S = 15.0
# Orca's own log line when the auth server refuses the stored refresh token (revoked,
# already used, account changed). Definitive: the user has to sign in again.
_AUTH_REJECTED_RE = re.compile(rb"\[auth\] event=refresh_rejected")
_SETTLE_FALLBACK_S = 20.0
_ACCOUNT_RE = re.compile(r"^[0-9a-fA-F-]{8,64}$")
_PTYPES = ("machine", "process", "filament")
_KEEP_LOGS = 3

# The printer installed in the seeded config. Orca shows its blocking setup wizard
# while only the default printer is installed; any real vendor printer avoids it.
# It does not limit which cloud presets sync: Orca writes presets whose parent vendor
# is not installed as well (verified against 2.4.2).
_SEED_MODEL = {"vendor": "BBL", "model": "Bambu Lab X1 Carbon", "nozzle_diameter": "0.4"}
_SEED_MACHINE = "Bambu Lab X1 Carbon 0.4 nozzle"


@dataclass
class SyncResult:
    ok: bool
    message: str
    started_at: float
    finished_at: float
    changed: bool = False
    exit_marker: Optional[int] = None
    auth_rejected: bool = False

    def as_dict(self) -> dict:
        return {
            "ok": self.ok, "message": self.message, "changed": self.changed,
            "started_at": self.started_at, "finished_at": self.finished_at,
            "duration_s": round(self.finished_at - self.started_at, 1),
        }


@dataclass
class _LoginSession:
    procs: list = field(default_factory=list)
    started_at: float = 0.0
    display: str = ""
    vnc_port: int = 0
    watcher: Optional[asyncio.Task] = None
    # One-time secret the viewer's websocket must present (see main.orca_cloud_vnc_ws).
    token: str = ""
    # Session file / account pull markers as they were when the session opened: sign-in is
    # complete only once Orca has written fresh ones, so a stale or revoked session on disk
    # does not close a re-sign-in before anyone can click.
    baseline: dict = field(default_factory=dict)


class OrcaCloudSync:
    def __init__(
        self,
        datadir: str,
        synced_user_dir: str,
        orca_bin: str = "orcaslicer",
        on_changed: Optional[Callable[[], None]] = None,
        sync_timeout: float = 180.0,
        login_timeout: float = 900.0,
        vnc_display: str = ":98",
        vnc_port: int = 5998,
        url_overrides: Optional[dict] = None,
        display_wrapper: Optional[list] = None,
    ):
        self.datadir = datadir
        self.synced_user_dir = synced_user_dir
        self.orca_bin = orca_bin
        self.on_changed = on_changed
        self.sync_timeout = sync_timeout
        self.login_timeout = login_timeout
        self.vnc_display = vnc_display
        self.vnc_port = vnc_port
        # orca_api_url / orca_auth_url / orca_cloud_url: Orca's own config keys, used
        # only to point Orca at a test server. Empty means Orca's built-in defaults.
        self.url_overrides = {k: v for k, v in (url_overrides or {}).items() if v}
        # Sync runs get a throwaway X display of their own.
        self.display_wrapper = (["xvfb-run", "-a", "-s", "-screen 0 1280x800x24"]
                                if display_wrapper is None else list(display_wrapper))
        self._lock = asyncio.Lock()
        self._state = "idle"           # idle | syncing | login
        self._last: Optional[SyncResult] = None
        self._login: Optional[_LoginSession] = None
        self._proc: Optional[asyncio.subprocess.Process] = None
        # Set when a sync run never saw Orca finish its pull: the stored session is most
        # likely dead (revoked, rotated elsewhere, machine-id changed). Cleared by a good
        # sync or a completed sign-in. Periodic syncs pause while it is set.
        self.needs_signin = False
        self._missed = 0

    # ------------------------------------------------------------------ layout

    def ensure_layout(self) -> None:
        """Create the datadir and point its `user` at the synced dir inside the catalog's
        user root. Never deletes anything: a real (non-symlink) `user` dir is left alone
        and reported, rather than replaced."""
        os.makedirs(self.datadir, exist_ok=True)
        os.makedirs(self.synced_user_dir, exist_ok=True)
        link = os.path.join(self.datadir, "user")
        if os.path.islink(link):
            if os.path.realpath(link) != os.path.realpath(self.synced_user_dir):
                os.unlink(link)
                os.symlink(self.synced_user_dir, link)
        elif os.path.exists(link):
            logger.warning("Orca Cloud: %s is a real directory, not the expected symlink; "
                           "synced presets will not reach the catalog", link)
        else:
            os.symlink(self.synced_user_dir, link)
        self._seed_config()

    def _conf_path(self) -> str:
        return os.path.join(self.datadir, "OrcaSlicer.conf")

    def _seed_config(self) -> None:
        """Set only the keys a headless sync needs; keep everything else Orca wrote."""
        path = self._conf_path()
        conf: dict = {}
        if os.path.exists(path):
            try:
                with open(path, encoding="utf-8") as fh:
                    conf = json.load(fh)
            except (OSError, ValueError):
                logger.warning("Orca Cloud: unreadable %s, rewriting it", path)
                conf = {}
        app = conf.setdefault("app", {})
        app.update({
            "sync_user_preset": True,        # off by default in Orca
            "stealth_mode": False,
            "use_encrypted_token_file": True,  # no keyring in a container
            "language": "en_US",
            "check_stable_update_only": True,
        })
        for key in ("orca_api_url", "orca_auth_url", "orca_cloud_url"):
            if key in self.url_overrides:
                app[key] = self.url_overrides[key]
            else:
                app.pop(key, None)
        # Stealth mode is forced on until the wizard is marked finished.
        conf.setdefault("firstguide", {})["finish"] = True
        if not conf.get("models"):
            conf["models"] = [dict(_SEED_MODEL)]
            conf.setdefault("presets", {})["machine"] = _SEED_MACHINE
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(conf, fh, indent=1)
        os.replace(tmp, path)

    # ------------------------------------------------------------------ state

    def account_ids(self) -> list[str]:
        if not os.path.isdir(self.synced_user_dir):
            return []
        return sorted(
            d for d in os.listdir(self.synced_user_dir)
            if d != "default" and _ACCOUNT_RE.match(d)
            and os.path.isdir(os.path.join(self.synced_user_dir, d))
        )

    def _token_path(self) -> str:
        return os.path.join(self.datadir, "orca_refresh_token.sec")

    def has_session(self) -> bool:
        return os.path.exists(self._token_path())

    @staticmethod
    def _mtime(path: str) -> int:
        try:
            return os.stat(path).st_mtime_ns
        except OSError:
            return 0

    def _signin_markers(self) -> dict:
        marks = {"token": self._mtime(self._token_path())}
        for a in self.account_ids():
            marks[a] = self._mtime(os.path.join(self.synced_user_dir, a, "sync_state"))
        return marks

    def unexpected_files(self) -> list[str]:
        """Preset files Orca wrote anywhere but <account>/<type>/<name>.json. Orca names
        files after cloud preset names; this is the check that none escaped that shape."""
        bad = []
        for root, _dirs, files in os.walk(self.synced_user_dir):
            for f in files:
                if not f.endswith(".json"):
                    continue
                rel = os.path.relpath(os.path.join(root, f), self.synced_user_dir).split(os.sep)
                if len(rel) != 3 or rel[1] not in _PTYPES:
                    bad.append("/".join(rel))
        return sorted(bad)

    def profile_counts(self) -> dict:
        counts = {p: 0 for p in _PTYPES}
        for acct in self.account_ids():
            for p in _PTYPES:
                counts[p] += len(glob.glob(os.path.join(self.synced_user_dir, acct, p, "*.json")))
        return counts

    def _snapshot(self) -> set:
        out = set()
        for root, _dirs, files in os.walk(self.synced_user_dir):
            for f in files:
                if f.endswith(".json"):
                    p = os.path.join(root, f)
                    try:
                        st = os.stat(p)
                    except OSError:
                        continue
                    out.add((os.path.relpath(p, self.synced_user_dir), st.st_mtime_ns, st.st_size))
        return out

    def status(self) -> dict:
        login = None
        if self._login is not None:
            login = {"started_at": self._login.started_at,
                     "expires_at": self._login.started_at + self.login_timeout}
        return {
            "state": self._state,
            "connected": self.has_session() and bool(self.account_ids()) and not self.needs_signin,
            "needs_signin": self.needs_signin,
            "has_session": self.has_session(),
            "accounts": self.account_ids(),
            "profile_counts": self.profile_counts(),
            "last_sync": self._last.as_dict() if self._last else None,
            "login": login,
            "orca_installed": shutil.which(self.orca_bin) is not None,
        }

    # ------------------------------------------------------------------ processes

    def _env(self) -> dict:
        env = dict(os.environ)
        env.setdefault("LANG", "en_US.UTF-8")
        env["LC_ALL"] = env.get("LC_ALL") or "en_US.UTF-8"
        return env

    def _orca_cmd(self) -> list[str]:
        return [self.orca_bin, "--datadir", self.datadir]

    async def _spawn(self, argv: list[str], env: Optional[dict] = None) -> asyncio.subprocess.Process:
        return await asyncio.create_subprocess_exec(
            *argv, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
            env=env or self._env(), start_new_session=True,
        )

    @staticmethod
    async def _stop(proc: Optional[asyncio.subprocess.Process], grace: float = 10.0) -> None:
        if proc is None or proc.returncode is not None:
            return
        for sig, wait in ((signal.SIGTERM, grace), (signal.SIGKILL, 5.0)):
            try:
                os.killpg(proc.pid, sig)
            except (ProcessLookupError, PermissionError):
                return
            try:
                await asyncio.wait_for(proc.wait(), timeout=wait)
                return
            except asyncio.TimeoutError:
                continue

    def _logs(self) -> set:
        return {p for p in glob.glob(os.path.join(self.datadir, "log", "*")) if os.path.isfile(p)}

    def _new_log(self, existing: set) -> Optional[str]:
        """The log this run's Orca created. Never an earlier run's log, which holds that
        run's completion marker."""
        logs = self._logs() - existing
        return max(logs, key=os.path.getmtime) if logs else None

    def _prune_logs(self) -> None:
        logs = sorted(glob.glob(os.path.join(self.datadir, "log", "*")), key=os.path.getmtime)
        for p in logs[:-_KEEP_LOGS]:
            try:
                os.remove(p)
            except OSError:
                pass

    # ------------------------------------------------------------------ sync run

    async def sync(self) -> SyncResult:
        """One headless Orca run: start, wait for its startup pull, stop."""
        if self._lock.locked():
            return SyncResult(False, f"busy ({self._state})", time.time(), time.time())
        async with self._lock:
            self._state = "syncing"
            try:
                result = await self._sync_locked()
            finally:
                self._state = "idle"
            self._last = result
            if result.ok:
                self.needs_signin = False
                self._missed = 0
            elif result.auth_rejected:
                self.needs_signin = True
            elif result.exit_marker is None and "not signed in" not in result.message:
                # Twice in a row: one miss can be a network blip, two is a dead session.
                self._missed += 1
                if self._missed >= 2:
                    self.needs_signin = True
            if result.changed and self.on_changed:
                self.on_changed()
            return result

    async def _wait_token_written(self, before: int, deadline: float) -> None:
        until = min(deadline, time.time() + _TOKEN_WRITE_WAIT_S)
        while time.time() < until:
            if self._mtime(self._token_path()) != before:
                await asyncio.sleep(0.5)  # atomic rename has landed; let the lock release
                return
            await asyncio.sleep(0.25)
        logger.warning("Orca Cloud: session file not rewritten during the run; stopping anyway")

    async def _sync_locked(self) -> SyncResult:
        started = time.time()
        if not self.has_session():
            return SyncResult(False, "not signed in to Orca Cloud", started, time.time())
        self.ensure_layout()
        before = self._snapshot()
        old_logs = self._logs()
        argv = [*self.display_wrapper, *self._orca_cmd()]
        self._proc = await self._spawn(argv)
        marker: Optional[int] = None
        settled = False
        deadline = started + self.sync_timeout
        log_path: Optional[str] = None
        offset = 0
        tail = b""
        settle_until = 0.0
        token_before = self._mtime(self._token_path())
        rejected = False
        try:
            while time.time() < deadline:
                if self._proc.returncode is not None:
                    break
                log_path = log_path or self._new_log(old_logs)
                if log_path:
                    with open(log_path, "rb") as fh:
                        fh.seek(offset)
                        raw = fh.read()
                    offset += len(raw)
                    if _AUTH_REJECTED_RE.search(raw):
                        rejected = True
                        break
                    tail = (tail + raw)[-200_000:]
                    if marker is None:
                        m = _SYNC_DONE_RE.search(tail)
                        if m:
                            marker = int(m.group(1))
                            settle_until = time.time() + _SETTLE_FALLBACK_S
                            tail = tail[m.end():]
                    if marker is not None and _SETTLED_RE.search(tail):
                        settled = True
                    if marker is not None and (settled or time.time() >= settle_until):
                        # Supabase rotates the refresh token on each use and revokes the
                        # family if a spent one is replayed: never stop Orca before it has
                        # written the rotated token back, or the next run signs us out.
                        await self._wait_token_written(token_before, deadline)
                        break
                await asyncio.sleep(0.5)
        finally:
            await self._stop(self._proc)
            self._proc = None
            self._prune_logs()
        finished = time.time()
        changed = self._snapshot() != before
        if rejected:
            return SyncResult(False, "Orca Cloud refused the stored session; sign in again",
                              started, finished, changed, marker, auth_rejected=True)
        if marker is None:
            return SyncResult(False, "Orca did not finish its preset pull in time (signed out, "
                              "or the cloud is unreachable); see the Orca log in the datadir",
                              started, finished, changed)
        if marker != 0:
            return SyncResult(False, f"Orca reported preset pull error {marker}", started,
                              finished, changed, marker)
        odd = self.unexpected_files()
        if odd:
            logger.warning("Orca Cloud: preset files outside <account>/<type>/: %s", odd)
            return SyncResult(True, f"synced, but {len(odd)} file(s) in an unexpected place: "
                              + ", ".join(odd[:3]), started, finished, changed, marker)
        return SyncResult(True, "synced", started, finished, changed, marker)

    # ------------------------------------------------------------------ login session

    async def start_login(self) -> dict:
        """Run Orca's GUI on a VNC-shared display so the owner can sign in once."""
        if self._login is not None:
            return self.status()
        if self._lock.locked():
            raise RuntimeError(f"busy ({self._state})")
        await self._lock.acquire()
        try:
            self.ensure_layout()
            sess = _LoginSession(started_at=time.time(), display=self.vnc_display,
                                 vnc_port=self.vnc_port, token=secrets.token_urlsafe(24),
                                 baseline=self._signin_markers())
            env = self._env()
            env["DISPLAY"] = self.vnc_display
            sess.procs.append(await self._spawn(
                ["Xvfb", self.vnc_display, "-screen", "0", "1280x860x24", "-nolisten", "tcp"], env))
            await asyncio.sleep(1.0)
            sess.procs.append(await self._spawn(
                ["x11vnc", "-display", self.vnc_display, "-rfbport", str(self.vnc_port),
                 "-localhost", "-nopw", "-forever", "-shared", "-quiet"], env))
            sess.procs.append(await self._spawn(self._orca_cmd(), env))
        except Exception:
            self._lock.release()
            raise
        self._state = "login"
        self._login = sess
        sess.watcher = asyncio.create_task(self._watch_login(sess))
        return self.status()

    async def _watch_login(self, sess: _LoginSession) -> None:
        """End the session once Orca has a stored session and has written the account
        folder (its first pull), or when the owner takes too long."""
        try:
            while time.time() < sess.started_at + self.login_timeout:
                await asyncio.sleep(2.0)
                if sess.procs and sess.procs[-1].returncode is not None:
                    break  # Orca window was closed
                if self._signin_completed(sess):
                    await asyncio.sleep(5.0)  # let the first pull finish writing
                    self.needs_signin = False
                    break
        finally:
            await self._end_login(sess)

    def _signin_completed(self, sess: _LoginSession) -> bool:
        """Orca wrote a fresh session file AND a fresh pull marker for some account."""
        now = self._signin_markers()
        base = sess.baseline
        if not now["token"] or now["token"] == base.get("token", 0):
            return False
        return any(v and v != base.get(k, 0) for k, v in now.items() if k != "token")

    def login_token(self) -> Optional[str]:
        return self._login.token if self._login is not None else None

    async def _end_login(self, sess: _LoginSession) -> None:
        if self._login is not sess:
            return
        for p in reversed(sess.procs):
            await self._stop(p, grace=5.0)
        self._login = None
        self._state = "idle"
        self._prune_logs()
        if self._lock.locked():
            self._lock.release()
        if self.has_session() and self.on_changed:
            self.on_changed()

    async def stop_login(self) -> dict:
        sess = self._login
        if sess is not None:
            if sess.watcher:
                sess.watcher.cancel()
                try:
                    await sess.watcher
                except (asyncio.CancelledError, Exception):
                    pass
            await self._end_login(sess)
        return self.status()

    # ------------------------------------------------------------------ sign out

    async def sign_out(self) -> dict:
        """Forget the session and remove the presets this sync wrote. Touches only the
        token files in the datadir and account folders inside the synced dir."""
        await self.stop_login()
        async with self._lock:
            for name in ("orca_refresh_token.sec", "orca_refresh_token.lock"):
                try:
                    os.remove(os.path.join(self.datadir, name))
                except FileNotFoundError:
                    pass
            root = os.path.realpath(self.synced_user_dir)
            for acct in self.account_ids():
                target = os.path.realpath(os.path.join(self.synced_user_dir, acct))
                if os.path.dirname(target) != root:
                    continue  # symlink escaping the synced dir: never follow it
                shutil.rmtree(target)
            self.needs_signin = False
        if self.on_changed:
            self.on_changed()
        return self.status()

    # ------------------------------------------------------------------ periodic

    async def run_periodic(self, interval_s: float, initial_delay_s: float = 60.0,
                           sleep: Callable[[float], Awaitable[None]] = asyncio.sleep) -> None:
        """Sync shortly after startup, then every `interval_s`, while signed in.
        Never raises (except cancellation)."""
        delay = initial_delay_s
        while True:
            await sleep(delay)
            delay = interval_s
            if not self.has_session() or self.needs_signin or self._lock.locked():
                continue
            try:
                r = await self.sync()
                logger.info("Orca Cloud periodic sync: %s", r.message)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Orca Cloud periodic sync failed")
