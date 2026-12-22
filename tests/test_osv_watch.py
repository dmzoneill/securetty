"""Tests for osv-watch.sh lockfile hashing (SonarCloud shell:S4790)."""

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT_PATHS = [
    ROOT / "osv-scanner" / "scripts" / "osv-watch.sh",
    ROOT / "roles" / "containers" / "files" / "osv-watch.sh",
]


def test_osv_watch_copies_stay_identical_and_use_sha256sum() -> None:
    """Both osv-watch.sh copies must match and hash lockfiles with sha256sum."""
    contents = [path.read_text(encoding="utf-8") for path in SCRIPT_PATHS]
    assert contents[0] == contents[1]
    assert contents[0].startswith("#!/bin/bash\n")
    assert "set -euo pipefail" in contents[0]
    assert "md5sum" not in contents[0]
    assert 'hash=$(sha256sum "$lockfile"' in contents[0]
