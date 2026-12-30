"""CI tiering: scripts/ci_gate.py and the workflow wiring it judges (.github/workflows/ci.yml)."""
import importlib.util
import json
import re
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "ci_gate.py"
spec = importlib.util.spec_from_file_location("ci_gate", SCRIPT)
ci_gate = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ci_gate)

JOBS = yaml.safe_load((ROOT / ".github" / "workflows" / "ci.yml").read_text())["jobs"]


def needs(**results):
    return {job.replace("_", "-"): {"result": r, "outputs": {}} for job, r in results.items()}


@pytest.mark.parametrize("base", ["develop", "feature/x"])
def test_a_non_release_pull_request_passes_with_skipped_jobs(base):
    assert ci_gate.failures(needs(changes="success", test="success", orca_desktop="skipped"), "pull_request", base) == {}


@pytest.mark.parametrize("event,base", [("pull_request", "main"), ("push", "")])
def test_a_release_pull_request_or_a_push_fails_on_a_skipped_job(event, base):
    got = ci_gate.failures(needs(changes="success", test="success", orca_desktop="skipped"), event, base)
    assert got == {"orca-desktop": "skipped"}


@pytest.mark.parametrize("base", ["develop", "main"])
@pytest.mark.parametrize("result", ["failure", "cancelled"])
def test_a_failed_or_cancelled_job_always_fails(base, result):
    assert ci_gate.failures(needs(changes="success", api_live=result), "pull_request", base) == {"api-live": result}


def test_the_path_filter_may_never_be_skipped():
    assert ci_gate.failures(needs(changes="skipped", test="skipped"), "pull_request", "develop") == {"changes": "skipped"}


@pytest.mark.parametrize("base,code", [("develop", 0), ("main", 1)])
def test_the_script_exit_code_follows_the_tier(base, code):
    env = {"RESULTS": json.dumps(needs(changes="success", orca_desktop="skipped")), "EVENT": "pull_request", "BASE_REF": base}
    assert subprocess.run([sys.executable, str(SCRIPT)], env=env, capture_output=True).returncode == code


def test_the_gate_needs_every_job_but_publish():
    assert sorted(JOBS["gate"]["needs"]) == sorted(job for job in JOBS if job not in ("gate", "publish"))


def test_the_gate_always_runs_and_reports_a_release_specific_name():
    assert JOBS["gate"]["if"] == "always()"
    assert JOBS["gate"]["name"] == "${{ github.event.pull_request.base.ref == 'main' && 'release-gate' || 'gate' }}"


def test_only_orca_desktop_is_path_gated_beyond_docs_only():
    gated = {job for job, j in JOBS.items() if "desktop" in str(j.get("if", ""))}
    assert gated == {"orca-desktop"}
    assert JOBS["orca-desktop"]["if"] == "needs.changes.outputs.code != 'false' && needs.changes.outputs.desktop != 'false'"
    assert JOBS["api-live"]["if"] == "needs.changes.outputs.code != 'false'"


DESKTOP = re.compile(JOBS["changes"]["steps"][1]["env"]["DESKTOP_PATHS"])


@pytest.mark.parametrize("path", [
    "Dockerfile", "docker-compose.yml", "entrypoint.sh", "scripts/orca-desktop.sh", "scripts/orca-desktop.py", "scripts/json-profiles.sh",
    "tests/test_orca_desktop_live.py", "tests/fixtures/orca_plugins/laminus_ci.py", ".github/workflows/ci.yml",
    "requirements.txt", "pytest.ini", "tests/conftest.py", ".dockerignore", ".gitattributes", ".env", "compose.yaml",
    "docker-compose.override.yml", "compose.override.yml", "docker-compose.ci.yml",
])
def test_desktop_paths_run_orca_desktop(path):
    assert DESKTOP.search(path)


@pytest.mark.parametrize("path", ["app/main.py", "app/routes/slicing.py", "tests/test_api_v1.py", "mock/server.py",
                                  "requirements-dev.txt", "scripts/export_openapi.py", "tests/test_pack_next.py"])
def test_other_paths_skip_orca_desktop_on_a_develop_pull_request(path):
    assert not DESKTOP.search(path)
