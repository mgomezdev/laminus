"""`orcaslicer_version` in /api/v1/health comes from parsing `orcaslicer --version` output."""
import pytest

from app.main import parse_orcaslicer_version


@pytest.mark.parametrize("output, expected", [
    # OrcaSlicer 2.5.x has no --version flag: error line, then help whose banner names the release.
    ("Invalid option --version\n\nOrcaSlicer-2.5.1:\n --allow-newer-file  Allow 3MF ...\n", "OrcaSlicer-2.5.1"),
    ("OrcaSlicer-2.4.0-mock\n", "OrcaSlicer-2.4.0-mock"),
    ("OrcaSlicer 2.3.1-beta\nother\n", "OrcaSlicer 2.3.1-beta"),
    ("Invalid option --version\n", None),
    ("", None),
])
def test_parse_orcaslicer_version(output, expected):
    assert parse_orcaslicer_version(output) == expected
