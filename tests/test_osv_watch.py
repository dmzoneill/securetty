"""Tests for osv-watch.sh lockfile hashing (SonarCloud shell:S4790)."""

import hashlib
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT_PATHS = [
    ROOT / "osv-scanner" / "scripts" / "osv-watch.sh",
    ROOT / "roles" / "containers" / "files" / "osv-watch.sh",
]


def _extract_scan_all() -> str:
    """Extract the scan_all function body from osv-watch.sh."""
    script_text = SCRIPT_PATHS[0].read_text(encoding="utf-8")
    return script_text[
        script_text.index("scan_all() {") : script_text.index("# Initial scan")
    ]


def test_osv_watch_copies_stay_identical_and_use_sha256sum() -> None:
    """Both osv-watch.sh copies must match, parse cleanly, and use sha256sum."""
    contents = [path.read_text(encoding="utf-8") for path in SCRIPT_PATHS]
    assert contents[0] == contents[1]
    assert "md5sum" not in contents[0]
    assert "sha256sum" in contents[0]

    for path in SCRIPT_PATHS:
        res = subprocess.run(
            ["bash", "-n", str(path)],
            capture_output=True,
            text=True,
            check=False,
        )
        assert res.returncode == 0, res.stderr


def test_scan_all_records_sha256_lockfile_hash_and_skips_unchanged(
    tmp_path: Path,
) -> None:
    """scan_all hashes lockfiles with SHA-256 and skips rescanning unchanged files."""
    scan_dir = tmp_path / "scan"
    results_dir = tmp_path / "results"
    bin_dir = tmp_path / "bin"
    for directory in (scan_dir, results_dir, bin_dir):
        directory.mkdir()

    lockfile = scan_dir / "requirements.txt"
    lockfile.write_text("requests==2.32.3\n", encoding="utf-8")
    expected_hash = hashlib.sha256(lockfile.read_bytes()).hexdigest()

    call_log = tmp_path / "osv-calls.log"
    stub_osv = bin_dir / "osv-scanner"
    stub_osv.write_text(f'#!/bin/bash\necho "$@" >> "{call_log}"\n', encoding="utf-8")
    stub_osv.chmod(0o700)

    harness = tmp_path / "run_scan.sh"
    harness.write_text(
        "#!/bin/bash\n"
        "set -euo pipefail\n"
        f'export PATH="{bin_dir}:$PATH"\n'
        f'SCAN_DIRS="{scan_dir}"\n'
        f'RESULTS_DIR="{results_dir}"\n'
        'LOG="$RESULTS_DIR/osv-scanner.log"\n'
        'HASH_FILE="$RESULTS_DIR/.osv-hashes"\n'
        'touch "$LOG" "$RESULTS_DIR/alerts.log" "$HASH_FILE"\n'
        f"{_extract_scan_all()}\n"
        "scan_all\n"
        "scan_all\n",
        encoding="utf-8",
    )

    res = subprocess.run(
        ["bash", str(harness)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 0, res.stdout + res.stderr

    hashes = (results_dir / ".osv-hashes").read_text(encoding="utf-8").splitlines()
    assert hashes == [f"lock:{lockfile}:{expected_hash}"]
    assert len(call_log.read_text(encoding="utf-8").splitlines()) == 1
