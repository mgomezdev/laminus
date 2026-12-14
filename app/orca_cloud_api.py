"""Orca Cloud preset sync through Orca Cloud's external-app API (pairing code).

The owner pairs laminus once: laminus asks Orca Cloud for a device code (OAuth 2.0
device authorization, RFC 8628), shows the short code and a link, and the owner approves
it in their Orca Cloud account. laminus then holds a read-only (`sync:read`) token pair
and pulls the account's presets with `GET /api/v1/external/sync/pull`. No OrcaSlicer
process runs. Each sync takes a full snapshot and reconciles the folder against it, as
OrcaSlicer itself does at startup, so there is no cursor to lose.

Token rules (from Orca Cloud's behaviour as other external apps report it): opaque
`oc_ext_` access token (~24 h) and a single-use refresh token that rotates on every
refresh. Replaying a spent refresh token outside a short grace window revokes the whole
pairing, so a new pair is written to disk before anything else uses it.

Layout:
    /config/orca-cloud/api-session.json          tokens + account id (mode 0600)
    /config/user/orca-cloud/<account>/{machine,process,filament}/<name>.json

The preset files are owned by this module: anything in an account's folder that the
latest snapshot does not contain is removed.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shutil
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from typing import Awaitable, Callable, Optional

from app.orca_cloud import SyncResult
from app.orca_preset_convert import cloud_to_native

logger = logging.getLogger("laminus.orca_cloud_api")

DEFAULT_API_BASE = "https://api.orcaslicer.com"
# TODO(orca-app-id): this is the public client id Orca Cloud issued to Bambuddy, reused
# with the owner's consent until the Orca team issues one for laminus (requested on
# OrcaSlicer issue #14028). Replace the default here, or set ORCA_CLOUD_CLIENT_ID. Changing
# it means every laminus install has to pair again.
DEFAULT_CLIENT_ID = "oc_app_e873d49ce7dbcc7dca8ba386"
DEFAULT_SCOPE = "sync:read"
USER_AGENT = "Laminus/1.0"  # Cloudflare in front of the API rejects urllib's default UA

_PTYPES = ("machine", "process", "filament")
_REFRESH_LEEWAY_S = 300
_ACCOUNT_SAFE_RE = re.compile(r"[^A-Za-z0-9_.-]")

# (method, url, headers, body, timeout) -> (status, body bytes). Network errors raise OSError.
Transport = Callable[[str, str, dict, Optional[bytes], float], tuple[int, bytes]]


def urllib_transport(method: str, url: str, headers: dict, body: Optional[bytes],
                     timeout: float) -> tuple[int, bytes]:
    req = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read() or b""


class CloudError(Exception):
    """Network or unexpected server answer. Retrying later may work."""


class CloudAuthError(CloudError):
    """The pairing is gone (revoked, expired, refresh refused). Pair again."""


def _json(body: bytes) -> object:
    try:
        return json.loads(body.decode("utf-8") or "null")
    except (ValueError, UnicodeDecodeError):
        return None


def _error_code(body: bytes) -> str:
    d = _json(body)
    if isinstance(d, dict):
        for k in ("error", "error_code", "code"):
            if isinstance(d.get(k), str):
                return d[k]
    return ""


def _describe(status: int, body: bytes) -> str:
    d = _json(body)
    if isinstance(d, dict):
        for k in ("error_description", "message", "msg", "error"):
            if isinstance(d.get(k), str) and d[k]:
                return f"{d[k]} (HTTP {status})"
    return f"HTTP {status}: {body[:200].decode('utf-8', 'replace')}"


def safe_filename(name: str) -> str:
    """A preset name as one file name inside its folder: no path parts, no leading dots."""
    base = name.replace("\\", "/").split("/")[-1].strip().lstrip(".")
    base = "".join(ch for ch in base if ch >= " " and ch not in '<>:"|?*')
    return base[:150].strip() or "preset"


@dataclass
class _Pairing:
    device_code: str
    user_code: str
    verification_uri: str
    verification_uri_complete: str
    expires_at: float
    interval: float
    task: Optional[asyncio.Task] = None
    error: Optional[str] = None
    started_at: float = field(default_factory=time.time)

    def public(self) -> dict:
        return {
            "user_code": self.user_code,
            "verification_uri": self.verification_uri,
            "verification_uri_complete": self.verification_uri_complete or self.verification_uri,
            "expires_at": self.expires_at,
            "error": self.error,
        }


class OrcaCloudPairing:
    mode = "api"

    def __init__(
        self,
        datadir: str,
        synced_user_dir: str,
        on_changed: Optional[Callable[[], None]] = None,
        api_base: str = "",
        client_id: str = "",
        scope: str = DEFAULT_SCOPE,
        transport: Transport = urllib_transport,
        http_timeout: float = 30.0,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ):
        self.datadir = datadir
        self.synced_user_dir = synced_user_dir
        self.on_changed = on_changed
        self.api_base = (api_base or DEFAULT_API_BASE).rstrip("/")
        self.client_id = client_id or DEFAULT_CLIENT_ID
        self.scope = scope
        self.transport = transport
        self.http_timeout = http_timeout
        self._sleep = sleep
        self._lock = asyncio.Lock()
        self._state = "idle"
        self._last: Optional[SyncResult] = None
        self._pairing: Optional[_Pairing] = None
        self._last_pairing_error: Optional[str] = None
        self.needs_signin = False

    # ------------------------------------------------------------------ storage
    @property
    def _session_path(self) -> str:
        return os.path.join(self.datadir, "api-session.json")

    def _load(self) -> dict:
        try:
            with open(self._session_path, encoding="utf-8") as f:
                d = json.load(f)
            return d if isinstance(d, dict) else {}
        except (OSError, ValueError):
            return {}

    def _save(self, d: dict) -> None:
        os.makedirs(self.datadir, exist_ok=True)
        tmp = self._session_path + ".tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(d, f)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, self._session_path)

    def has_session(self) -> bool:
        return bool(self._load().get("refresh_token"))

    def _account_dir(self, account: str) -> str:
        return os.path.join(self.synced_user_dir, _ACCOUNT_SAFE_RE.sub("_", account) or "account")

    def account_ids(self) -> list[str]:
        acct = self._load().get("account")
        return [acct] if acct and os.path.isdir(self._account_dir(acct)) else []

    def profile_counts(self) -> dict:
        counts = {t: 0 for t in _PTYPES}
        for acct in self.account_ids():
            for t in _PTYPES:
                d = os.path.join(self._account_dir(acct), t)
                if os.path.isdir(d):
                    counts[t] += sum(1 for n in os.listdir(d) if n.endswith(".json"))
        return counts

    def status(self) -> dict:
        has = self.has_session()
        p = self._pairing
        return {
            "mode": self.mode,
            "state": self._state,
            "connected": has and bool(self.account_ids()) and not self.needs_signin,
            "needs_signin": self.needs_signin,
            "has_session": has,
            "accounts": self.account_ids(),
            "account_label": self._load().get("account_label"),
            "profile_counts": self.profile_counts(),
            "last_sync": self._last.as_dict() if self._last else None,
            "pairing": p.public() if p else None,
            "pairing_error": self._last_pairing_error,
            "login": None,
        }

    # ------------------------------------------------------------------ HTTP
    async def _call(self, method: str, path: str, *, form: Optional[dict] = None,
                    token: Optional[str] = None) -> tuple[int, bytes]:
        headers = {"User-Agent": USER_AGENT, "Accept": "application/json"}
        body = None
        if form is not None:
            body = urllib.parse.urlencode(form).encode()
            headers["Content-Type"] = "application/x-www-form-urlencoded"
        if token:
            headers["Authorization"] = f"Bearer {token}"
        try:
            return await asyncio.to_thread(self.transport, method, self.api_base + path, headers,
                                           body, self.http_timeout)
        except OSError as e:
            raise CloudError(f"cannot reach Orca Cloud: {e}") from e

    def _apply_tokens(self, sess: dict, data: object) -> dict:
        if not isinstance(data, dict) or not data.get("access_token"):
            raise CloudError("Orca Cloud token answer has no access_token")
        sess = dict(sess)
        sess["access_token"] = data["access_token"]
        if data.get("refresh_token"):
            sess["refresh_token"] = data["refresh_token"]
        exp = data.get("expires_in")
        sess["expires_at"] = time.time() + float(exp) if isinstance(exp, (int, float)) and exp > 0 else None
        return sess

    async def _refresh(self, sess: dict) -> dict:
        status, body = await self._call("POST", "/oauth/token", form={
            "grant_type": "refresh_token", "refresh_token": sess.get("refresh_token", ""),
            "client_id": self.client_id,
        })
        if status in (400, 401, 403):
            raise CloudAuthError(f"Orca Cloud refused the stored pairing: {_describe(status, body)}")
        if status >= 400:
            raise CloudError(f"token refresh failed: {_describe(status, body)}")
        sess = self._apply_tokens(sess, _json(body))
        self._save(sess)  # the old refresh token is spent: persist the new pair first
        return sess

    async def _fresh_session(self, force: bool = False) -> dict:
        sess = self._load()
        if not sess.get("refresh_token"):
            raise CloudAuthError("not paired with Orca Cloud")
        exp = sess.get("expires_at")
        if force or not sess.get("access_token") or (exp is not None and exp - time.time() < _REFRESH_LEEWAY_S):
            sess = await self._refresh(sess)
        return sess

    async def _authed_get(self, path: str) -> tuple[int, bytes]:
        sess = await self._fresh_session()
        status, body = await self._call("GET", path, token=sess["access_token"])
        if status == 401:  # access token revoked or expired early: one refresh, one retry
            sess = await self._fresh_session(force=True)
            status, body = await self._call("GET", path, token=sess["access_token"])
            if status == 401:
                raise CloudAuthError("Orca Cloud refused the pairing's token")
        return status, body

    # ------------------------------------------------------------------ pairing
    async def start_pairing(self, instance_url: str = "") -> dict:
        if self._pairing and not self._pairing.error and time.time() < self._pairing.expires_at:
            return self.status()
        form = {"client_id": self.client_id, "scope": self.scope, "instance_label": "Laminus"}
        if instance_url:
            form["instance_url"] = instance_url
        status, body = await self._call("POST", "/oauth/device/code", form=form)
        if status >= 400:
            raise CloudError(f"Orca Cloud refused to start pairing: {_describe(status, body)}")
        d = _json(body)
        if not isinstance(d, dict) or not d.get("device_code") or not d.get("user_code"):
            raise CloudError("Orca Cloud pairing answer has no device_code / user_code")
        self._pairing = _Pairing(
            device_code=d["device_code"], user_code=d["user_code"],
            verification_uri=d.get("verification_uri", ""),
            verification_uri_complete=d.get("verification_uri_complete", ""),
            expires_at=time.time() + float(d.get("expires_in") or 600),
            interval=max(1.0, float(d.get("interval") or 5)),
        )
        self._last_pairing_error = None
        self._state = "pairing"
        self._pairing.task = asyncio.create_task(self._poll(self._pairing))
        return self.status()

    async def _poll(self, p: _Pairing) -> None:
        try:
            while time.time() < p.expires_at:
                await self._sleep(p.interval)
                if self._pairing is not p:
                    return
                status, body = await self._call("POST", "/oauth/token", form={
                    "grant_type": "urn:ietf:params:oauth:grant-type:device_code",
                    "device_code": p.device_code, "client_id": self.client_id,
                })
                if status < 400:
                    await self._paired(_json(body))
                    return
                err = _error_code(body)
                if err == "authorization_pending":
                    continue
                if err == "slow_down":
                    p.interval += 5
                    continue
                if err == "access_denied":
                    raise CloudAuthError("pairing was declined in Orca Cloud")
                if err in ("expired_token", "invalid_grant"):
                    break
                raise CloudError(f"pairing failed: {_describe(status, body)}")
            raise CloudAuthError("the pairing code expired before it was approved; start again")
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.warning("Orca Cloud pairing ended: %s", e)
            p.error = str(e)
            self._last_pairing_error = str(e)
        finally:
            if self._pairing is p:
                self._pairing = None
                if self._state == "pairing":
                    self._state = "idle"

    async def _paired(self, data: object) -> None:
        old = self._load()
        sess = self._apply_tokens({}, data)
        self._save(sess)
        account, label = "account", None
        try:
            status, body = await self._call("GET", "/api/v1/external-apps/me", token=sess["access_token"])
            me = _json(body) if status < 400 else None
            if isinstance(me, dict):
                account = str(me.get("user_id") or me.get("connection_id") or account)
                label = me.get("email") or me.get("username") or me.get("display_name")
        except CloudError as e:
            logger.info("Orca Cloud introspection failed, using a generic account folder: %s", e)
        if old.get("account") and old["account"] != account:
            self._remove_account(old["account"])  # a different Orca account replaced the old one
        sess.update(account=account, account_label=label, paired_at=time.time())
        self._save(sess)
        self.needs_signin = False
        self._state = "idle"
        self._pairing = None
        r = await self.sync()
        logger.info("Orca Cloud paired; first sync: %s", r.message)

    def login_token(self) -> Optional[str]:
        return None  # no Orca window to stream in this mode

    async def stop_login(self) -> dict:
        p, self._pairing = self._pairing, None
        if p and p.task and not p.task.done():
            p.task.cancel()
        if self._state == "pairing":
            self._state = "idle"
        return self.status()

    # ------------------------------------------------------------------ sync
    async def sync(self) -> SyncResult:
        if self._lock.locked():
            now = time.time()
            return SyncResult(False, "a sync is already running", now, now)
        async with self._lock:
            self._state = "syncing"
            started = time.time()
            try:
                changed, n, skipped = await self._sync_locked()
                msg = f"synced {n} preset(s)" + (f", skipped {skipped} unusable" if skipped else "")
                self._last = SyncResult(True, msg, started, time.time(), changed=changed)
                self.needs_signin = False
            except CloudAuthError as e:
                self.needs_signin = True
                self._last = SyncResult(False, f"{e}; pair again", started, time.time(), auth_rejected=True)
            except CloudError as e:
                self._last = SyncResult(False, str(e), started, time.time())
            except Exception as e:  # never let a bad record take the server down
                logger.exception("Orca Cloud sync failed")
                self._last = SyncResult(False, f"sync failed: {e}", started, time.time())
            finally:
                self._state = "pairing" if self._pairing else "idle"
        if self._last.changed and self.on_changed:
            try:
                self.on_changed()
            except Exception:
                logger.exception("on_changed callback failed")
        return self._last

    async def _sync_locked(self) -> tuple[bool, int, int]:
        # No cursor: the documented full-snapshot bootstrap (cursor=0 answers 410).
        status, body = await self._authed_get("/api/v1/external/sync/pull")
        if status >= 400:
            raise CloudError(f"preset pull failed: {_describe(status, body)}")
        data = _json(body)
        records = data.get("upserts") if isinstance(data, dict) else data
        if not isinstance(records, list):
            raise CloudError("Orca Cloud preset pull answer has an unexpected shape; nothing changed")
        sess = self._load()
        acct_dir = self._account_dir(sess.get("account") or "account")
        return await asyncio.to_thread(self._write_snapshot, acct_dir, records)

    def _write_snapshot(self, acct_dir: str, records: list) -> tuple[bool, int, int]:
        wanted: dict[str, bytes] = {}
        skipped = 0
        for rec in records:
            conv = cloud_to_native(rec) if isinstance(rec, dict) else None
            if conv is None:
                skipped += 1
                continue
            kind, name, preset = conv
            fname = safe_filename(name)
            rel = os.path.join(kind, fname + ".json")
            if rel in wanted:  # two cloud presets whose names clash on disk
                rel = os.path.join(kind, f"{fname} ({str(rec.get('id', ''))[:8]}).json")
            wanted[rel] = (json.dumps(preset, indent=4, ensure_ascii=False) + "\n").encode("utf-8")
        changed = False
        for t in _PTYPES:
            os.makedirs(os.path.join(acct_dir, t), exist_ok=True)
        for rel, data in wanted.items():
            path = os.path.join(acct_dir, rel)
            try:
                with open(path, "rb") as f:
                    if f.read() == data:
                        continue
            except OSError:
                pass
            tmp = path + ".tmp"
            with open(tmp, "wb") as f:
                f.write(data)
            os.replace(tmp, path)
            changed = True
        for t in _PTYPES:
            d = os.path.join(acct_dir, t)
            for n in os.listdir(d):
                p = os.path.join(d, n)
                if os.path.join(t, n) not in wanted and os.path.isfile(p) and not os.path.islink(p):
                    os.remove(p)
                    changed = changed or n.endswith(".json")
        return changed, len(wanted), skipped

    # ------------------------------------------------------------------ sign out
    def _remove_account(self, account: str) -> None:
        d = self._account_dir(account)
        root = os.path.realpath(self.synced_user_dir)
        if os.path.isdir(d) and not os.path.islink(d) and os.path.realpath(d).startswith(root + os.sep):
            shutil.rmtree(d)

    async def sign_out(self) -> dict:
        await self.stop_login()
        async with self._lock:
            sess = self._load()
            if sess.get("account"):
                self._remove_account(sess["account"])
            try:
                os.remove(self._session_path)
            except FileNotFoundError:
                pass
            self.needs_signin = False
            self._last = None
        if self.on_changed:
            self.on_changed()
        return self.status()

    async def run_periodic(self, interval_s: float, initial_delay_s: float = 60.0,
                           sleep: Callable[[float], Awaitable[None]] = asyncio.sleep) -> None:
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
