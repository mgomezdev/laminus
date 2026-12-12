"""A slice OrcaSlicer refuses reports Orca's own reason (from result.json), not just
"returned non-zero"."""
import asyncio, json, os

import pytest

import app.main as m


def test_orca_result_error(tmp_path):
    assert m._orca_result_error(str(tmp_path)) is None
    (tmp_path / "result.json").write_text(json.dumps({"error_string": " Plate 1: bad \n", "return_code": -17}))
    assert m._orca_result_error(str(tmp_path)) == "Plate 1: bad"
    (tmp_path / "result.json").write_text("not json")
    assert m._orca_result_error(str(tmp_path)) is None
    (tmp_path / "result.json").write_text(json.dumps({"error_string": ""}))
    assert m._orca_result_error(str(tmp_path)) is None


class _FailingOrca:
    def __init__(self, outdir):
        self.outdir, self.returncode = outdir, None
        self.stdout = asyncio.StreamReader()
        self.stdout.feed_eof()

    async def wait(self):
        with open(os.path.join(self.outdir, "result.json"), "w") as f:
            json.dump({"error_string": "Plate 1: Cool Plate does not support filament 1"}, f)
        self.returncode = 255
        return 255


@pytest.mark.asyncio
async def test_failed_slice_reports_orca_reason(tmp_path, monkeypatch):
    out = tmp_path / "out"
    out.mkdir()
    src = tmp_path / "in.3mf"
    from tests.test_empty_plate_output import _project
    _project(src, [[(1, 50, 50)]])

    async def fake_exec(*argv, **kw):
        return _FailingOrca(str(out))

    monkeypatch.setattr(m.asyncio, "create_subprocess_exec", fake_exec)
    monkeypatch.setattr(m, "_save_jobs", lambda: None)
    monkeypatch.setattr(m, "_history_upsert", lambda *a, **k: None)
    logger = m.JobLogger("j1")
    monkeypatch.setitem(m.jobs, "j1", {"logger": logger, "status": "pending"})
    await m.run_orcaslicer_task("j1", str(src), str(out), geometry_only_retry=False)
    job = m.jobs["j1"]
    assert job["status"] == "failed"
    assert job["error"] == "OrcaSlicer: Plate 1: Cool Plate does not support filament 1"
