import sys
import os
import shutil
import asyncio
import signal
import uuid
import glob
import time
import logging
import json
import zipfile
from collections import OrderedDict, deque
from contextlib import asynccontextmanager, contextmanager
from typing import Dict, List, Optional
from pydantic import BaseModel, Field
from fastapi import FastAPI, UploadFile, File, Form, BackgroundTasks, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse, FileResponse, StreamingResponse, JSONResponse, Response, RedirectResponse
from fastapi.middleware.cors import CORSMiddleware
from app.profile_catalog import ProfileCatalog
from app.orca_cloud import OrcaCloudSync
from app.orca_cloud_api import CloudError, OrcaCloudPairing
from app.project_config_builder import build_project_settings, embed_project_settings
from app import preview_3mf as _preview
from app import subset_3mf as _subset
from app.stl_to_3mf import stl_to_3mf as _stl_to_3mf, inject_stls_into_3mf as _inject_stls_into_3mf, strip_application_version as _strip_app_version

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("laminus")


def _form_default_true(value) -> bool:
    # Recent FastAPI coerces an omitted bool Form field -- even `Optional[str] = Form(None)`
    # and `bool = Form(True)` -- to False (HTML-checkbox semantics). True-default flags
    # therefore take `Optional[str] = Form(None)` and are parsed here; omitted means True.
    if value is None:
        return True
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() not in ("false", "0", "no", "off", "")


CONFIG_DIR = "/config"
USER_CONFIG_DIR = os.environ.get("USER_CONFIG_DIR", os.path.join(CONFIG_DIR, "user"))
# The datadir passed to the OrcaSlicer CLI itself (--datadir). Set by entrypoint.sh to
# a disposable scratch path, with only user/ and plugins/ symlinked back into the
# durable CONFIG_DIR — Orca also writes cache/ and log/ under whatever --datadir it's
# given, and neither belongs in a volume that gets backed up. Falls back to CONFIG_DIR
# so local (non-Docker, non-entrypoint.sh) dev keeps working.
ORCA_DATADIR = os.environ.get("ORCA_DATADIR", CONFIG_DIR)
DATA_DIR = "/data"
JOBS_DIR = "/tmp/jobs"
ARRANGE_DIR = "/tmp/arrange"

JOB_TTL = int(os.environ.get("JOB_TTL_SECONDS", "3600"))
JOB_SWEEP_INTERVAL = int(os.environ.get("JOB_SWEEP_INTERVAL_SECONDS", "300"))
MAX_CONCURRENT_JOBS = int(os.environ.get("MAX_CONCURRENT_JOBS", "4"))
THUMBNAIL_TIMEOUT = 120

SYSTEM_PROFILES_DIR = os.environ.get("SYSTEM_PROFILES_DIR", "/opt/orcaslicer/resources/profiles")
# entrypoint.sh writes the extracted AppImage's version to <install dir>/.version
ORCA_VERSION_FILE = os.environ.get("ORCA_VERSION_FILE", "/opt/orcaslicer/.version")
SLICE_TIMEOUT = int(os.environ.get("SLICE_TIMEOUT_SECONDS", "600"))
ARRANGE_TIMEOUT = int(os.environ.get("ARRANGE_TIMEOUT_SECONDS", "120"))
JOB_LOG_MAX_LINES = int(os.environ.get("JOB_LOG_MAX_LINES", "2000"))

# Orca Cloud preset sync. Two modes, both writing USER_CONFIG_DIR/orca-cloud/<account>/:
#   api (default): pair once with a code, then pull through Orca Cloud's external-app API
#                  (app/orca_cloud_api.py). No OrcaSlicer process runs.
#   gui:           run the installed OrcaSlicer GUI headless and let it sync
#                  (app/orca_cloud.py). Fallback if the external API goes away.
ORCA_CLOUD_MODE = os.environ.get("ORCA_CLOUD_MODE", "api").strip().lower()
if ORCA_CLOUD_MODE not in ("api", "gui"):
    logging.getLogger("laminus").warning("ORCA_CLOUD_MODE=%r is not api or gui; using api", ORCA_CLOUD_MODE)
    ORCA_CLOUD_MODE = "api"
ORCA_CLOUD_ENABLED = os.environ.get("ORCA_CLOUD_ENABLED", "1") not in ("0", "false", "no")
ORCA_CLOUD_DATADIR = os.environ.get("ORCA_CLOUD_DATADIR", os.path.join(CONFIG_DIR, "orca-cloud"))
def _env_minutes(name: str, default: int) -> int:
    raw = os.environ.get(name, str(default))
    try:
        return max(0, int(raw))
    except ValueError:
        logging.getLogger("laminus").warning("%s=%r is not a whole number of minutes; using %d", name, raw, default)
        return default


ORCA_CLOUD_SYNC_INTERVAL = _env_minutes("ORCA_CLOUD_SYNC_INTERVAL_MINUTES", 30) * 60
NOVNC_DIR = os.environ.get("NOVNC_DIR", "/usr/share/novnc")

catalog: Optional[ProfileCatalog] = None
_catalog_building: bool = False
_orcaslicer_version: Optional[str] = None
_catalog_task: Optional[asyncio.Task] = None
# Template cache: maps (machine_uuid, process_uuid, filament_uuids_key) → 3MF bytes
_template_cache: Dict[str, bytes] = {}


# Fix R6: lifespan context runs startup/shutdown logic and background eviction task
@asynccontextmanager
async def lifespan(app: FastAPI):
    global catalog, _catalog_building, _orcaslicer_version, _catalog_task
    for d in (CONFIG_DIR, DATA_DIR, JOBS_DIR, ARRANGE_DIR):
        os.makedirs(d, exist_ok=True)
    init_config_directories()
    _load_jobs_on_startup()
    _load_history_on_startup()
    try:
        proc = await asyncio.create_subprocess_exec(
            "orcaslicer", "--version",
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
        )
        try:
            stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=10)
        except (asyncio.TimeoutError, Exception):
            proc.kill()
            await proc.wait()
            raise
        lines = stdout.decode("utf-8", errors="replace").strip().splitlines()
        _orcaslicer_version = lines[0] if lines else None
    except Exception:
        _orcaslicer_version = None
    _catalog_building = True
    _catalog_task = asyncio.create_task(_build_catalog())
    sweep_task = asyncio.create_task(_evict_stale_jobs())
    cloud_task = None
    # No Orca Cloud layout at boot: /config/orca-cloud is created by the first sign-in, so an
    # install that never uses the feature gets nothing new on its durable volume.
    if ORCA_CLOUD_ENABLED and ORCA_CLOUD_SYNC_INTERVAL > 0:
        cloud_task = asyncio.create_task(orca_cloud.run_periodic(ORCA_CLOUD_SYNC_INTERVAL))
    try:
        yield
    finally:
        for task in (sweep_task, cloud_task):
            if task is None:
                continue
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        await orca_cloud.stop_login()


def _trigger_catalog_rebuild(force: bool = False) -> None:
    global _catalog_task, _catalog_building
    if not _catalog_building:
        _catalog_building = True
        _catalog_task = asyncio.create_task(_build_catalog(force=force))


async def _build_catalog(force: bool = False):
    """Verify inheritance across the profile tree and build the catalog dictionary.

    This is the eager pass: every profile's `inherits` chain is walked and validated and
    the display fields Themis lists are computed, so callers get the catalog without
    waiting on a scan. The fully-merged preset is deliberately *not* retained — see
    `ProfileCatalog.resolved()`, which materialises it lazily at slice time so an updated
    vendor base rolls through without any reflattening step.

    `force=True` skips the cache read so a manual rescan re-verifies even when nothing on
    disk appears to have changed.
    """
    global catalog, _catalog_building, _template_cache
    try:
        cache_key = await asyncio.to_thread(_catalog_cache_key)
        cached = None if force else await asyncio.to_thread(
            ProfileCatalog.load_from_cache, _CATALOG_CACHE_FILE, cache_key,
            SYSTEM_PROFILES_DIR, USER_CONFIG_DIR,
        )
        if cached is not None:
            catalog = cached
            logger.info("Profile catalog loaded from cache: %s", cached.counts)
            return
        cat = ProfileCatalog(system_dir=SYSTEM_PROFILES_DIR, user_dir=USER_CONFIG_DIR)
        await asyncio.to_thread(cat.build)
        catalog = cat
        _template_cache.clear()
        logger.info("Profile catalog ready: %s", cat.counts)
        await asyncio.to_thread(cat.save_to_cache, _CATALOG_CACHE_FILE, cache_key)
    except Exception:
        logger.exception("Catalog build failed")
    finally:
        _catalog_building = False


app = FastAPI(
    title="Laminus — OrcaSlicer Sidecar API",
    description=(
        "Headless 3D model slicing via OrcaSlicer CLI running inside a Docker container. "
        "Laminus is a sidecar service used by Themis; it is not intended to be called directly "
        "by end-users in normal operation.\n\n"
        "## Typical agent workflow\n\n"
        "1. **`GET /api/health`** — wait until `catalog_loaded: true` before making any other calls.\n"
        "2. **`GET /api/profiles`** — discover machine / process / filament UUIDs for your printer "
        "and material. Filter by `manufacturer`, `model`, and `nozzle` to narrow results.\n"
        "3. **`POST /api/slice/start`** — upload the model (`.3mf` or `.stl`) with the resolved "
        "UUIDs. The response contains a `job_id`.\n"
        "4. **`GET /api/slice/status/{job_id}`** — poll every 2–5 s until `status` is `completed` "
        "or `failed`.\n"
        "5. **`GET /api/slice/download/{job_id}`** — retrieve the GCode (or `.3mf` when "
        "`export_3mf` was requested). Downloading evicts the job immediately.\n\n"
        "Alternatively, use **`POST /api/slice/prepared`** when the 3MF already embeds print "
        "settings from a previous OrcaSlicer session — no profile resolution is needed.\n\n"
        "## Packing / arrangement\n\n"
        "Use **`POST /api/pack`** to distribute STL geometry across build plates before slicing. "
        "Three modes: supply a template `.3mf`, profile UUIDs (preferred — catalog-aware), or "
        "explicit bed dimensions. The packed `.3mf` is returned directly (synchronous, up to "
        "120 s).\n\n"
        "## Error conventions\n\n"
        "- **422** — caller-side validation failure (bad UUIDs, missing required fields, etc.).\n"
        "- **503** — Laminus is not yet ready; the catalog is still building. "
        "Retry after `GET /api/health` reports `catalog_loaded: true`.\n"
        "- **400 / 408 / 500** — OrcaSlicer-side failures; check server logs for details."
    ),
    version="0.10.2",
    lifespan=lifespan,
    openapi_tags=[
        {
            "name": "health",
            "description": (
                "Service readiness and version information. Always check `/api/health` first — "
                "profile and slice endpoints return **503** while `catalog_loading` is `true`."
            ),
        },
        {
            "name": "profiles",
            "description": (
                "Machine, process, and filament preset catalog derived from the OrcaSlicer "
                "AppImage's bundled profiles plus any user-uploaded profiles in `/config/user/`. "
                "Profiles are identified by stable UUIDs derived from their (manufacturer, model, "
                "nozzle) tuple (machine) or (source, rel_path) (process/filament), so UUIDs "
                "remain constant across catalog rebuilds as long as the profile files don't move."
            ),
        },
        {
            "name": "slice",
            "description": (
                "Asynchronous slice job lifecycle: **start → poll → download**. "
                "Jobs are kept in memory and evicted after download or after `JOB_TTL_SECONDS` "
                "(default 3600). A maximum of `MAX_CONCURRENT_JOBS` (default 4) jobs may slice "
                "simultaneously; additional requests receive **503** until a slot opens."
            ),
        },
        {
            "name": "arrange",
            "description": (
                "Synchronous plate arrangement and STL packing. No job tracking — responses "
                "block until OrcaSlicer finishes (up to `ARRANGE_TIMEOUT_SECONDS`, default 120). "
                "Use `POST /api/pack` to combine multiple STLs into a single multi-plate `.3mf`, "
                "and `POST /api/arrange` to re-pack an existing `.3mf`."
            ),
        },
        {
            "name": "jobs",
            "description": (
                "Job history across the lifetime of the container — every slice job ever "
                "created, including ones already evicted from the active `jobs` table. "
                "Backs the Web UI's status/history view."
            ),
        },
        {
            "name": "maintenance",
            "description": (
                "On-demand disk cleanup for temp files left behind by failed or interrupted "
                "slice/arrange/pack runs (e.g., after a container crash mid-request)."
            ),
        },
    ],
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


def _safe_filename(filename: Optional[str]) -> str:
    """Fix R1: guard against None; strip path components; reject control chars and semicolons."""
    # Fix R1: file.filename is Optional[str] in FastAPI — None when Content-Disposition omits filename
    if filename is None:
        raise ValueError("Uploaded file must include a filename.")
    name = os.path.basename(filename)
    if not name or name in (".", ".."):
        raise ValueError("Invalid filename.")
    # Fix R3: reject null bytes and newlines — both cause open() errors or log injection
    for bad in ("\x00", "\n", "\r"):
        if bad in name:
            raise ValueError("Filename contains disallowed control characters.")
    if ";" in name:
        raise ValueError(f"Filename must not contain semicolons: '{name}'")
    return name


class MergedConfigRequest(BaseModel):
    machine_uuid: str = Field(
        ...,
        description=(
            "Stable UUID of the machine (printer) profile. Obtain from `GET /api/profiles` "
            "or `GET /api/profiles/{uuid}`. Machine UUIDs are derived from the "
            "(manufacturer, model, nozzle) tuple and are stable across catalog rebuilds."
        ),
    )
    process_uuid: str = Field(
        ...,
        description=(
            "Stable UUID of the process (print quality) profile, e.g. `0.20mm Standard`. "
            "Must be compatible with the supplied machine — check `compatible_printers` "
            "in the profile detail."
        ),
    )
    filament_uuids: list[str] = Field(
        ...,
        min_length=1,
        description=(
            "List of filament profile UUIDs, one per extruder slot in slot order (slot 1 first). "
            "Must be compatible with the machine. Single-extruder printers need exactly one entry."
        ),
    )


def init_config_directories():
    default_dirs = [
        os.path.join(USER_CONFIG_DIR, "default", "machine"),
        os.path.join(USER_CONFIG_DIR, "default", "process"),
        os.path.join(USER_CONFIG_DIR, "default", "filament"),
    ]
    for d in default_dirs:
        try:
            os.makedirs(d, exist_ok=True)
        except OSError:
            continue  # read-only bind mount — directories already exist
        readme_path = os.path.join(d, "README.txt")
        if not os.path.exists(readme_path):
            folder_type = os.path.basename(d)
            try:
                with open(readme_path, "w") as f:
                    f.write(f"Drop your OrcaSlicer {folder_type} JSON profiles in this directory.\n")
                    f.write("They will automatically appear in the Web UI / API list of profiles.\n")
            except OSError:
                pass  # read-only bind mount


jobs: Dict[str, dict] = {}

# job_ids of in-flight /api/pack, /api/arrange, /api/slice/thumbnail requests. These
# are synchronous requests tracked in no other registry, so POST /api/cleanup (with
# min_age_seconds=0) would otherwise delete their scratch dirs / stable output copies
# mid-write. _scan_stale_temp excludes any ARRANGE_DIR entry whose name contains one
# of these ids, regardless of age.
_inflight_arrange_ids: set[str] = set()


@contextmanager
def _track_inflight_arrange(job_id: str):
    _inflight_arrange_ids.add(job_id)
    try:
        yield
    finally:
        _inflight_arrange_ids.discard(job_id)


_JOBS_FILE = os.path.join(DATA_DIR, "jobs.json")
# Deliberately NOT under DATA_DIR: this is a rebuildable cache (keyed by ORCA_VERSION +
# vendor bundle signature + user profile mtimes — see _catalog_cache_key), not durable
# state. Keeping it off the durable volume means DATA_DIR only ever holds jobs.json and
# job_history.json, both worth backing up in full.
_CATALOG_CACHE_FILE = "/tmp/laminus_catalog_cache.json"


def _vendor_bundle_signature() -> list[tuple]:
    """Signature of the system (vendor) profile tree.

    ORCA_VERSION alone is not sufficient: when SYSTEM_PROFILES_DIR is bind-mounted from
    a host OrcaSlicer install, Orca updates its vendor bundles independently of the
    application version, and a key that ignores them serves stale resolved presets
    indefinitely.

    Only the top-level `<Vendor>.json` bundle files are inspected, not the whole tree —
    OrcaSlicer ships vendor profiles as whole versioned bundles, and stat()-ing several
    thousand nested files is slow precisely where this matters most (a Docker bind mount
    on Windows/WSL2).
    """
    sig: list[tuple] = []
    if not os.path.isdir(SYSTEM_PROFILES_DIR):
        return sig
    try:
        names = os.listdir(SYSTEM_PROFILES_DIR)
    except OSError:
        return sig
    for fn in names:
        if not fn.endswith(".json"):
            continue
        p = os.path.join(SYSTEM_PROFILES_DIR, fn)
        try:
            st = os.stat(p)
        except OSError:
            continue
        version = ""
        try:
            with open(p, encoding="utf-8") as f:
                version = json.load(f).get("version", "")
        except (OSError, ValueError):
            pass
        sig.append((fn, version, st.st_mtime, st.st_size))
    sig.sort()
    return sig


def _catalog_cache_key() -> str:
    """Hash of ORCA_VERSION + the vendor bundle signature + sorted (relpath, mtime, size)
    for the user config dir. Any preset change on either side voids the cache, forcing a
    fresh inheritance verification and catalog rebuild."""
    import hashlib
    h = hashlib.md5(os.environ.get("ORCA_VERSION", "").encode())
    for entry in _vendor_bundle_signature():
        h.update(str(entry).encode())
    if os.path.isdir(USER_CONFIG_DIR):
        entries = []
        for root, _dirs, files in os.walk(USER_CONFIG_DIR):
            for fn in files:
                p = os.path.join(root, fn)
                try:
                    st = os.stat(p)
                    entries.append((os.path.relpath(p, USER_CONFIG_DIR), st.st_mtime, st.st_size))
                except OSError:
                    pass
        for entry in sorted(entries):
            h.update(str(entry).encode())
    return h.hexdigest()


def _save_jobs() -> None:
    """Persist serialisable job metadata to disk (best-effort)."""
    serialisable = {
        jid: {"id": jid, "status": j["status"], "error": j.get("error"), "created_at": j.get("_wall_created_at")}
        for jid, j in jobs.items()
    }
    try:
        tmp = _JOBS_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(serialisable, f)
        os.replace(tmp, _JOBS_FILE)
    except OSError:
        pass


def _load_jobs_on_startup() -> None:
    """Load persisted jobs; fail any that were in-progress when Laminus last stopped."""
    try:
        with open(_JOBS_FILE, encoding="utf-8") as f:
            saved = json.load(f)
    except (OSError, ValueError):
        return
    for jid, j in saved.items():
        if j.get("status") in ("pending", "slicing"):
            j["status"] = "failed"
            j["error"] = "Laminus restarted while job was in progress"
        # Restore as a minimal stub — no logger, no disk files (they're gone)
        jobs[jid] = {
            "id": jid,
            "status": j["status"],
            "error": j.get("error"),
            "sliced_file": None,
            "logger": None,
            "created_at": 0,
            "_wall_created_at": j.get("created_at"),
            "_stub": True,  # ponytail: stub jobs are status-only, download will 404
        }


# Fix R6: periodic sweep that removes jobs older than JOB_TTL and cleans their disk dirs
async def _evict_stale_jobs():
    while True:
        await asyncio.sleep(JOB_SWEEP_INTERVAL)
        try:
            cutoff = time.monotonic() - JOB_TTL
            stale = [jid for jid, j in list(jobs.items()) if j.get("created_at", 0) < cutoff]
            for jid in stale:
                j = jobs.pop(jid, None)
                if j:
                    job_dir = os.path.join(JOBS_DIR, jid)
                    await asyncio.to_thread(cleanup_directory, job_dir)
                    _history_upsert(jid, status=j.get("status"), error=j.get("error"), evicted=True, updated_at=time.time())
                    logger.info(f"Evicted stale job {jid}")
        except Exception:
            # A single bad sweep must never kill the loop — jobs/JOBS_DIR would then
            # grow unbounded for the rest of the process lifetime.
            logger.exception("Stale-job sweep iteration failed")


# --- Job history: a longer-lived record of every job, independent of the active `jobs` dict.
# Backs GET /api/jobs (status + history view in the Web UI). Entries persist across the job's
# eviction from `jobs` (download or TTL sweep) so the UI can still show what happened.
job_history: "OrderedDict[str, dict]" = OrderedDict()
_HISTORY_FILE = os.path.join(DATA_DIR, "job_history.json")
JOB_HISTORY_LIMIT = int(os.environ.get("JOB_HISTORY_LIMIT", "200"))


def _history_upsert(job_id: str, **fields) -> None:
    rec = job_history.get(job_id)
    if rec is None:
        rec = {"id": job_id}
        job_history[job_id] = rec
    rec.update(fields)
    job_history.move_to_end(job_id)
    while len(job_history) > JOB_HISTORY_LIMIT:
        job_history.popitem(last=False)
    _save_history()


def _save_history() -> None:
    """Persist job history to disk (best-effort)."""
    try:
        tmp = _HISTORY_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(list(job_history.values()), f)
        os.replace(tmp, _HISTORY_FILE)
    except OSError:
        pass


def _load_history_on_startup() -> None:
    try:
        with open(_HISTORY_FILE, encoding="utf-8") as f:
            saved = json.load(f)
    except (OSError, ValueError):
        return
    for rec in saved:
        jid = rec.get("id")
        if not jid:
            continue
        if rec.get("status") in ("pending", "slicing"):
            rec["status"] = "failed"
            rec["error"] = "Laminus restarted while job was in progress"
            rec["evicted"] = True
        job_history[jid] = rec


class JobLogger:
    def __init__(self, job_id: str, max_lines: int = JOB_LOG_MAX_LINES):
        self.job_id = job_id
        self._logs: deque[str] = deque(maxlen=max_lines)
        self._dropped = 0  # count of messages evicted off the front of _logs
        self._total = 0  # total messages ever logged, i.e. the next cursor value
        self._new_entry = asyncio.Event()
        self._done = False

    def log(self, message: str):
        msg = message.strip()
        if not msg:
            return
        if len(self._logs) == self._logs.maxlen:
            self._dropped += 1
        self._logs.append(msg)
        self._total += 1
        self._new_entry.set()
        if msg == "__COMPLETED__" or msg.startswith("__FAILED__"):
            self._done = True

    async def get_stream(self):
        cursor = 0
        warned_dropped = False
        while True:
            if cursor < self._dropped:
                if not warned_dropped:
                    yield f"data: __DROPPED__: {self._dropped} earlier line(s) omitted\n\n"
                    warned_dropped = True
                cursor = self._dropped
            while cursor < self._total:
                msg = self._logs[cursor - self._dropped]
                cursor += 1
                yield f"data: {msg}\n\n"
                if msg == "__COMPLETED__" or msg.startswith("__FAILED__"):
                    return
            if self._done:
                return
            self._new_entry.clear()
            await self._new_entry.wait()


@app.get("/", response_class=HTMLResponse, include_in_schema=False)
async def get_dashboard():
    template_path = os.path.join(os.path.dirname(__file__), "templates", "index.html")
    if not os.path.exists(template_path):
        raise HTTPException(status_code=404, detail="Frontend template index.html not found.")
    with open(template_path, "r", encoding="utf-8") as f:
        html_content = f.read()
    return HTMLResponse(content=html_content)


@app.get(
    "/api/profiles",
    tags=["profiles"],
    summary="List profiles in the catalog",
    description=(
        "Returns all machine, process, and filament presets known to this container.\n\n"
        "**Filtering:** supply all three of `manufacturer`, `model`, and `nozzle` together "
        "to receive only the matching machine preset plus all process and filament presets "
        "that declare that machine in their `compatible_printers` list. Supplying only one "
        "or two of the three parameters is a **422** error.\n\n"
        "**Refresh:** pass `refresh=true` to schedule a background catalog rebuild "
        "(e.g., after uploading new profiles via `POST /api/profiles/upload`). The response "
        "reflects the *current* catalog immediately; the new catalog is available after ~5 s. "
        "While rebuilding, `GET /api/health` will show `catalog_building: true`.\n\n"
        "**Response shape:**\n"
        "```json\n"
        "{\n"
        '  "machine":  [{ "uuid": "...", "name": "...", "manufacturer": "...", "model": "...", "nozzle": "..." }],\n'
        '  "process":  [{ "uuid": "...", "name": "...", "layer_height": 0.2, "compatible_printers": [...] }],\n'
        '  "filament": [{ "uuid": "...", "name": "...", "filament_type": "PLA", "filament_colour": "#FFFFFF", ... }]\n'
        "}\n"
        "```\n\n"
        "Returns **503** while the catalog is initialising on container start."
    ),
    responses={
        422: {"description": "Partial filter: supply all three of manufacturer/model/nozzle or none"},
        503: {"description": "Catalog not yet ready — retry after /api/health reports catalog_loaded: true"},
    },
)
async def get_profiles(
    manufacturer: Optional[str] = None,
    model: Optional[str] = None,
    nozzle: Optional[str] = None,
    refresh: bool = False,
):
    if refresh:
        _trigger_catalog_rebuild()
    if catalog is None:
        return JSONResponse(
            status_code=503,
            content={"status": "building_catalog", "detail": "Catalog not ready. Retry shortly."},
        )
    tuple_params = [p for p in (manufacturer, model, nozzle) if p is not None]
    if tuple_params and len(tuple_params) != 3:
        raise HTTPException(
            status_code=422,
            detail="Provide all three of manufacturer, model, and nozzle together, or none.",
        )
    return catalog.as_dict(manufacturer=manufacturer, model=model, nozzle=nozzle)


@app.post(
    "/api/profiles/merged-config",
    tags=["profiles"],
    summary="Get merged project_settings.config for a profile set",
    description=(
        "Resolves the full inheritance chains for the given machine, process, and filament "
        "UUIDs and returns the merged `project_settings.config` dict — exactly what would be "
        "embedded inside a `.3mf` before slicing.\n\n"
        "**Primary use cases:**\n"
        "- Inspect resolved print settings (temperatures, speeds, gcode) before committing to a "
        "slice job.\n"
        "- Allow Themis to diff embedded settings against a chosen preset to warn the user of "
        "overrides (`POST /api/v1/jobs/check-overrides`).\n"
        "- Verify that `layer_gcode` is populated (see OrcaSlicer -51 error) before slicing.\n\n"
        "The response is the raw merged dict with inheritance stripped — keys like `inherits`, "
        "`compatible_printers`, `is_custom_defined`, and `from` are removed. "
        "Multi-filament keys are returned as arrays (one value per slot).\n\n"
        "Returns **503** while the catalog is initialising."
    ),
    responses={
        422: {
            "description": (
                "UUID not found in catalog, wrong type (e.g. process UUID used where machine expected), "
                "or filament_uuids is empty"
            ),
        },
        503: {"description": "Catalog not yet ready — retry after /api/health reports catalog_loaded: true"},
    },
)
async def get_merged_config(body: MergedConfigRequest):
    if catalog is None:
        return JSONResponse(
            status_code=503,
            content={"status": "building_catalog", "detail": "Catalog not ready. Retry shortly."},
        )
    machine_entry = catalog.get_by_uuid(body.machine_uuid)
    if machine_entry is None or machine_entry.get("type") != "machine":
        raise HTTPException(status_code=422, detail=f"Machine UUID '{body.machine_uuid}' not found.")
    process_entry = catalog.get_by_uuid(body.process_uuid)
    if process_entry is None or process_entry.get("type") != "process":
        raise HTTPException(status_code=422, detail=f"Process UUID '{body.process_uuid}' not found.")
    if not body.filament_uuids:
        raise HTTPException(status_code=422, detail="filament_uuids must be a non-empty list.")
    filament_entries = []
    for fuid in body.filament_uuids:
        fe = catalog.get_by_uuid(fuid)
        if fe is None or fe.get("type") != "filament":
            raise HTTPException(status_code=422, detail=f"Filament UUID '{fuid}' not found.")
        filament_entries.append(fe)
    machine_resolved = catalog.resolved(machine_entry["uuid"])
    process_resolved = catalog.resolved(process_entry["uuid"])
    filament_resolved_list = [catalog.resolved(fe["uuid"]) for fe in filament_entries]
    config = await asyncio.to_thread(
        build_project_settings, machine_resolved, process_resolved, filament_resolved_list
    )
    return JSONResponse(content=config)


@app.get(
    "/api/profiles/broken",
    tags=["profiles"],
    summary="List profiles excluded from the catalog",
    description=(
        "Profiles dropped by the last catalog build, each with the reason. An unresolvable "
        "`inherits` parent here is the signal that an OrcaSlicer update renamed or removed a "
        "vendor base that a user profile was building on.\n\n"
        "Must be registered before `/api/profiles/{profile_uuid}` — Starlette matches path "
        "routes in registration order, and `{profile_uuid}` would otherwise swallow this path "
        "as a literal UUID lookup and always 404.\n\n"
        "Returns **503** while the catalog is still building."
    ),
    responses={503: {"description": "Catalog not yet ready"}},
)
async def get_broken_profiles():
    if catalog is None or not catalog.is_built:
        return JSONResponse(
            status_code=503,
            content={"status": "building_catalog", "detail": "Catalog not ready. Retry shortly."},
        )
    broken = catalog.broken
    return {"count": len(broken), "broken": broken}


# ---- neutral (model / nozzle-variant) profile API --------------------------------
# Answered purely from the catalog, so it works with the engine down: while the live
# catalog is still (re)building, a previously cached one is served with `stale: true`.

_stale_catalog: Optional[ProfileCatalog] = None


class NeutralModelQuery(BaseModel):
    manufacturer: str = Field(..., description="Printer manufacturer display name, e.g. 'Bambu Lab'.")
    model: str = Field(..., description="Printer model display name, e.g. 'P1S'.")
    model_key: Optional[str] = Field(None, description="Caller's own model key; matched alongside `model`.")


def _neutral_catalog() -> tuple[Optional[ProfileCatalog], bool]:
    """(catalog, stale). Falls back to the on-disk cache, whatever its key, when no live
    catalog exists yet; (None, False) when there is nothing to serve at all."""
    global _stale_catalog
    if catalog is not None:
        _stale_catalog = None
        return catalog, _catalog_building
    if _stale_catalog is None:
        _stale_catalog = ProfileCatalog.load_from_cache(
            _CATALOG_CACHE_FILE, None, SYSTEM_PROFILES_DIR, USER_CONFIG_DIR,
        )
    return (_stale_catalog, True) if _stale_catalog is not None else (None, False)


def _neutral_json(cat: ProfileCatalog, stale: bool, body: dict, status_code: int = 200) -> JSONResponse:
    version = cat.neutral.version
    payload = {"catalog_version": version, **body}
    if stale:
        payload["stale"] = True
    return JSONResponse(status_code=status_code, content=payload, headers={"X-Catalog-Version": version})


_NEUTRAL_RESPONSES = {503: {"description": "No catalog, live or cached: `{\"error\": \"catalog_unavailable\"}`"}}


def _catalog_unavailable() -> JSONResponse:
    return JSONResponse(status_code=503, content={"error": "catalog_unavailable"})


@app.post(
    "/api/profiles/machines/suggest",
    tags=["profiles"],
    summary="Suggest machine presets for a printer model",
    description=(
        "Candidate machine presets for (manufacturer, model), best first. Empty `candidates` "
        "(not 404) when nothing matches. `match_reason`: `exact_model`, `fuzzy_name`, "
        "`vendor_only` (same vendor, different model; low confidence, capped).\n\n"
        "Every response carries `catalog_version` (also as `X-Catalog-Version`); `stale: true` "
        "when served from a cached catalog while a fresh one is pending."
    ),
    responses=_NEUTRAL_RESPONSES,
)
async def suggest_machines(body: NeutralModelQuery):
    cat, stale = _neutral_catalog()
    if cat is None:
        return _catalog_unavailable()
    candidates = cat.neutral.suggest_machines(body.manufacturer, body.model, body.model_key)
    return _neutral_json(cat, stale, {"candidates": candidates})


@app.post(
    "/api/profiles/models/variants",
    tags=["profiles"],
    summary="List nozzle variants of a printer model",
    description=(
        "Machine presets that are nozzle variants of the best-matching model, ordered by "
        "diameter then flow. Exactly one has `is_default_guess` (0.4 standard if present, else "
        "the smallest standard variant). Empty `variants` when the model is unknown."
    ),
    responses=_NEUTRAL_RESPONSES,
)
async def model_variants(body: NeutralModelQuery):
    cat, stale = _neutral_catalog()
    if cat is None:
        return _catalog_unavailable()
    variants = cat.neutral.model_variants(body.manufacturer, body.model, body.model_key)
    return _neutral_json(cat, stale, {"variants": variants})


@app.get(
    "/api/profiles/machines/{machine_ref}/presets",
    tags=["profiles"],
    summary="Process/filament presets compatible with a machine",
    description=(
        "Presets whose resolved `compatible_printers` is empty or names this machine. "
        "`kind=process|filament` narrows; default both. `compatible_models` is omitted for "
        "universal presets. 404 `{\"error\": \"unknown_machine_ref\"}`, 422 `{\"error\": \"invalid_kind\"}`."
    ),
    responses={**_NEUTRAL_RESPONSES, 404: {"description": "unknown_machine_ref"}, 422: {"description": "invalid_kind"}},
)
async def machine_presets(machine_ref: str, kind: Optional[str] = None):
    cat, stale = _neutral_catalog()
    if cat is None:
        return _catalog_unavailable()
    if kind not in (None, "process", "filament"):
        return _neutral_json(cat, stale, {"error": "invalid_kind"}, 422)
    machine = cat.neutral.machine_by_ref.get(machine_ref)
    if machine is None:
        return _neutral_json(cat, stale, {"error": "unknown_machine_ref"}, 404)
    kinds = (kind,) if kind else ("process", "filament")
    return _neutral_json(cat, stale, {
        "machine_ref": machine_ref, "presets": cat.neutral.machine_presets(machine, kinds),
    })


@app.get(
    "/api/profiles/machines/{machine_ref}/supports",
    tags=["profiles"],
    summary="Can this machine ref (and bed) be sliced for?",
    description=(
        "Always 200. `supported` is false with `reason` `unknown_machine_ref` or `bed_mismatch` "
        "(`bed_x`/`bed_y` in mm, 1 mm tolerance; a machine with no declared bed size is never "
        "ruled out). `reason` is null when supported."
    ),
    responses=_NEUTRAL_RESPONSES,
)
async def machine_supports(machine_ref: str, bed_x: Optional[float] = None, bed_y: Optional[float] = None):
    cat, stale = _neutral_catalog()
    if cat is None:
        return _catalog_unavailable()
    supported, reason = cat.neutral.supports(machine_ref, bed_x, bed_y)
    return _neutral_json(cat, stale, {"machine_ref": machine_ref, "supported": supported, "reason": reason})


@app.get(
    "/api/profiles/{profile_uuid}",
    tags=["profiles"],
    summary="Get full detail for one profile",
    description=(
        "Returns all public fields for a single profile entry identified by its stable UUID. "
        "The `_resolved` (inheritance-flattened) dict is not included — use "
        "`POST /api/profiles/merged-config` for the fully merged config.\n\n"
        "**Fields by type:**\n\n"
        "*Machine:* `uuid`, `name`, `manufacturer`, `model`, `nozzle`, `nozzle_diameter`, "
        "`bed_size_x`, `bed_size_y`, `extruder_count`, `source`, `rel_path`\n\n"
        "*Process:* `uuid`, `name`, `layer_height`, `compatible_printers`, `source`, `rel_path`\n\n"
        "*Filament:* `uuid`, `name`, `display_name`, `filament_type`, `filament_colour`, "
        "`filament_vendor`, `filament_diameter`, `filament_density`, `nozzle_temperature`, "
        "`nozzle_temperature_range_low`, `nozzle_temperature_range_high`, `bed_temperature`, "
        "`bed_temperature_initial_layer`, `compatible_printers`, `source`, `rel_path`\n\n"
        "Returns **503** while the catalog is initialising."
    ),
    responses={
        404: {"description": "Profile UUID not found in catalog"},
        503: {"description": "Catalog not yet ready — retry after /api/health reports catalog_loaded: true"},
    },
)
async def get_profile_detail(profile_uuid: str):
    if catalog is None:
        return JSONResponse(
            status_code=503,
            content={"status": "building_catalog", "detail": "Catalog not ready. Retry shortly."},
        )
    entry = catalog.get_by_uuid(profile_uuid)
    if entry is None:
        raise HTTPException(status_code=404, detail=f"Profile UUID '{profile_uuid}' not found.")
    return catalog._public(entry)


async def _kill_process_group(process: asyncio.subprocess.Process) -> None:
    """Kill the whole process group spawned for *process*, not just the direct child.

    xvfb-run (from the `xvfb` apt package, see Dockerfile) is a /bin/sh wrapper -
    SIGKILL on it alone cannot be trapped, so Xvfb and the orcaslicer child are
    reparented to PID 1 and keep running. Requires the process to have been
    started with start_new_session=True.
    """
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError, AttributeError, OSError, TypeError):
        process.kill()
    await process.wait()


async def _stream_subprocess_output(process: asyncio.subprocess.Process, job_logger: JobLogger):
    while True:
        line = await process.stdout.readline()
        if not line:
            break
        job_logger.log(line.decode("utf-8", errors="replace"))


async def _strip_model_settings(src: str, dst: str) -> None:
    """Write dst as a copy of src with Metadata/model_settings.config removed."""
    import zipfile as _zf
    def _do_strip():
        with _zf.ZipFile(src, "r") as s:
            with _zf.ZipFile(dst, "w", compression=_zf.ZIP_DEFLATED) as d:
                for item in s.infolist():
                    if item.filename != "Metadata/model_settings.config":
                        d.writestr(item, s.read(item.filename))
    await asyncio.to_thread(_do_strip)


async def run_orcaslicer_task(
    job_id: str,
    input_file_path: str,
    output_dir: str,
    plate_id: int = 1,
    export_3mf: Optional[str] = None,
    geometry_only_retry: bool = True,
):
    job = jobs.get(job_id)
    if job is None:
        return
    job_logger = job["logger"]
    job["status"] = "slicing"
    _save_jobs()
    _history_upsert(job_id, status="slicing", updated_at=time.time())
    job_logger.log(f"Starting slice: {os.path.basename(input_file_path)}")

    async def _attempt(slice_input: str, label: str) -> bool:
        cmd = [
            "xvfb-run", "-a", "--server-args=-screen 0 1024x768x24",
            "orcaslicer", "--slice", str(plate_id),
            "--outputdir", output_dir, "--arrange", "1",
        ]
        if export_3mf:
            cmd.extend(["--export-3mf", export_3mf])
        cmd.append(slice_input)
        job_logger.log(f"{label}: {' '.join(cmd)}")
        try:
            process = await asyncio.create_subprocess_exec(
                *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
                start_new_session=True,
            )
            try:
                await asyncio.wait_for(_stream_subprocess_output(process, job_logger), timeout=SLICE_TIMEOUT)
            except asyncio.TimeoutError:
                await _kill_process_group(process)
                job_logger.log(f"ERROR: Timed out after {SLICE_TIMEOUT}s")
                return False
            else:
                await process.wait()
                return process.returncode == 0
        except Exception as exc:
            job_logger.log(f"SYSTEM ERROR: {exc}")
            logger.exception("Subprocess error in job %s", job_id)
            return False

    # OrcaSlicer 2.3.2 on Linux segfaults when the 3MF's Application metadata
    # contains a version string (e.g. "BambuStudio-2.3.2"). Strip it first.
    if input_file_path.lower().endswith(".3mf"):
        fixed_path = input_file_path[:-4] + "_fixed.3mf"
        try:
            await asyncio.to_thread(_strip_app_version, input_file_path, fixed_path)
            input_file_path = fixed_path
        except Exception as exc:
            job_logger.log(f"WARNING: could not strip Application version: {exc}")

    success = await _attempt(input_file_path, "Attempt 1")

    if not success and geometry_only_retry:
        job_logger.log("Attempt 1 failed - retrying with model_settings stripped")
        base, ext = os.path.splitext(input_file_path)
        geo_path = base + "_geo" + ext
        try:
            await _strip_model_settings(input_file_path, geo_path)
            success = await _attempt(geo_path, "Attempt 2 (geometry-only)")
        except Exception as exc:
            job_logger.log(f"ERROR stripping model_settings: {exc}")

    if success:
        if export_3mf:
            target = os.path.join(output_dir, export_3mf)
            found = target if os.path.exists(target) else None
        else:
            gcodes = sorted(glob.glob(os.path.join(output_dir, "*.gcode")))
            found = gcodes[0] if gcodes else None

        if found:
            job["status"] = "completed"
            job["sliced_file"] = found
            _save_jobs()
            _history_upsert(job_id, status="completed", sliced_file=os.path.basename(found),
                             error=None, updated_at=time.time())
            job_logger.log(f"Output: {os.path.basename(found)}")
            job_logger.log("__COMPLETED__")
        else:
            job["status"] = "failed"
            job["error"] = "OrcaSlicer succeeded but no output file found."
            _save_jobs()
            _history_upsert(job_id, status="failed", error=job["error"], updated_at=time.time())
            job_logger.log("ERROR: No output file found.")
            job_logger.log("__FAILED__: Missing output file")
    else:
        reason = _orca_result_error(output_dir)
        job["status"] = "failed"
        job["error"] = f"OrcaSlicer: {reason}" if reason else "OrcaSlicer slice process failed. See logs."
        _save_jobs()
        _history_upsert(job_id, status="failed", error=job["error"], updated_at=time.time())
        if reason:
            job_logger.log(f"ERROR: {reason}")
        job_logger.log("__FAILED__: OrcaSlicer returned non-zero" + (f": {reason}" if reason else ""))


def _orca_result_error(output_dir: str) -> Optional[str]:
    """OrcaSlicer's CLI explains a refused slice (e.g. "Plate 1: Cool Plate does not support
    filament 1") only in <outputdir>/result.json, not on stdout."""
    try:
        with open(os.path.join(output_dir, "result.json"), encoding="utf-8") as f:
            msg = json.load(f).get("error_string")
    except (OSError, ValueError, AttributeError):
        return None
    return msg.strip()[:500] if isinstance(msg, str) and msg.strip() else None


@app.post(
    "/api/slice/start",
    tags=["slice"],
    summary="Start a slice job (UUID-based profile resolution)",
    description=(
        "Upload a `.3mf` or `.stl` and specify print settings by profile UUID. "
        "The API resolves each profile's full inheritance chain, merges machine + process + "
        "filament into a `project_settings.config`, embeds it into the 3MF, then launches "
        "OrcaSlicer in the background and returns a `job_id` immediately.\n\n"
        "**Machine identification (mutually exclusive):**\n"
        "- `machine_uuid` — preferred; stable across catalog rebuilds.\n"
        "- `manufacturer` + `model` + `nozzle` — tuple lookup; useful when the UUID is unknown.\n\n"
        "**Key parameters:**\n"
        "- `filament_uuids` — JSON array string, e.g. `'[\"uuid1\"]'`; one entry per extruder "
        "slot in slot order. Single-extruder printers need exactly one entry.\n"
        "- `plate` — 1-based plate number to slice. Use `1` for single-plate models.\n"
        "- `export_3mf` — optional output filename. When set, OrcaSlicer embeds the GCode "
        "inside a `.3mf` instead of writing a standalone `.gcode` file. The download endpoint "
        "returns the `.3mf` in this case.\n"
        "- `geometry_only_retry` — when `true` (default), if the first slice attempt fails "
        "OrcaSlicer retries with `Metadata/model_settings.config` stripped from the 3MF. "
        "This resolves failures caused by stale extruder-slot assignments baked into models "
        "exported from OrcaSlicer.\n"
        "- `extra_config` — optional JSON object merged into the resolved "
        "`project_settings.config` after profile resolution. Use to override individual "
        "settings, e.g. `{\"curr_bed_type\": \"Cool Plate\"}` or "
        "`{\"layer_height\": \"0.12\"}`.\n\n"
        "**STL files** are automatically converted to a minimal 3MF before slicing.\n\n"
        "**Concurrency:** at most `MAX_CONCURRENT_JOBS` (default 4) jobs may be slicing "
        "simultaneously. When the limit is reached the request returns **503** — retry later.\n\n"
        "**Job lifecycle after creation:**\n"
        "```\n"
        "pending → slicing → completed  (download available)\n"
        "                  ↘ failed     (check error field in status response)\n"
        "```\n"
        "Poll `GET /api/slice/status/{job_id}` every 2–5 s, then download via "
        "`GET /api/slice/download/{job_id}` when complete."
    ),
    responses={
        400: {"description": "Bad filename (null bytes, semicolons, or missing Content-Disposition filename)"},
        422: {
            "description": (
                "Validation failure: plate < 1, filament_uuids is not a valid JSON array, "
                "machine/process/filament UUID not found in catalog, profile not compatible "
                "with the selected machine, or extra_config is not a JSON object"
            ),
        },
        503: {
            "description": (
                "Profile catalog not yet ready (retry after catalog_loaded: true), "
                "or too many concurrent slice jobs (retry when a slot opens)"
            ),
        },
    },
)
async def start_slice(
    background_tasks: BackgroundTasks,
    file: UploadFile = File(...),
    machine_uuid: Optional[str] = Form(None),
    manufacturer: Optional[str] = Form(None),
    model: Optional[str] = Form(None),
    nozzle: Optional[str] = Form(None),
    process_uuid: str = Form(...),
    filament_uuids: str = Form(..., description='JSON array, e.g. ["uuid1"]'),
    plate: int = Form(...),
    export_3mf: Optional[str] = Form(None),
    geometry_only_retry: Optional[str] = Form(None),
    extra_config: Optional[str] = Form(None, description='JSON object merged into project settings after resolution'),
):
    geometry_only_retry = _form_default_true(geometry_only_retry)
    if catalog is None:
        raise HTTPException(status_code=503, detail="Profile catalog not yet ready.")

    # Count "pending" too: a job stays "pending" until its background task (which
    # Starlette only runs after the response is sent) flips it to "slicing", so a
    # burst of concurrent requests would otherwise all see active_count == 0.
    active_count = sum(1 for j in jobs.values() if j["status"] in ("pending", "slicing"))
    if active_count >= MAX_CONCURRENT_JOBS:
        raise HTTPException(status_code=503, detail=f"Too many active jobs ({active_count}/{MAX_CONCURRENT_JOBS}). Retry later.")

    try:
        fil_uuid_list: list[str] = json.loads(filament_uuids)
        if not isinstance(fil_uuid_list, list) or not fil_uuid_list:
            raise ValueError
    except (ValueError, TypeError):
        raise HTTPException(status_code=422, detail="filament_uuids must be a non-empty JSON array.")

    if plate < 1:
        raise HTTPException(status_code=422, detail="plate must be >= 1.")

    if export_3mf:
        try:
            export_3mf = _safe_filename(export_3mf)
        except ValueError as e:
            raise HTTPException(status_code=422, detail=str(e))
        if not export_3mf.lower().endswith(".3mf"):
            raise HTTPException(status_code=422, detail="export_3mf must end with .3mf")

    # Machine lookup: prefer stable UUID, fall back to (manufacturer, model, nozzle) tuple.
    if machine_uuid:
        machine_entry = catalog.get_by_uuid(machine_uuid)
        if machine_entry is None or machine_entry.get("type") != "machine":
            raise HTTPException(status_code=422, detail=f"Machine UUID '{machine_uuid}' not found in catalog.")
    elif all(x is not None for x in (manufacturer, model, nozzle)):
        machine_entry = catalog.get_machine(manufacturer, model, nozzle)
        if machine_entry is None:
            raise HTTPException(
                status_code=422,
                detail=f"No machine profile found for manufacturer='{manufacturer}' model='{model}' nozzle='{nozzle}'.",
            )
    else:
        raise HTTPException(
            status_code=422,
            detail="Provide machine_uuid OR all three of manufacturer, model, and nozzle.",
        )

    process_entry = catalog.get_by_uuid(process_uuid)
    if process_entry is None or process_entry.get("type") != "process":
        raise HTTPException(status_code=422, detail=f"Process UUID '{process_uuid}' not found.")

    filament_entries = []
    for fuid in fil_uuid_list:
        fe = catalog.get_by_uuid(fuid)
        if fe is None or fe.get("type") != "filament":
            raise HTTPException(status_code=422, detail=f"Filament UUID '{fuid}' not found.")
        filament_entries.append(fe)

    machine_name = machine_entry["name"]
    compat = process_entry.get("compatible_printers", [])
    if compat and machine_name not in compat:
        raise HTTPException(
            status_code=422,
            detail=f"Process '{process_entry['name']}' is not compatible with '{machine_name}'.",
        )

    try:
        safe_name = _safe_filename(file.filename)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

    job_id = str(uuid.uuid4())
    job_dir = os.path.join(JOBS_DIR, job_id)
    input_dir = os.path.join(job_dir, "input")
    output_dir = os.path.join(job_dir, "output")
    os.makedirs(input_dir, exist_ok=True)
    os.makedirs(output_dir, exist_ok=True)

    raw_path = os.path.join(input_dir, safe_name)
    with open(raw_path, "wb") as buf:
        await asyncio.to_thread(shutil.copyfileobj, file.file, buf)

    if safe_name.lower().endswith(".stl"):
        base_3mf = os.path.join(input_dir, os.path.splitext(safe_name)[0] + ".3mf")
        try:
            await asyncio.to_thread(_stl_to_3mf, raw_path, base_3mf)
        except Exception as e:
            raise HTTPException(status_code=422, detail=f"Could not parse uploaded STL: {e}")
    else:
        base_3mf = raw_path

    machine_resolved = catalog.resolved(machine_entry["uuid"])
    process_resolved = catalog.resolved(process_entry["uuid"])
    filament_resolved_list = [catalog.resolved(fe["uuid"]) for fe in filament_entries]

    project_cfg = await asyncio.to_thread(
        build_project_settings, machine_resolved, process_resolved, filament_resolved_list
    )
    if extra_config:
        try:
            overrides = json.loads(extra_config)
            if not isinstance(overrides, dict):
                raise ValueError
            project_cfg.update(overrides)
        except (ValueError, TypeError):
            raise HTTPException(status_code=422, detail="extra_config must be a JSON object.")
    prepared_3mf = os.path.join(input_dir, "prepared.3mf")
    try:
        await asyncio.to_thread(embed_project_settings, base_3mf, project_cfg, prepared_3mf)
    except Exception as e:
        raise HTTPException(status_code=422, detail=f"Uploaded file is not a valid 3MF archive: {e}")

    job_logger = JobLogger(job_id)
    _wall_now = time.time()
    output_format = "gcode_3mf" if export_3mf else "gcode"
    jobs[job_id] = {
        "id": job_id, "status": "pending",
        "input_file": prepared_3mf, "output_dir": output_dir,
        "sliced_file": None, "output_format": output_format,
        "error": None, "logger": job_logger, "created_at": time.monotonic(),
        "_wall_created_at": _wall_now,
    }
    _save_jobs()
    _history_upsert(job_id, filename=safe_name, status="pending", output_format=output_format,
                     sliced_file=None, error=None, evicted=False,
                     created_at=_wall_now, updated_at=_wall_now, source="slice/start")
    background_tasks.add_task(
        run_orcaslicer_task,
        job_id=job_id, input_file_path=prepared_3mf, output_dir=output_dir,
        plate_id=plate, export_3mf=export_3mf, geometry_only_retry=geometry_only_retry,
    )
    return {"job_id": job_id, "status": "pending", "message": "Slicing job started."}


@app.post(
    "/api/slice/prepared",
    tags=["slice"],
    summary="Slice a pre-configured 3MF (no profile resolution)",
    description=(
        "Accepts a `.3mf` that already contains `Metadata/project_settings.config` "
        "(e.g., exported from OrcaSlicer desktop or produced by `POST /api/slice/start` "
        "with `export_3mf` set). No catalog lookup or profile merging is performed — "
        "OrcaSlicer uses the embedded settings verbatim.\n\n"
        "Use this endpoint when you already have a fully-configured 3MF and want to avoid "
        "the overhead of profile resolution. Typical callers: Themis queue engine dispatching "
        "pre-packed project 3MFs, or debugging with a known-good 3MF from the desktop app.\n\n"
        "**Geometry-only retry** works the same as in `POST /api/slice/start`: when "
        "`geometry_only_retry=true` (default) and the first slice fails, the API retries "
        "with `Metadata/model_settings.config` stripped from the 3MF.\n\n"
        "**`export_3mf`:** when set, OrcaSlicer embeds the sliced GCode into a `.3mf` and "
        "the download endpoint returns that file instead of a standalone `.gcode`.\n\n"
        "The response and job lifecycle are identical to `POST /api/slice/start`."
    ),
    responses={
        400: {"description": "Bad filename (null bytes, semicolons, or missing Content-Disposition filename)"},
        422: {"description": "File is not a .3mf, or plate < 1"},
        503: {
            "description": (
                "Too many concurrent slice jobs — retry when a slot opens "
                "(check active_jobs in GET /api/health)"
            ),
        },
    },
)
async def slice_prepared(
    background_tasks: BackgroundTasks,
    file: UploadFile = File(...),
    plate: int = Form(...),
    export_3mf: Optional[str] = Form(None),
    geometry_only_retry: Optional[str] = Form(None),
):
    geometry_only_retry = _form_default_true(geometry_only_retry)
    if plate < 1:
        raise HTTPException(status_code=422, detail="plate must be >= 1.")

    if export_3mf:
        try:
            export_3mf = _safe_filename(export_3mf)
        except ValueError as e:
            raise HTTPException(status_code=422, detail=str(e))
        if not export_3mf.lower().endswith(".3mf"):
            raise HTTPException(status_code=422, detail="export_3mf must end with .3mf")

    # Count "pending" too: a job stays "pending" until its background task (which
    # Starlette only runs after the response is sent) flips it to "slicing", so a
    # burst of concurrent requests would otherwise all see active_count == 0.
    active_count = sum(1 for j in jobs.values() if j["status"] in ("pending", "slicing"))
    if active_count >= MAX_CONCURRENT_JOBS:
        raise HTTPException(status_code=503, detail=f"Too many active jobs ({active_count}/{MAX_CONCURRENT_JOBS}). Retry later.")

    try:
        safe_name = _safe_filename(file.filename)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    if not safe_name.lower().endswith(".3mf"):
        raise HTTPException(status_code=422, detail="Only .3mf files accepted here.")

    job_id = str(uuid.uuid4())
    job_dir = os.path.join(JOBS_DIR, job_id)
    input_dir = os.path.join(job_dir, "input")
    output_dir = os.path.join(job_dir, "output")
    os.makedirs(input_dir, exist_ok=True)
    os.makedirs(output_dir, exist_ok=True)

    input_path = os.path.join(input_dir, safe_name)
    with open(input_path, "wb") as buf:
        await asyncio.to_thread(shutil.copyfileobj, file.file, buf)

    job_logger = JobLogger(job_id)
    _wall_now = time.time()
    output_format = "gcode_3mf" if export_3mf else "gcode"
    jobs[job_id] = {
        "id": job_id, "status": "pending",
        "input_file": input_path, "output_dir": output_dir,
        "sliced_file": None, "output_format": output_format,
        "error": None, "logger": job_logger, "created_at": time.monotonic(),
        "_wall_created_at": _wall_now,
    }
    _save_jobs()
    _history_upsert(job_id, filename=safe_name, status="pending", output_format=output_format,
                     sliced_file=None, error=None, evicted=False,
                     created_at=_wall_now, updated_at=_wall_now, source="slice/prepared")
    background_tasks.add_task(
        run_orcaslicer_task,
        job_id=job_id, input_file_path=input_path, output_dir=output_dir,
        plate_id=plate, export_3mf=export_3mf, geometry_only_retry=geometry_only_retry,
    )
    return {"job_id": job_id, "status": "pending", "message": "Slice job started."}


@app.post(
    "/api/slice/thumbnail",
    tags=["slice"],
    summary="Render a plate thumbnail PNG (synchronous)",
    description=(
        "Runs OrcaSlicer with `--arrange 0 --export-3mf` to render a plate thumbnail PNG "
        "without disturbing the model's geometry or generating GCode. Returns the PNG bytes "
        "directly with `Content-Type: image/png`.\n\n"
        "**Blocking:** waits up to 120 seconds for OrcaSlicer to finish. No job tracking — "
        "this is fire-and-forget from the caller's perspective.\n\n"
        "The endpoint accepts only `.3mf` files. The 3MF must embed a valid plate (the "
        "requested `plate` number must exist in the model). OrcaSlicer writes the PNG to "
        "`Metadata/plate_{N}.png` inside the output 3MF; the endpoint extracts and returns "
        "that PNG, cleaning up all temporary files afterwards.\n\n"
        "All error conditions (OrcaSlicer failure, timeout, missing PNG output) return "
        "**422** with a JSON detail object `{\"error\": \"...\"}` describing the cause."
    ),
    responses={
        422: {
            "description": (
                "OrcaSlicer returned non-zero, no PNG found in output, "
                "plate < 1, bad filename, or non-.3mf file uploaded. "
                "Also returned on timeout (the OrcaSlicer process is killed)."
            ),
        },
    },
)
async def slice_thumbnail(
    background_tasks: BackgroundTasks,
    file: UploadFile = File(...),
    plate: int = Form(...),
):
    if plate < 1:
        raise HTTPException(status_code=422, detail={"error": "plate must be >= 1."})
    try:
        safe_name = _safe_filename(file.filename)
    except ValueError as e:
        raise HTTPException(status_code=422, detail={"error": str(e)})
    if not safe_name.lower().endswith(".3mf"):
        raise HTTPException(status_code=422, detail={"error": "Only .3mf files accepted."})

    job_id = str(uuid.uuid4())
    with _track_inflight_arrange(job_id):
        job_dir = os.path.join(ARRANGE_DIR, f"thumb_{job_id}")
        input_dir = os.path.join(job_dir, "input")
        output_dir = os.path.join(job_dir, "output")
        os.makedirs(input_dir, exist_ok=True)
        os.makedirs(output_dir, exist_ok=True)

        in_file = os.path.join(input_dir, safe_name)
        out_3mf = os.path.join(output_dir, "thumb.3mf")

        with open(in_file, "wb") as buf:
            await asyncio.to_thread(shutil.copyfileobj, file.file, buf)

        cmd = [
            "xvfb-run", "-a", "--server-args=-screen 0 1024x768x24",
            "orcaslicer", "--slice", str(plate), "--arrange", "0",
            "--export-3mf", out_3mf, in_file,
        ]

        try:
            process = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
                start_new_session=True,
            )
            try:
                stdout, _ = await asyncio.wait_for(process.communicate(), timeout=THUMBNAIL_TIMEOUT)
            except asyncio.TimeoutError:
                await _kill_process_group(process)
                background_tasks.add_task(cleanup_directory, job_dir)
                raise HTTPException(status_code=422, detail={"error": f"Timed out after {THUMBNAIL_TIMEOUT}s"})

            if process.returncode != 0 or not os.path.exists(out_3mf):
                log_text = stdout.decode("utf-8", errors="replace") if stdout else ""
                logger.error("Thumbnail failed. Exit %s. Log: %s", process.returncode, log_text)
                background_tasks.add_task(cleanup_directory, job_dir)
                raise HTTPException(status_code=422, detail={"error": f"OrcaSlicer exited {process.returncode}"})

            def _extract_png(archive: str, plate_idx: int) -> Optional[bytes]:
                import zipfile as _zf
                with _zf.ZipFile(archive, "r") as zf:
                    names = zf.namelist()
                    for candidate in (f"Metadata/plate_{plate_idx}.png", "Metadata/plate_1.png"):
                        if candidate in names:
                            return zf.read(candidate)
                return None

            png_bytes = await asyncio.to_thread(_extract_png, out_3mf, plate)
            background_tasks.add_task(cleanup_directory, job_dir)

            if png_bytes is None:
                raise HTTPException(status_code=422, detail={"error": "No plate PNG found in OrcaSlicer output"})

            return Response(content=png_bytes, media_type="image/png")

        except HTTPException:
            raise
        except Exception as exc:
            background_tasks.add_task(cleanup_directory, job_dir)
            logger.exception("Thumbnail error")
            raise HTTPException(status_code=422, detail={"error": str(exc)})


@app.get(
    "/api/slice/status/{job_id}",
    tags=["slice"],
    summary="Poll slice job status",
    description=(
        "Returns the current status of a slice job. Poll every 2–5 seconds until `status` "
        "is `completed` or `failed`.\n\n"
        "**Response fields:**\n"
        "- `job_id` — echoed back for correlation\n"
        "- `status` — one of `pending`, `slicing`, `completed`, `failed`\n"
        "- `output_format` — `gcode` (default) or `gcode_3mf` (when `export_3mf` was set)\n"
        "- `sliced_file` — basename of the output file when `completed`, otherwise `null`\n"
        "- `error` — human-readable error message when `failed`, otherwise `null`\n\n"
        "**Job lifecycle:** `pending` → `slicing` → `completed` or `failed`\n\n"
        "Jobs are kept for `JOB_TTL_SECONDS` (default 3600) or until downloaded. "
        "A **404** on a previously-valid `job_id` means the job has already been evicted "
        "— either downloaded or timed out."
    ),
    responses={
        404: {"description": "Job not found — never existed, already downloaded, or evicted after TTL"},
    },
)
async def get_job_status(job_id: str):
    if job_id not in jobs:
        raise HTTPException(status_code=404, detail="Job not found.")
    job = jobs[job_id]
    return {
        "job_id": job["id"],
        "status": job["status"],
        "output_format": job.get("output_format", "gcode"),
        "sliced_file": os.path.basename(job["sliced_file"]) if job["sliced_file"] else None,
        "error": job["error"],
    }


@app.get(
    "/api/slice/logs/{job_id}",
    tags=["slice"],
    summary="Stream slice job logs (Server-Sent Events)",
    description=(
        "Returns a Server-Sent Events stream of OrcaSlicer stdout/stderr lines, "
        "emitted in real time as the slicer runs.\n\n"
        "**Event format:** `data: <log line>\\r\\n\\r\\n`\n\n"
        "**Terminal events (stream ends after these):**\n"
        "- `data: __COMPLETED__` — job finished successfully\n"
        "- `data: __FAILED__: <reason>` — job failed; `<reason>` is a short label\n\n"
        "**Usage notes:**\n"
        "- The stream replays all buffered log lines immediately on connect, so connecting "
        "after the job has already completed still delivers the full log history.\n"
        "- Most callers can skip this and poll `GET /api/slice/status` instead — logs are "
        "primarily useful for debugging slice failures.\n"
        "- If the job is evicted before you connect, the endpoint returns **404**."
    ),
    response_class=StreamingResponse,
    responses={
        404: {"description": "Job not found — never existed, already downloaded, or evicted after TTL"},
    },
)
async def get_job_logs(job_id: str):
    if job_id not in jobs:
        raise HTTPException(status_code=404, detail="Job not found.")
    job = jobs[job_id]
    if job.get("logger") is None:
        # Restored from disk after a restart (_load_jobs_on_startup): the in-memory
        # JobLogger is gone, so there's no log history left to stream.
        raise HTTPException(status_code=404, detail="Job data was lost when Laminus restarted.")
    return StreamingResponse(job["logger"].get_stream(), media_type="text/event-stream")


@app.get(
    "/api/slice/download/{job_id}",
    tags=["slice"],
    summary="Download sliced output file",
    description=(
        "Returns the sliced output as `application/octet-stream`. The file extension "
        "indicates the format:\n"
        "- `.gcode` — standalone GCode file (default)\n"
        "- `.3mf` — GCode embedded inside a 3MF (when `export_3mf` was set during job creation)\n\n"
        "**⚠️ One-time download:** downloading evicts the job immediately — the in-memory "
        "record and all temporary files on disk are deleted. There is no second download. "
        "Only call this once you have confirmed `status == 'completed'`.\n\n"
        "Returns **400** if the job exists but is not yet complete (wrong status). "
        "Returns **404** if the job does not exist (never created, already downloaded, or evicted)."
    ),
    responses={
        400: {"description": "Job exists but is not yet complete — check status first"},
        404: {
            "description": (
                "Job not found (never existed, already downloaded, or evicted after TTL), "
                "or job is complete but the output file is missing from disk"
            ),
        },
    },
)
async def download_sliced_file(job_id: str, background_tasks: BackgroundTasks):
    if job_id not in jobs:
        raise HTTPException(status_code=404, detail="Job not found.")
    job = jobs[job_id]
    if job.get("_stub"):
        # Restored from disk after a restart: the sliced_file (if any) is gone along
        # with the rest of the job's working directory. Report it as gone, not as
        # "not complete" (which is misleading for a job whose status is "completed").
        raise HTTPException(status_code=404, detail="Job data was lost when Laminus restarted.")
    if job["status"] != "completed" or not job["sliced_file"]:
        raise HTTPException(status_code=400, detail=f"Slicing job is not complete. Current status: {job['status']}")
    file_path = job["sliced_file"]
    if not os.path.exists(file_path):
        raise HTTPException(status_code=404, detail="Sliced file was not found on disk.")
    filename = os.path.basename(file_path)
    # Fix R6: evict job from dict and clean up disk after download
    background_tasks.add_task(_evict_job, job_id)
    return FileResponse(path=file_path, filename=filename, media_type="application/octet-stream")


def _evict_job(job_id: str):
    """Remove a job from the in-memory dict and clean its working directory."""
    j = jobs.pop(job_id, None)
    if j:
        cleanup_directory(os.path.join(JOBS_DIR, job_id))
        _history_upsert(job_id, evicted=True, updated_at=time.time())


def cleanup_directory(path: str):
    try:
        if os.path.exists(path):
            shutil.rmtree(path)
            logger.info(f"Cleaned up temp folder: {path}")
    except OSError:
        logger.warning(f"Failed to clean up temp folder: {path}", exc_info=True)


def cleanup_file(path: str):
    try:
        os.remove(path)
    except OSError:
        pass


def _build_bed_template_bytes(printable_area: list, printable_height: float) -> bytes:
    """Minimal 3MF carrying only bed dimensions for use as a pack template.

    Only printable_area and printable_height are embedded; a full project config
    would trigger OrcaSlicer's machine lookup and override the bed size.
    """
    import io, zipfile as _zf
    ct = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="model" ContentType="application/vnd.ms-package.3dmanufacturing-3dmodel+xml"/>'
        '</Types>'
    )
    rels = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Target="/3D/3dmodel.model" Id="rel0"'
        ' Type="http://schemas.microsoft.com/3dmanufacturing/2013/01/3dmodel"/>'
        '</Relationships>'
    )
    buf = io.BytesIO()
    with _zf.ZipFile(buf, "w", compression=_zf.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", ct)
        zf.writestr("_rels/.rels", rels)
        zf.writestr("Metadata/project_settings.config",
                    json.dumps({"printable_area": printable_area,
                                "printable_height": printable_height}, ensure_ascii=False))
    return buf.getvalue()


@app.post(
    "/api/pack",
    tags=["arrange"],
    summary="Pack N STLs onto as many plates as needed (synchronous)",
    description=(
        "Distributes STL geometry across build plates via OrcaSlicer `--arrange 1 --orient 1`. "
        "Returns the resulting multi-plate `.3mf` directly as `application/octet-stream`. "
        "**Blocks for up to 120 seconds.**\n\n"
        "## Bed / settings source (mutually exclusive — supply exactly one)\n\n"
        "**1. Template file** (`template` field)\n"
        "Upload a `.3mf` whose `Metadata/project_settings.config` carries the printer and "
        "bed configuration. OrcaSlicer reads bed dimensions and settings from that config. "
        "Use this when you already have a known-good 3MF template from a previous session.\n\n"
        "**2. Profile UUIDs** (`machine_uuid` + `process_uuid` + `filament_uuids`)\n"
        "The container resolves profiles from its catalog, builds the settings internally, "
        "and constructs a minimal bed-only template (only `printable_area` and "
        "`printable_height` are embedded — no full machine config that could override the "
        "bed size). Templates for a given UUID combination are cached in memory, so repeated "
        "calls with the same profiles are fast. This mode requires `catalog_loaded: true`.\n\n"
        "**3. Explicit bed dimensions** (`bed_x` + `bed_y` + `bed_z`, all in mm)\n"
        "Laminus constructs a minimal bed template from the supplied dimensions. "
        "`bed_z` is the printable height (not the physical Z travel). "
        "No profile catalog or template file needed — useful when you want geometry-only "
        "packing without print settings.\n\n"
        "## STL inputs\n\n"
        "- `files` — one or more `.stl` files (max 50 per request)\n"
        "- Filenames must not contain null bytes, newlines, or semicolons\n"
        "- Duplicate filenames in the same batch are deduplicated with a numeric suffix\n\n"
        "## Notes\n\n"
        "- OrcaSlicer auto-orients objects (`--orient 1`) to minimise support material. "
        "Pass orient=false to skip (not yet exposed as a parameter — file a request).\n"
        "- The packed `.3mf` preserves `Metadata/project_settings.config` from the template "
        "but discards any geometry or model_settings from it.\n"
        "- All temporary files are cleaned up after the response is sent."
    ),
    responses={
        400: {
            "description": (
                "Bad filename in STL or template upload, OrcaSlicer arrange process failed "
                "(non-zero exit or missing output file), or failed to build the combined 3MF"
            ),
        },
        408: {"description": "Pack operation timed out after 120 seconds"},
        422: {
            "description": (
                "No STL files provided, more than 50 STLs, non-.stl file in files list, "
                "non-.3mf template, bed dimensions ≤ 0, invalid filament_uuids JSON, "
                "UUID not found in catalog, or no settings source provided"
            ),
        },
        500: {"description": "Unexpected system error — check server logs"},
        503: {"description": "Profile catalog not yet ready (UUID mode only)"},
    },
)
async def pack_stls(
    background_tasks: BackgroundTasks,
    files: list[UploadFile] = File(...),
    template: Optional[UploadFile] = File(None, description=".3mf with Metadata/project_settings.config"),
    machine_uuid: Optional[str] = Form(None),
    process_uuid: Optional[str] = Form(None),
    filament_uuids: Optional[str] = Form(None, description='JSON array, e.g. ["uuid1"]'),
    bed_x: Optional[float] = Form(None, description="Bed X dimension in mm (alternative to template / UUIDs)"),
    bed_y: Optional[float] = Form(None, description="Bed Y dimension in mm"),
    bed_z: Optional[float] = Form(None, description="Bed Z printable height in mm"),
):
    if not files:
        raise HTTPException(status_code=422, detail="At least one STL file is required.")
    if len(files) > 50:
        raise HTTPException(status_code=422, detail="Maximum 50 STL files per request.")

    # Validate STL filenames, deduplicating repeats within the batch with a numeric
    # suffix so two uploads named e.g. "bracket.stl" don't overwrite one another on disk.
    safe_names: list[str] = []
    seen_counts: dict[str, int] = {}
    for f in files:
        try:
            name = _safe_filename(f.filename)
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))
        if not name.lower().endswith(".stl"):
            raise HTTPException(status_code=422, detail=f"Only .stl files accepted; got: {name}")
        count = seen_counts.get(name, 0)
        seen_counts[name] = count + 1
        if count:
            stem, ext = os.path.splitext(name)
            name = f"{stem}_{count}{ext}"
        safe_names.append(name)

    job_id = str(uuid.uuid4())
    with _track_inflight_arrange(job_id):
        job_dir = os.path.join(ARRANGE_DIR, f"pack_{job_id}")
        input_dir = os.path.join(job_dir, "input")
        output_dir = os.path.join(job_dir, "output")
        os.makedirs(input_dir, exist_ok=True)
        os.makedirs(output_dir, exist_ok=True)

        # --- Resolve template ---
        if template is not None:
            # Caller-supplied template file
            try:
                template_name = _safe_filename(template.filename)
            except ValueError as e:
                background_tasks.add_task(cleanup_directory, job_dir)
                raise HTTPException(status_code=400, detail=str(e))
            if not template_name.lower().endswith(".3mf"):
                background_tasks.add_task(cleanup_directory, job_dir)
                raise HTTPException(status_code=422, detail="template must be a .3mf file.")
            template_path = os.path.join(input_dir, template_name)
            with open(template_path, "wb") as buf:
                await asyncio.to_thread(shutil.copyfileobj, template.file, buf)

        elif machine_uuid and process_uuid and filament_uuids:
            # UUID-based: resolve profiles from catalog and build template (cached)
            if catalog is None:
                background_tasks.add_task(cleanup_directory, job_dir)
                raise HTTPException(status_code=503, detail="Profile catalog not yet ready.")
            try:
                fil_uuid_list: list[str] = json.loads(filament_uuids)
                if not isinstance(fil_uuid_list, list) or not fil_uuid_list:
                    raise ValueError
            except (ValueError, TypeError):
                background_tasks.add_task(cleanup_directory, job_dir)
                raise HTTPException(status_code=422, detail="filament_uuids must be a non-empty JSON array.")

            cache_key = f"{machine_uuid}|{process_uuid}|{','.join(sorted(fil_uuid_list))}"
            cached_bytes = _template_cache.get(cache_key)

            if cached_bytes is None:
                machine_entry = catalog.get_by_uuid(machine_uuid)
                if machine_entry is None or machine_entry.get("type") != "machine":
                    background_tasks.add_task(cleanup_directory, job_dir)
                    raise HTTPException(status_code=422, detail=f"Machine UUID '{machine_uuid}' not found.")
                proc_entry = catalog.get_by_uuid(process_uuid)
                if proc_entry is None or proc_entry.get("type") != "process":
                    background_tasks.add_task(cleanup_directory, job_dir)
                    raise HTTPException(status_code=422, detail=f"Process UUID '{process_uuid}' not found.")
                fil_entries = []
                for fuid in fil_uuid_list:
                    fe = catalog.get_by_uuid(fuid)
                    if fe is None or fe.get("type") != "filament":
                        background_tasks.add_task(cleanup_directory, job_dir)
                        raise HTTPException(status_code=422, detail=f"Filament UUID '{fuid}' not found.")
                    fil_entries.append(fe)

                project_cfg = await asyncio.to_thread(
                    build_project_settings,
                    catalog.resolved(machine_entry["uuid"]),
                    catalog.resolved(proc_entry["uuid"]),
                    [catalog.resolved(fe["uuid"]) for fe in fil_entries],
                )

                printable_area = project_cfg.get("printable_area")
                printable_height = project_cfg.get("printable_height")
                if not printable_area or not printable_height:
                    background_tasks.add_task(cleanup_directory, job_dir)
                    raise HTTPException(
                        status_code=422,
                        detail=f"Machine UUID '{machine_uuid}' is missing bed dimensions (printable_area/printable_height).",
                    )

                cached_bytes = await asyncio.to_thread(
                    _build_bed_template_bytes,
                    printable_area,
                    printable_height,
                )
                _template_cache[cache_key] = cached_bytes
                logger.info("Template cached for key %s (%d bytes)", cache_key[:40], len(cached_bytes))
            else:
                logger.debug("Template cache hit for key %s", cache_key[:40])

            template_path = os.path.join(input_dir, "settings_template.3mf")
            with open(template_path, "wb") as buf:
                buf.write(cached_bytes)

        elif bed_x is not None and bed_y is not None and bed_z is not None:
            if bed_x <= 0 or bed_y <= 0 or bed_z <= 0:
                background_tasks.add_task(cleanup_directory, job_dir)
                raise HTTPException(status_code=422, detail="bed_x, bed_y, and bed_z must all be positive.")
            area = [f"0x0", f"{bed_x}x0", f"{bed_x}x{bed_y}", f"0x{bed_y}"]
            template_path = os.path.join(input_dir, "settings_template.3mf")
            with open(template_path, "wb") as buf:
                buf.write(_build_bed_template_bytes(area, bed_z))

        else:
            background_tasks.add_task(cleanup_directory, job_dir)
            raise HTTPException(
                status_code=422,
                detail="Provide 'template' (a .3mf file) OR 'machine_uuid'/'process_uuid'/'filament_uuids' OR 'bed_x'/'bed_y'/'bed_z'.",
            )

        # Write uploaded STLs
        stl_paths: list[str] = []
        for f, name in zip(files, safe_names):
            dest = os.path.join(input_dir, name)
            with open(dest, "wb") as buf:
                await asyncio.to_thread(shutil.copyfileobj, f.file, buf)
            stl_paths.append(dest)

        # Inject STL geometry into the template (preserves project_settings.config)
        combined_3mf = os.path.join(input_dir, "combined.3mf")
        try:
            await asyncio.to_thread(_inject_stls_into_3mf, template_path, stl_paths, combined_3mf)
        except ValueError as e:
            background_tasks.add_task(cleanup_directory, job_dir)
            raise HTTPException(status_code=422, detail=str(e))
        except Exception as e:
            background_tasks.add_task(cleanup_directory, job_dir)
            raise HTTPException(status_code=400, detail=f"Failed to build combined 3MF: {e}")

        out_file = os.path.join(output_dir, "packed.3mf")
        cmd = [
            "xvfb-run", "-a", "--server-args=-screen 0 1024x768x24",
            "orcaslicer",
            "--datadir", ORCA_DATADIR,
            "--arrange", "1",
            "--orient", "1",
            "--export-3mf", out_file,
            combined_3mf,
        ]
        logger.info("Running pack command: %s", " ".join(cmd))

        try:
            process = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
                start_new_session=True,
            )
            try:
                stdout, _ = await asyncio.wait_for(process.communicate(), timeout=120.0)
            except asyncio.TimeoutError:
                await _kill_process_group(process)
                background_tasks.add_task(cleanup_directory, job_dir)
                raise HTTPException(status_code=408, detail="Pack operation timed out after 120 seconds.")
            exit_code = process.returncode

            if exit_code != 0 or not os.path.exists(out_file):
                logger.error(
                    "Pack failed. Exit %d. Log:\n%s",
                    exit_code,
                    stdout.decode("utf-8", errors="replace") if stdout else "(no output)",
                )
                background_tasks.add_task(cleanup_directory, job_dir)
                raise HTTPException(
                    status_code=400,
                    detail=f"Slicer pack failed (exit {exit_code}). Check server logs.",
                )

            stable_out = os.path.join(ARRANGE_DIR, f"{job_id}_packed.3mf")
            shutil.copy2(out_file, stable_out)
            background_tasks.add_task(cleanup_directory, job_dir)
            background_tasks.add_task(cleanup_file, stable_out)
            return FileResponse(
                path=stable_out,
                filename="packed.3mf",
                media_type="application/octet-stream",
            )

        except HTTPException:
            raise
        except Exception as e:
            background_tasks.add_task(cleanup_directory, job_dir)
            logger.exception("System error during pack operation")
            raise HTTPException(status_code=500, detail=f"System error: {e}")


@app.post(
    "/api/arrange",
    tags=["arrange"],
    summary="Auto-arrange and orient objects in a 3MF (synchronous)",
    description=(
        "Runs OrcaSlicer's plate-packing (`--arrange 1`) and auto-orientation "
        "(`--orient 1`) on an existing `.3mf` and returns the rearranged `.3mf` directly "
        "as `application/octet-stream`.\n\n"
        "**Blocking:** waits up to `ARRANGE_TIMEOUT_SECONDS` (default 120 s) for OrcaSlicer "
        "to finish. No job tracking — call completes synchronously.\n\n"
        "**When to use this vs `POST /api/pack`:**\n"
        "- Use `POST /api/arrange` when you already have a `.3mf` with the correct geometry "
        "and want to repack it (e.g., after hand-editing or re-importing).\n"
        "- Use `POST /api/pack` when starting from STL files that need to be combined into "
        "a 3MF first.\n\n"
        "**Settings preservation:** the input 3MF's `Metadata/project_settings.config` is "
        "passed to OrcaSlicer via `--datadir`, which means OrcaSlicer may load its own "
        "machine profiles from the user presets under `/config` (symlinked into Orca's "
        "datadir — see `ORCA_DATADIR`). The `Metadata/model_settings.config` (extruder/slot "
        "assignments) from the input 3MF is preserved in the output.\n\n"
        "All temporary files are cleaned up after the response is sent, including the "
        "stable output copy used to serve the download."
    ),
    responses={
        400: {
            "description": (
                "Bad filename (null bytes, semicolons, or missing Content-Disposition filename), "
                "non-.3mf file uploaded, OrcaSlicer returned non-zero exit code, "
                "or output file missing after OrcaSlicer claims success"
            ),
        },
        408: {"description": "OrcaSlicer arrange timed out — reduce model complexity or increase ARRANGE_TIMEOUT_SECONDS"},
        500: {"description": "Unexpected system error — check server logs"},
    },
)
async def auto_arrange_3mf(
    background_tasks: BackgroundTasks,
    file: UploadFile = File(...),
    arrange: Optional[str] = Form(None),
    orient: Optional[str] = Form(None),
):
    arrange = _form_default_true(arrange)
    orient = _form_default_true(orient)
    # Fix R1: _safe_filename now guards against None before any attribute access
    try:
        safe_name = _safe_filename(file.filename)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

    if not safe_name.lower().endswith(".3mf"):
        raise HTTPException(status_code=400, detail="Arrange endpoint only supports .3mf files.")

    job_id = str(uuid.uuid4())
    with _track_inflight_arrange(job_id):
        job_dir = os.path.join(ARRANGE_DIR, job_id)
        input_dir = os.path.join(job_dir, "input")
        output_dir = os.path.join(job_dir, "output")

        os.makedirs(input_dir, exist_ok=True)
        os.makedirs(output_dir, exist_ok=True)

        in_file = os.path.join(input_dir, safe_name)
        out_file = os.path.join(output_dir, f"arranged_{safe_name}")

        # Fix R8: blocking file write — run in thread pool
        with open(in_file, "wb") as buffer:
            await asyncio.to_thread(shutil.copyfileobj, file.file, buffer)

        cmd = [
            "xvfb-run", "-a", "--server-args=-screen 0 1024x768x24",
            "orcaslicer",
            "--datadir", ORCA_DATADIR,
            "--export-3mf", out_file,
        ]

        if arrange:
            cmd.extend(["--arrange", "1"])
        if orient:
            cmd.extend(["--orient", "1"])

        cmd.append(in_file)
        logger.info(f"Running arrange command: {' '.join(cmd)}")

        try:
            process = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
                start_new_session=True,
            )

            try:
                stdout, _ = await asyncio.wait_for(process.communicate(), timeout=float(ARRANGE_TIMEOUT))
            except asyncio.TimeoutError:
                await _kill_process_group(process)
                background_tasks.add_task(cleanup_directory, job_dir)
                raise HTTPException(status_code=408, detail=f"Slicer arrange execution timed out after {ARRANGE_TIMEOUT} seconds.")
            exit_code = process.returncode

            if exit_code != 0 or not os.path.exists(out_file):
                # Fix R4: don't embed raw slicer output (contains internal paths) in HTTP response
                logger.error(
                    f"Arrangement failed. Exit code {exit_code}. Log:\n"
                    + (stdout.decode("utf-8", errors="replace") if stdout else "(no output)")
                )
                background_tasks.add_task(cleanup_directory, job_dir)
                raise HTTPException(
                    status_code=400,
                    detail=f"Slicer auto-arrange process failed (exit code {exit_code}). Check server logs for details.",
                )

            stable_out = os.path.join(ARRANGE_DIR, f"{job_id}_output.3mf")
            shutil.copy2(out_file, stable_out)

            response = FileResponse(
                path=stable_out,
                filename=f"arranged_{safe_name}",
                media_type="application/octet-stream",
            )
            background_tasks.add_task(cleanup_directory, job_dir)
            background_tasks.add_task(cleanup_file, stable_out)
            return response

        except HTTPException:
            raise
        except Exception as e:
            background_tasks.add_task(cleanup_directory, job_dir)
            logger.exception("System exception during arrange operation")
            raise HTTPException(status_code=500, detail=f"System error during arrangement: {str(e)}")


@app.post(
    "/api/3mf/objects",
    tags=["arrange"],
    summary="List the objects in an OrcaSlicer/Bambu .3mf",
    description=(
        "Returns each object's `id`, `name`, extruder, per-object override keys, part "
        "subtypes (e.g. `modifier_part`) and current instance count. Use the names/ids in "
        "`POST /api/arrange/subset`. Names are not unique in a project; ids are."
    ),
    responses={400: {"description": "Not a readable .3mf"}},
)
async def list_3mf_objects(file: UploadFile = File(...)):
    job_dir = os.path.join(ARRANGE_DIR, f"objs_{uuid.uuid4()}")
    os.makedirs(job_dir, exist_ok=True)
    try:
        path = os.path.join(job_dir, "in.3mf")
        with open(path, "wb") as buf:
            await asyncio.to_thread(shutil.copyfileobj, file.file, buf)
        try:
            return {"objects": await asyncio.to_thread(_subset.list_objects, path)}
        except Exception as e:
            raise HTTPException(status_code=400, detail=f"Cannot read 3MF: {e}")
    finally:
        shutil.rmtree(job_dir, ignore_errors=True)


async def _oracle_arrange_and_transplant(sub_file: str, oracle_in: str, out_file: str,
                                         final_file: str, allow_rotations: bool) -> int:
    """Run OrcaSlicer --arrange on the expanded oracle copy and transplant the layout into
    ``sub_file`` -> ``final_file``. Returns the plate count; raises HTTPException."""
    cmd = ["xvfb-run", "-a", "--server-args=-screen 0 1024x768x24", "orcaslicer",
           "--datadir", ORCA_DATADIR, "--arrange", "1"]
    if allow_rotations:
        cmd.append("--allow-rotations")
    cmd += ["--export-3mf", out_file, oracle_in]
    logger.info("Running subset arrange: %s", " ".join(cmd))
    try:
        process = await asyncio.create_subprocess_exec(
            *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
            start_new_session=True)
        try:
            stdout, _ = await asyncio.wait_for(process.communicate(), timeout=float(ARRANGE_TIMEOUT))
        except asyncio.TimeoutError:
            await _kill_process_group(process)
            raise HTTPException(status_code=408, detail=f"Arrange timed out after {ARRANGE_TIMEOUT} seconds.")
    except HTTPException:
        raise
    except Exception as e:
        logger.exception("System error during subset arrange")
        raise HTTPException(status_code=500, detail=f"System error: {e}")
    if process.returncode != 0 or not os.path.exists(out_file):
        logger.error("Subset arrange failed (exit %s):\n%s", process.returncode,
                     stdout.decode("utf-8", errors="replace") if stdout else "(no output)")
        raise HTTPException(status_code=400, detail=f"Slicer arrange failed (exit {process.returncode}). Check server logs.")

    # Orca's own export of the arranged file is lossy (clones objects, drops overrides),
    # so only its layout is used; it is transplanted into the byte-intact subset.
    try:
        plates = await asyncio.to_thread(_subset.transplant_layout, sub_file, out_file, final_file)
    except Exception as e:
        logger.exception("Layout transplant failed")
        raise HTTPException(status_code=500, detail=f"Could not apply arranged layout: {e}")
    return plates


@app.post(
    "/api/3mf/previews",
    tags=["arrange"],
    summary="List a .3mf's objects with plate names and a preview image of each object",
    description=(
        "For each object: `id`, `name`, `extruder`, `plates` (`[{plate, name, instances}]` - "
        "`name` is the plate's name in the project, or `Plate N` when unnamed) and `preview`.\n\n"
        "`preview` is a rendering of **the object itself** (not the plate): a 3/4-view PNG, "
        "transparent background, tinted with the object's filament colour, modifier/negative "
        "parts omitted; `{mime, width, height, data_base64}`, or `null` when the object has "
        "nothing printable. Use the `id`s with `/api/arrange/subset` or `/api/arrange/merge`.\n\n"
        "`size` is the square image edge in px (32-1024, default 256). Set `images=false` for "
        "names/plates only (fast). Rendering is CPU-bound: roughly 0.5 s per object for typical "
        "models, so a 20-object project takes ~10 s."
    ),
    responses={
        400: {"description": "Not a readable .3mf"},
        422: {"description": "size out of range"},
    },
)
async def preview_3mf_objects(
    file: UploadFile = File(...),
    size: int = Form(256),
    images: Optional[str] = Form(None),
):
    images = _form_default_true(images)
    if not 32 <= size <= 1024:
        raise HTTPException(status_code=422, detail="size must be between 32 and 1024.")
    job_dir = os.path.join(ARRANGE_DIR, f"prev_{uuid.uuid4()}")
    os.makedirs(job_dir, exist_ok=True)
    try:
        path = os.path.join(job_dir, "in.3mf")
        with open(path, "wb") as buf:
            await asyncio.to_thread(shutil.copyfileobj, file.file, buf)
        try:
            objs = await asyncio.to_thread(_preview.object_previews, path, size, images)
        except Exception as e:
            raise HTTPException(status_code=400, detail=f"Cannot read 3MF: {e}")
        return {"objects": objs}
    finally:
        shutil.rmtree(job_dir, ignore_errors=True)


@app.post(
    "/api/arrange/subset",
    tags=["arrange"],
    summary="Keep only chosen objects (x quantity) from a .3mf and arrange them on the fewest plates",
    description=(
        "Takes a `.3mf`, a `selection` (JSON list of `{\"name\"|\"id\"|\"plate\": ..., \"qty\": n}`; "
        "`plate` selects everything on that source plate) and "
        "optionally a `machine_uuid`, and returns a `.3mf` containing only those objects, "
        "`qty` copies each, arranged by OrcaSlicer across as many plates as needed.\n\n"
        "**Preservation:** the returned file is the source project with only the chosen "
        "objects kept; meshes and `model_settings.config` are copied byte-for-byte, so "
        "per-object/per-part overrides, modifier parts, height-range modifiers and painted "
        "data (colour, supports, seam, fuzzy skin) survive. OrcaSlicer is used only to "
        "compute the layout (plate membership + instance transforms), which is written "
        "into that file; OrcaSlicer's own re-export is not returned because it splits "
        "cross-plate instances into clone objects that lose name/overrides/extruder.\n\n"
        "**Printer:** when `machine_uuid` is given, the bed/printer keys of the project "
        "are replaced from that machine preset and the embedded process preset's "
        "printer-compatibility list is cleared. Process/filament settings are otherwise "
        "left as in the source project.\n\n"
        "**Plates:** OrcaSlicer's multi-plate arrange is used as-is; response header "
        "`X-Plate-Count` reports the result; `X-Warnings` lists any object not resting on "
        "the bed (empty when fine). Selector names matching several objects are "
        "rejected (422) — use `id`.\n\n"
        "Blocking; limited by `ARRANGE_TIMEOUT_SECONDS`."
    ),
    responses={
        400: {"description": "Unreadable 3MF or Orca arrange failed"},
        408: {"description": "Arrange timed out"},
        422: {"description": "Bad selection, unknown/ambiguous object, unknown machine_uuid"},
        503: {"description": "machine_uuid given but catalog not ready"},
    },
)
async def arrange_subset(
    background_tasks: BackgroundTasks,
    file: UploadFile = File(...),
    selection: str = Form(..., description='JSON: [{"name": "Lid", "qty": 4}, {"id": 12, "qty": 1}]'),
    machine_uuid: Optional[str] = Form(None),
    process_uuid: Optional[str] = Form(None, description="Override the project's process preset (requires machine_uuid)"),
    filament_uuids: Optional[str] = Form(None, description='JSON array of filament preset UUIDs, one per slot (requires machine_uuid)'),
    allow_rotations: bool = Form(False),
):
    try:
        sel = json.loads(selection)
        if not isinstance(sel, list) or not all(isinstance(x, dict) for x in sel):
            raise ValueError
    except ValueError:
        raise HTTPException(status_code=422, detail="selection must be a JSON list of objects.")
    try:
        safe_name = _safe_filename(file.filename)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    if not safe_name.lower().endswith(".3mf"):
        raise HTTPException(status_code=400, detail="Only .3mf files are supported.")

    target = await _resolve_retarget(machine_uuid, process_uuid, filament_uuids)

    job_id = str(uuid.uuid4())
    with _track_inflight_arrange(job_id):
        job_dir = os.path.join(ARRANGE_DIR, f"subset_{job_id}")
        os.makedirs(job_dir, exist_ok=True)
        background_tasks.add_task(cleanup_directory, job_dir)
        in_file = os.path.join(job_dir, "in.3mf")
        sub_file = os.path.join(job_dir, "subset.3mf")
        oracle_in = os.path.join(job_dir, "oracle_in.3mf")
        out_file = os.path.join(job_dir, "arranged.3mf")
        final_file = os.path.join(job_dir, "final.3mf")
        with open(in_file, "wb") as buf:
            await asyncio.to_thread(shutil.copyfileobj, file.file, buf)

        def _build():
            want = _subset.resolve_selection(_subset.list_objects(in_file), sel,
                                             _subset.plate_members(in_file))
            summary = _subset.build_subset(in_file, sub_file, want, **target.kwargs)
            summary["remap"] += target.compat_warnings(sub_file)
            _subset.expand_instances(sub_file, oracle_in)
            return summary

        try:
            summary = await asyncio.to_thread(_build)
        except _subset.SubsetError as e:
            raise HTTPException(status_code=422, detail=str(e))
        except Exception as e:
            raise HTTPException(status_code=400, detail=f"Cannot process 3MF: {e}")

        plates = await _oracle_arrange_and_transplant(
            sub_file, oracle_in, out_file, final_file, allow_rotations)
        stable_out = os.path.join(ARRANGE_DIR, f"{job_id}_subset.3mf")
        shutil.copy2(final_file, stable_out)
        background_tasks.add_task(cleanup_file, stable_out)
        warn = " | ".join(await asyncio.to_thread(_preview.bed_clearance_warnings, final_file))
        headers = {"X-Instance-Count": str(summary["instances"]), "X-Plate-Count": str(plates),
                   "X-Warnings": warn.encode("ascii", "replace").decode(),
                   "X-Remap-Warnings": " | ".join(summary["remap"]).encode("ascii", "replace").decode()}
        return FileResponse(path=stable_out, filename=f"subset_{safe_name}",
                            media_type="application/octet-stream", headers=headers)


class _Retarget:
    """Resolved machine/process/filament presets for retargeting a subset/merged 3MF."""

    def __init__(self, machine=None, printer_cfg=None, process_cfg=None, filament_cfgs=None):
        self.machine, self.printer_cfg = machine, printer_cfg
        self.process_cfg, self.filament_cfgs = process_cfg, filament_cfgs

    @property
    def kwargs(self) -> dict:
        return {"printer_cfg": self.printer_cfg, "process_cfg": self.process_cfg,
                "filament_cfgs": self.filament_cfgs}

    def compat_warnings(self, path: str) -> list[str]:
        """Warn when an embedded (not overridden) preset lists printers excluding the target."""
        if self.machine is None or catalog is None:
            return []
        with zipfile.ZipFile(path) as z:
            cfg = json.loads(z.read(_subset.PROJECT_SETTINGS))
        wanted = []
        if self.process_cfg is None:
            wanted.append(("process", cfg.get("print_settings_id"), "process_uuid"))
        if self.filament_cfgs is None:
            ids = cfg.get("filament_settings_id") or []
            wanted += [("filament", n, "filament_uuids") for n in (ids if isinstance(ids, list) else [ids])]
        out = []
        for kind, name, param in wanted:
            for e in catalog._catalog.get(kind, []):
                compat = e.get("compatible_printers") or []
                if e["name"] == name and compat and self.machine["name"] not in compat:
                    out.append(f"{kind} preset '{name}' is not compatible with '{self.machine['name']}'; "
                               f"pass {param} to remap")
                    break
        return out


async def _resolve_retarget(machine_uuid, process_uuid, filament_uuids) -> _Retarget:
    if not machine_uuid:
        if process_uuid or filament_uuids:
            raise HTTPException(status_code=422, detail="process_uuid/filament_uuids require machine_uuid.")
        return _Retarget()
    if catalog is None:
        raise HTTPException(status_code=503, detail="Profile catalog not yet ready.")

    async def _load(uid, kind):
        entry = catalog.get_by_uuid(uid)
        if entry is None or entry.get("type") != kind:
            raise HTTPException(status_code=422, detail=f"{kind.capitalize()} UUID '{uid}' not found.")
        return entry, await asyncio.to_thread(catalog.resolved, entry["uuid"])

    machine, printer_cfg = await _load(machine_uuid, "machine")
    process_cfg = (await _load(process_uuid, "process"))[1] if process_uuid else None
    filament_cfgs = None
    if filament_uuids:
        try:
            uids = json.loads(filament_uuids)
            if not isinstance(uids, list) or not uids or not all(isinstance(u, str) for u in uids):
                raise ValueError
        except ValueError:
            raise HTTPException(status_code=422, detail="filament_uuids must be a non-empty JSON array of strings.")
        filament_cfgs = [(await _load(u, "filament"))[1] for u in uids]
    return _Retarget(machine, printer_cfg, process_cfg, filament_cfgs)


@app.post(
    "/api/arrange/merge",
    tags=["arrange"],
    summary="Combine selections from several .3mf files into one .3mf, arranged on the fewest plates",
    description=(
        "Upload several `.3mf` files as repeated `files` parts and a `selection` JSON list whose "
        "entries each name their source with `file` (the uploaded filename, or the 0-based upload "
        "index) plus one of `id` / `name` / `plate` and a `qty`:\n\n"
        "`[{\"file\": \"hex.3mf\", \"plate\": 1, \"qty\": 2}, {\"file\": 1, \"id\": 8, \"qty\": 1}]`\n\n"
        "`plate` selects every object on that plate of the source (x its count there x `qty`). "
        "Returns one `.3mf`. Per-object/part overrides, modifiers and painted data travel with "
        "each object. **Project-wide settings (process, filament, printer, thumbnails) come from "
        "the first uploaded file** (the base); differences in the other sources are listed in "
        "the `X-Merge-Warnings` header, which also reports any object that ends up not resting on the bed (floating/sunk). A non-base object using a filament slot the base does not "
        "have is rejected (422). `machine_uuid` retargets the bed/printer as in `/api/arrange/subset`.\n\n"
        "Headers: `X-Plate-Count`, `X-Instance-Count`, `X-Merge-Warnings`. Blocking; limited by "
        "`ARRANGE_TIMEOUT_SECONDS`."
    ),
    responses={
        400: {"description": "Unreadable 3MF or Orca arrange failed"},
        408: {"description": "Arrange timed out"},
        422: {"description": "Bad selection, unknown/ambiguous object, unknown file, unknown machine_uuid, incompatible sources"},
        503: {"description": "machine_uuid given but catalog not ready"},
    },
)
async def arrange_merge(
    background_tasks: BackgroundTasks,
    files: List[UploadFile] = File(...),
    selection: str = Form(..., description='JSON: [{"file": "a.3mf", "plate": 1, "qty": 2}, {"file": 1, "id": 8, "qty": 1}]'),
    machine_uuid: Optional[str] = Form(None),
    process_uuid: Optional[str] = Form(None, description="Override the project's process preset (requires machine_uuid)"),
    filament_uuids: Optional[str] = Form(None, description='JSON array of filament preset UUIDs, one per slot (requires machine_uuid)'),
    allow_rotations: bool = Form(False),
):
    try:
        sel = json.loads(selection)
        if not isinstance(sel, list) or not all(isinstance(x, dict) and "file" in x for x in sel):
            raise ValueError
    except ValueError:
        raise HTTPException(status_code=422, detail='selection must be a JSON list of objects, each with a "file".')
    names: list[str] = []
    for f in files:
        try:
            n = _safe_filename(f.filename)
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))
        if not n.lower().endswith(".3mf"):
            raise HTTPException(status_code=400, detail="Only .3mf files are supported.")
        names.append(n)
    # group selectors per source file
    per_file: dict[int, list[dict]] = {}
    for item in sel:
        ref = item["file"]
        if isinstance(ref, int):
            if not 0 <= ref < len(files):
                raise HTTPException(status_code=422, detail=f"selection file index {ref} out of range.")
            idx = ref
        else:
            hits = [i for i, n in enumerate(names) if n == os.path.basename(str(ref))]
            if len(hits) != 1:
                raise HTTPException(status_code=422, detail=(
                    f"selection file {ref!r} matches {len(hits)} uploads; use the 0-based index."))
            idx = hits[0]
        per_file.setdefault(idx, []).append({k: v for k, v in item.items() if k != "file"})
    order = sorted(per_file, key=lambda i: (i != 0, i))  # base (first upload) first if selected
    if 0 not in per_file:
        raise HTTPException(status_code=422, detail=(
            "The first uploaded file is the base for project settings and must have at least one selection."))

    target = await _resolve_retarget(machine_uuid, process_uuid, filament_uuids)

    job_id = str(uuid.uuid4())
    with _track_inflight_arrange(job_id):
        job_dir = os.path.join(ARRANGE_DIR, f"merge_{job_id}")
        os.makedirs(job_dir, exist_ok=True)
        background_tasks.add_task(cleanup_directory, job_dir)
        for i in order:
            with open(os.path.join(job_dir, f"in_{i}.3mf"), "wb") as buf:
                await asyncio.to_thread(shutil.copyfileobj, files[i].file, buf)
        merged = os.path.join(job_dir, "merged.3mf")
        oracle_in = os.path.join(job_dir, "oracle_in.3mf")
        out_file = os.path.join(job_dir, "arranged.3mf")
        final_file = os.path.join(job_dir, "final.3mf")

        remap: list[str] = []

        def _build():
            subs = []
            for i in order:
                src = os.path.join(job_dir, f"in_{i}.3mf")
                try:
                    want = _subset.resolve_selection(_subset.list_objects(src), per_file[i],
                                                     _subset.plate_members(src))
                except _subset.SubsetError as e:
                    raise _subset.SubsetError(f"{names[i]}: {e}")
                dst = os.path.join(job_dir, f"sub_{i}.3mf")
                r = _subset.build_subset(src, dst, want, **target.kwargs)
                remap.extend(f"{names[i]}: {w}" for w in r["remap"] + target.compat_warnings(dst))
                subs.append(dst)
            summary = _subset.merge_subsets(subs, merged, labels=[names[i] for i in order])
            _subset.expand_instances(merged, oracle_in)
            return summary

        try:
            summary = await asyncio.to_thread(_build)
        except _subset.SubsetError as e:
            raise HTTPException(status_code=422, detail=str(e))
        except Exception as e:
            raise HTTPException(status_code=400, detail=f"Cannot process 3MF: {e}")

        plates = await _oracle_arrange_and_transplant(
            merged, oracle_in, out_file, final_file, allow_rotations)
        stable_out = os.path.join(ARRANGE_DIR, f"{job_id}_merge.3mf")
        shutil.copy2(final_file, stable_out)
        background_tasks.add_task(cleanup_file, stable_out)
        warnings = summary["warnings"] + await asyncio.to_thread(
            _preview.bed_clearance_warnings, final_file)
        warn = " | ".join(warnings).encode("ascii", "replace").decode()
        headers = {"X-Instance-Count": str(summary["instances"]), "X-Plate-Count": str(plates),
                   "X-Merge-Warnings": warn,
                   "X-Remap-Warnings": " | ".join(remap).encode("ascii", "replace").decode()}
        return FileResponse(path=stable_out, filename="merged.3mf",
                            media_type="application/octet-stream", headers=headers)


@app.post(
    "/api/profiles/upload",
    tags=["profiles"],
    summary="Upload a user profile JSON",
    description=(
        "Upload a flat OrcaSlicer preset JSON into the user config volume at "
        "`/config/user/default/{type}/`. A catalog rebuild is triggered in the background "
        "automatically — wait ~5 s and call `GET /api/profiles` to confirm the profile "
        "appears before using it in a slice job.\n\n"
        "**Requirements for the JSON file:**\n"
        "- Must have a `.json` extension\n"
        "- `type` must be exactly `machine`, `process`, or `filament`\n\n"
        "**Prefer a thin preset over a flattened one.** Declare `inherits` naming the vendor "
        "base plus only the keys you are actually changing. Inheritance is resolved against "
        "the profile tree as it exists at slice time, so an OrcaSlicer update that improves "
        "the vendor base rolls straight through into your profile. A fully-flattened preset "
        "(no `inherits`) is frozen at the version it was flattened from and silently misses "
        "every later vendor fix — use it only when you want a permanent fork.\n\n"
        "If the base is renamed or removed by a later OrcaSlicer release the profile is "
        "dropped from the catalog rather than served half-resolved; `GET /api/profiles/broken` "
        "reports it.\n\n"
        "**Profile persistence:** the uploaded file is written to a Docker volume "
        "(`/config/user/`). It survives container restarts but is not baked into the image. "
        "Re-upload after replacing the container with a clean image.\n\n"
        "**UUID stability:** user profiles receive a UUID derived from `(user, rel_path)` "
        "so the UUID changes if the file is renamed or moved."
    ),
    responses={
        400: {
            "description": (
                "Invalid `type` (must be machine, process, or filament), "
                "bad filename (null bytes, semicolons, path traversal), "
                "or file does not have a .json extension"
            ),
        },
    },
)
async def upload_profile(
    type: str = Form(...),
    file: UploadFile = File(...),
):
    if type not in ("machine", "process", "filament"):
        raise HTTPException(status_code=400, detail="type must be machine, process, or filament.")

    try:
        safe_name = _safe_filename(file.filename)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

    if not safe_name.endswith(".json"):
        raise HTTPException(status_code=400, detail="Profile file must be a .json file.")

    target_dir = os.path.join(USER_CONFIG_DIR, "default", type)
    os.makedirs(target_dir, exist_ok=True)
    target_file = os.path.join(target_dir, safe_name)
    with open(target_file, "wb") as buffer:
        await asyncio.to_thread(shutil.copyfileobj, file.file, buffer)

    _trigger_catalog_rebuild()

    return {
        "status": "success",
        "message": f"Profile uploaded to {type}/{safe_name}. Catalog rebuild started.",
        "filename": safe_name,
    }


@app.post(
    "/api/profiles/rescan",
    tags=["profiles"],
    summary="Rescan profiles and rebuild the catalog",
    description=(
        "Re-walks the system and user profile trees, re-verifies every `inherits` chain, "
        "and rebuilds the catalog dictionary.\n\n"
        "The catalog is normally rebuilt automatically — the cache key covers the OrcaSlicer "
        "version, the vendor profile bundles, and every file under `/config/user/`, so any "
        "preset change voids it. Use this endpoint to force the work anyway: after editing "
        "profiles in place on a bind mount, or to re-check which profiles are broken after "
        "an OrcaSlicer upgrade.\n\n"
        "Returns immediately; the rebuild runs in the background. Poll `GET /api/health` "
        "until `catalog_building` is `false`, then call `GET /api/profiles/broken` for "
        "profiles whose inheritance no longer resolves."
    ),
)
async def rescan_profiles():
    already = _catalog_building
    _trigger_catalog_rebuild(force=True)
    return {
        "status": "already_building" if already else "started",
        "message": (
            "A catalog rebuild was already in progress; not queuing another."
            if already else
            "Catalog rescan started. Poll /api/health until catalog_building is false."
        ),
    }


def _orca_version() -> Optional[str]:
    """Installed OrcaSlicer release (e.g. "2.4.2"): the version entrypoint.sh actually
    extracted, falling back to the ORCA_VERSION env var; None if neither is known."""
    try:
        with open(ORCA_VERSION_FILE, encoding="utf-8") as f:
            v = f.read().strip()
        if v:
            return v
    except OSError:
        pass
    return os.environ.get("ORCA_VERSION") or None


@app.get(
    "/api/health",
    tags=["health"],
    summary="Service health check",
    description=(
        "Returns service readiness information. **Always call this first** — profile and "
        "slice endpoints return **503** while `catalog_loading` is `true`.\n\n"
        "**Response fields:**\n"
        "- `status` — always `\"healthy\"` when the process is running\n"
        "- `orcaslicer_installed` — whether the OrcaSlicer binary exists at "
        "`/usr/local/bin/orcaslicer`\n"
        "- `orcaslicer_version` — version string from `orcaslicer --version`, or `null` "
        "if the binary is not installed or timed out\n"
        "- `orca_version` — installed OrcaSlicer release (e.g. `\"2.4.2\"`), read from the "
        "install's `.version` marker, falling back to the `ORCA_VERSION` env var; `null` if "
        "neither is available\n"
        "- `config_mounted` — whether `/config` exists (volume mount check)\n"
        "- `system_profiles_available` — whether the OrcaSlicer AppImage's profiles "
        "directory is present (required for catalog build)\n"
        "- `catalog_loaded` — `true` when the profile catalog is fully built and ready; "
        "`false` during initial startup or rebuild\n"
        "- `catalog_building` — `true` while a catalog rebuild is in progress\n"
        "- `catalog_profile_count` — `{machine: N, process: N, filament: N}` when loaded, "
        "otherwise `null`\n"
        "- `catalog_skipped_count` — number of profiles excluded from the catalog on the "
        "last build (unresolvable `inherits` parent, unparseable JSON, etc.) — call "
        "`GET /api/profiles/broken` for which profiles and why; `null` if not yet built\n"
        "- `active_jobs` — number of jobs currently in `slicing` status"
    ),
)
async def health_check():
    active = sum(1 for j in list(jobs.values()) if j["status"] == "slicing")
    return {
        "status": "healthy",
        "orcaslicer_installed": os.path.exists("/usr/local/bin/orcaslicer"),
        "orcaslicer_version": _orcaslicer_version,
        "orca_version": _orca_version(),
        "config_mounted": os.path.exists(CONFIG_DIR),
        "system_profiles_available": os.path.isdir(SYSTEM_PROFILES_DIR),
        "catalog_loaded": catalog is not None and catalog.is_built,
        "catalog_building": _catalog_building,
        "catalog_profile_count": catalog.counts if (catalog and catalog.is_built) else None,
        "catalog_skipped_count": catalog.skipped_count if (catalog and catalog.is_built) else None,
        "active_jobs": active,
    }


@app.get(
    "/api/jobs",
    tags=["jobs"],
    summary="List job history",
    description=(
        "Returns every slice job created during this container's lifetime, newest first — "
        "including jobs already evicted from the active job table (downloaded, or expired "
        "after `JOB_TTL_SECONDS`). Backs the Web UI's job status/history view.\n\n"
        "**Response fields per job:** `id`, `filename` (original upload name), `status` "
        "(`pending`/`slicing`/`completed`/`failed`), `output_format`, `sliced_file`, `error`, "
        "`created_at` / `updated_at` (Unix timestamps), and `evicted` (`true` once the sliced "
        "file has been deleted from disk — `GET /api/slice/download/{id}` will 404).\n\n"
        "History is capped at `JOB_HISTORY_LIMIT` (default 200) entries; oldest entries are "
        "dropped first. Persisted to `/data/job_history.json`, so it survives restarts."
    ),
)
async def list_jobs(limit: int = 100, status: Optional[str] = None):
    records = list(job_history.values())
    if status:
        records = [r for r in records if r.get("status") == status]
    records.sort(key=lambda r: r.get("created_at") or 0, reverse=True)
    limit = max(1, min(limit, JOB_HISTORY_LIMIT))
    return {"jobs": records[:limit]}


def _dir_size(path: str) -> int:
    total = 0
    for root, _dirs, files in os.walk(path):
        for fn in files:
            try:
                total += os.path.getsize(os.path.join(root, fn))
            except OSError:
                pass
    return total


def _scan_stale_temp(min_age_seconds: int) -> List[str]:
    """Top-level entries under JOBS_DIR/ARRANGE_DIR that are safe to delete.

    JOBS_DIR entries are only stale if their job_id isn't tracked by any active job
    (i.e. left behind by a crash/restart). ARRANGE_DIR entries (arrange/pack/thumbnail
    scratch dirs and stable output copies) are always synchronous and self-cleaning, so
    anything still there past min_age_seconds is orphaned from an interrupted request.
    Both are additionally gated by min_age_seconds to avoid racing a request in flight.
    """
    now = time.time()
    active_ids = set(jobs.keys())
    stale: List[str] = []

    if os.path.isdir(JOBS_DIR):
        for name in os.listdir(JOBS_DIR):
            if name in active_ids:
                continue
            path = os.path.join(JOBS_DIR, name)
            try:
                age = now - os.path.getmtime(path)
            except OSError:
                continue
            if age >= min_age_seconds:
                stale.append(path)

    if os.path.isdir(ARRANGE_DIR):
        for name in os.listdir(ARRANGE_DIR):
            if any(job_id in name for job_id in _inflight_arrange_ids):
                continue
            path = os.path.join(ARRANGE_DIR, name)
            try:
                age = now - os.path.getmtime(path)
            except OSError:
                continue
            if age >= min_age_seconds:
                stale.append(path)

    return stale


@app.post(
    "/api/cleanup",
    tags=["maintenance"],
    summary="Remove stale temp files from failed/interrupted jobs",
    description=(
        "Scans `/tmp/jobs` and `/tmp/arrange` for leftover directories/files not accounted "
        "for by any currently active job, and removes the ones older than `min_age_seconds`. "
        "This catches clutter that the normal job-eviction sweep can't see — e.g. scratch "
        "dirs from an `/api/arrange`, `/api/pack`, or `/api/slice/thumbnail` request that "
        "never finished because the container was killed mid-request, or `/tmp/jobs` entries "
        "left behind by a slice job that existed before a restart.\n\n"
        "**`dry_run=true`** reports what would be removed (path count + total bytes) without "
        "deleting anything — use this to preview before committing.\n\n"
        "**`min_age_seconds`** (default 300) guards against deleting a directory that's still "
        "being written to by an in-flight request; pass `0` to remove everything unowned "
        "regardless of age."
    ),
    responses={
        422: {"description": "min_age_seconds must be >= 0"},
    },
)
async def cleanup_temp(min_age_seconds: int = 300, dry_run: bool = False):
    if min_age_seconds < 0:
        raise HTTPException(status_code=422, detail="min_age_seconds must be >= 0.")

    paths = await asyncio.to_thread(_scan_stale_temp, min_age_seconds)

    items = []
    total_bytes = 0
    for path in paths:
        is_dir = os.path.isdir(path)
        try:
            size = await asyncio.to_thread(_dir_size if is_dir else os.path.getsize, path)
        except OSError:
            size = 0
        total_bytes += size
        items.append({"path": os.path.relpath(path, "/tmp"), "bytes": size, "is_dir": is_dir})
        if not dry_run:
            if is_dir:
                await asyncio.to_thread(shutil.rmtree, path, True)
            else:
                await asyncio.to_thread(cleanup_file, path)

    if not dry_run and items:
        logger.info("Cleanup removed %d stale temp item(s), freed %d bytes", len(items), total_bytes)

    return {
        "dry_run": dry_run,
        "count": len(items),
        "freed_bytes": total_bytes,
        "items": items,
    }


@app.get("/api/test/known-profile", include_in_schema=False)
async def test_known_profile(machine_name: str | None = None):
    """Return a machine/process/filament UUID triple from the loaded catalog.

    Without `machine_name`: the first compatible triple, for tests that need
    valid profile UUIDs without caring which hardware they land on.

    With `machine_name`: the triple for that exact machine, for tests seeding
    a printer that expects a specific model's profiles (e.g. a named
    placeholder printer). 404 if no machine in the catalog matches.

    Returns 503 while the catalog is building.
    """
    if catalog is None or not catalog.is_built:
        raise HTTPException(status_code=503, detail="Catalog not ready.")
    data = catalog.as_dict()
    machines = data.get("machine", [])
    processes = data.get("process", [])
    filaments = data.get("filament", [])
    if not machines or not processes or not filaments:
        raise HTTPException(status_code=503, detail="Catalog is empty.")
    if machine_name is not None:
        machine = next((m for m in machines if m["name"] == machine_name), None)
        if machine is None:
            raise HTTPException(status_code=404, detail=f"Machine {machine_name!r} not in catalog.")
    else:
        machine = machines[0]

    def _compatible(entry: dict) -> bool:
        cp = entry.get("compatible_printers", [])
        return not cp or machine["name"] in cp

    process = next((p for p in processes if _compatible(p)), processes[0])
    filament = next((f for f in filaments if _compatible(f)), filaments[0])
    return {
        "machine_uuid": machine["uuid"],
        "machine_name": machine["name"],
        "process_uuid": process["uuid"],
        "process_name": process["name"],
        "filament_uuid": filament["uuid"],
        "filament_name": filament["name"],
    }



# ---------------------------------------------------------------------------
# Orca Cloud preset sync
# ---------------------------------------------------------------------------

def _make_orca_cloud():
    synced = os.path.join(USER_CONFIG_DIR, "orca-cloud")
    if ORCA_CLOUD_MODE == "gui":
        return OrcaCloudSync(
            datadir=ORCA_CLOUD_DATADIR,
            synced_user_dir=synced,
            on_changed=lambda: _trigger_catalog_rebuild(),
            url_overrides={
                "orca_api_url": os.environ.get("ORCA_CLOUD_API_URL", ""),
                "orca_auth_url": os.environ.get("ORCA_CLOUD_AUTH_URL", ""),
                "orca_cloud_url": os.environ.get("ORCA_CLOUD_WEB_URL", ""),
            },
        )
    return OrcaCloudPairing(
        datadir=ORCA_CLOUD_DATADIR,
        synced_user_dir=synced,
        on_changed=lambda: _trigger_catalog_rebuild(),
        api_base=os.environ.get("ORCA_CLOUD_API_URL", ""),
        client_id=os.environ.get("ORCA_CLOUD_CLIENT_ID", ""),
    )


orca_cloud = _make_orca_cloud()


def _require_cloud():
    if not ORCA_CLOUD_ENABLED:
        raise HTTPException(status_code=404, detail="Orca Cloud sync is disabled (ORCA_CLOUD_ENABLED=0).")


@app.get(
    "/api/orca-cloud/status",
    tags=["orca-cloud"],
    summary="Orca Cloud preset sync status",
    description=(
        "Whether laminus holds an Orca Cloud session, which account folders it has synced, "
        "how many presets of each kind, the last sync result, and any open sign-in session.\n\n"
        "Synced presets appear in `GET /api/profiles` like any other user profile "
        "(`source: user`, `rel_path` under `orca-cloud/<account>/`)."
    ),
)
async def orca_cloud_status():
    _require_cloud()
    st = orca_cloud.status()
    st["sync_interval_minutes"] = ORCA_CLOUD_SYNC_INTERVAL // 60
    st["novnc_available"] = os.path.isfile(os.path.join(NOVNC_DIR, "vnc.html"))
    return st


@app.post(
    "/api/orca-cloud/sync",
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
    if orca_cloud.status()["state"] != "idle":
        raise HTTPException(status_code=409, detail=f"Orca Cloud is busy ({orca_cloud.status()['state']}).")
    if not orca_cloud.has_session():
        raise HTTPException(status_code=400, detail="Not signed in to Orca Cloud. Start a sign-in session first.")
    result = await orca_cloud.sync()
    return {**result.as_dict(), "status": orca_cloud.status()}


@app.post(
    "/api/orca-cloud/login/start",
    tags=["orca-cloud"],
    summary="Start pairing / open an Orca sign-in session",
    description=(
        "`api` mode (default): asks Orca Cloud for a pairing code and returns `pairing` "
        "(`user_code`, `verification_uri_complete`, `expires_at`). Approve that code in your "
        "Orca Cloud account; laminus polls, stores the read-only token pair and runs the first "
        "sync. `GET /api/orca-cloud/status` shows progress and `pairing_error`.\n\n"
        "`gui` mode: starts OrcaSlicer's own window on a private display and shares it through the "
        "browser at `/orca-cloud/login`. Click **Login / Register** in that window and sign "
        "in as on the desktop. The session closes on its own once Orca has stored the "
        "sign-in and finished its first pull (or after 15 minutes)."
    ),
)
async def orca_cloud_login_start(request: Request):
    _require_cloud()
    if ORCA_CLOUD_MODE == "api":
        if orca_cloud.status()["state"] == "syncing":
            raise HTTPException(status_code=409, detail="Orca Cloud is busy (syncing).")
        try:
            return await orca_cloud.start_pairing(instance_url=str(request.base_url).rstrip("/"))
        except CloudError as e:
            raise HTTPException(status_code=502, detail=str(e))
    if not os.path.isfile(os.path.join(NOVNC_DIR, "vnc.html")):
        raise HTTPException(status_code=501, detail=f"noVNC is not installed ({NOVNC_DIR}).")
    try:
        st = await orca_cloud.start_login()
    except RuntimeError as e:
        raise HTTPException(status_code=409, detail=str(e))
    except FileNotFoundError as e:
        raise HTTPException(status_code=501, detail=f"Missing program for sign-in session: {e.filename}")
    return {**st, "viewer_url": f"/orca-cloud/login?t={orca_cloud.login_token()}"}


@app.post("/api/orca-cloud/login/stop", tags=["orca-cloud"], summary="Close the sign-in session")
async def orca_cloud_login_stop():
    _require_cloud()
    return await orca_cloud.stop_login()


@app.post(
    "/api/orca-cloud/signout",
    tags=["orca-cloud"],
    summary="Forget the Orca Cloud session and its synced presets",
    description=(
        "Deletes the stored session and the `orca-cloud/<account>/` preset folders. "
        "Nothing outside those is touched; the cloud account itself is not changed."
    ),
)
async def orca_cloud_signout():
    _require_cloud()
    return await orca_cloud.sign_out()


@app.get("/orca-cloud/login", response_class=HTMLResponse, include_in_schema=False)
async def orca_cloud_login_page(t: str = ""):
    _require_cloud()
    if ORCA_CLOUD_MODE != "gui":
        return RedirectResponse("/#orca-cloud")
    from urllib.parse import quote as _quote
    return HTMLResponse(_ORCA_LOGIN_PAGE.replace("__VNC_TOKEN__", _quote(t, safe="")))


@app.get("/orca-cloud/novnc/{path:path}", include_in_schema=False)
async def orca_cloud_novnc_static(path: str):
    _require_cloud()
    root = os.path.realpath(NOVNC_DIR)
    target = os.path.realpath(os.path.join(root, path or "vnc.html"))
    if not target.startswith(root + os.sep) or not os.path.isfile(target):
        raise HTTPException(status_code=404, detail="Not found")
    return FileResponse(target)


@app.websocket("/orca-cloud/vnc-ws")
async def orca_cloud_vnc_ws(ws: WebSocket):
    """Bridge noVNC's websocket to the sign-in session's VNC server (localhost only).

    The viewer shows Orca's whole window (file dialogs included) and carries what the owner
    types to sign in, so it needs more than "can reach laminus": the one-time token handed
    out by login/start, and a same-origin browser (CORS is open on the HTTP API, and
    browsers send Origin on cross-site websocket upgrades)."""
    import secrets as _secrets
    from urllib.parse import urlparse as _urlparse
    token = orca_cloud.login_token()
    given = ws.query_params.get("t", "")
    origin = ws.headers.get("origin")
    same_origin = origin is None or _urlparse(origin).netloc == ws.headers.get("host", "")
    if (not ORCA_CLOUD_ENABLED or token is None or not same_origin
            or not _secrets.compare_digest(given, token)):
        await ws.close(code=1008)
        return
    proto = ws.headers.get("sec-websocket-protocol", "")
    await ws.accept(subprotocol="binary" if "binary" in proto else None)
    try:
        reader, writer = await asyncio.open_connection("127.0.0.1", orca_cloud.vnc_port)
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
  try{const r=await fetch('/api/orca-cloud/status');const s=await r.json();const el=document.getElementById('state');
    if(!s.login){ if(s.connected){el.textContent='signed in - '+Object.values(s.profile_counts).reduce((a,b)=>a+b,0)+' presets synced';el.className='ok';
        document.getElementById('vnc').remove(); setTimeout(()=>{location.href='/#orca-cloud'},2500); return;}
      el.textContent='session closed'; return;}
  }catch(e){}
  setTimeout(poll,2000);
}
async function stopIt(){await fetch('/api/orca-cloud/login/stop',{method:'POST'});location.href='/#orca-cloud';}
poll();
</script></body></html>
"""

from app import api_v1 as _api_v1  # noqa: E402  (installs /api/v1 once every legacy route exists)
_api_v1.install(app, sys.modules[__name__])
