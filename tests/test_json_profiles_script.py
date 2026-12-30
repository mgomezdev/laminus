"""scripts/json-profiles.sh: vendor preset JSON is cached as one archive and read from local disk."""
import os
import subprocess
import tarfile
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "json-profiles.sh"
PRESET = "Elegoo/machine/Elegoo CC 0.4 nozzle.json"


@pytest.fixture
def env(tmp_path):
    """An install dir, a local dir, and a `curl` that serves a fake source tarball and logs each call."""
    source = tmp_path / "OrcaSlicer-9.9.9" / "resources" / "profiles" / PRESET
    source.parent.mkdir(parents=True)
    source.write_text('{"name": "from download"}')
    with tarfile.open(tmp_path / "source.tar.gz", "w:gz") as tar:
        tar.add(tmp_path / "OrcaSlicer-9.9.9", "OrcaSlicer-9.9.9")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    curl = bin_dir / "curl"
    curl.write_text(
        f'#!/bin/bash\necho "$@" >> "{tmp_path}/curl.log"\n[ -e "{tmp_path}/offline" ] && exit 6\n'
        f'while [ "$1" != "-o" ]; do shift; done\ncp "{tmp_path}/source.tar.gz" "$2"\n')
    curl.chmod(0o755)
    install = tmp_path / "install"
    install.mkdir()

    class Env:
        root, install_dir, local = tmp_path, install, tmp_path / "local"

        def run(self, version="9.9.9"):
            return subprocess.run(
                ["bash", str(SCRIPT), str(install), version, str(self.local)],
                env={**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}"}, capture_output=True, text=True)

        def downloads(self):
            log = tmp_path / "curl.log"
            return log.read_text().splitlines() if log.exists() else []

    return Env()


def test_first_start_leaves_one_archive_on_the_mount(env):
    assert env.run().returncode == 0
    assert (env.local / PRESET).read_text() == '{"name": "from download"}'
    assert [p.name for p in env.install_dir.iterdir()] == ["json-profiles.tar.gz"]
    assert env.downloads()[0].endswith("/refs/tags/v9.9.9")


def test_a_recreated_container_unpacks_the_archive_without_a_download(env):
    env.run()
    subprocess.run(["rm", "-rf", str(env.local)], check=True)
    assert env.run().returncode == 0
    assert (env.local / PRESET).is_file()
    assert len(env.downloads()) == 1


def test_a_restarted_container_reuses_the_unpacked_files(env):
    env.run()
    (env.install_dir / "json-profiles.tar.gz").unlink()
    assert env.run().returncode == 0
    assert len(env.downloads()) == 1


def test_a_new_version_replaces_the_unpacked_files(env):
    env.run()
    (env.local / "old.json").write_text("{}")
    (env.install_dir / "json-profiles.tar.gz").unlink()  # the entrypoint wipes the install dir on a version change
    assert env.run("9.9.10").returncode == 0
    assert not (env.local / "old.json").exists()
    assert (env.local / ".ready").read_text().strip() == "9.9.10"


def test_presets_unpacked_by_an_earlier_release_are_packed_offline(env):
    (env.root / "offline").touch()
    legacy = env.install_dir / "json-profiles" / PRESET
    legacy.parent.mkdir(parents=True)
    legacy.write_text('{"name": "from legacy"}')
    (env.install_dir / "json-profiles" / ".ready").touch()
    assert env.run().returncode == 0
    assert (env.local / PRESET).read_text() == '{"name": "from legacy"}'
    assert (env.install_dir / "json-profiles.tar.gz").is_file()


def test_a_failed_download_fails_and_leaves_nothing_behind(env):
    (env.root / "offline").touch()
    assert env.run().returncode != 0
    assert list(env.install_dir.iterdir()) == []
    assert not (env.local / ".ready").exists()
