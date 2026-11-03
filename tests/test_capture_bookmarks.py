"""scripts/capture_bookmarks.js against synthetic X responses (needs node)."""

import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_capture_snippet_keeps_bookmarks_only_and_detects_the_end():
    r = subprocess.run(
        [
            "node",
            str(REPO_ROOT / "tests" / "capture_bookmarks_check.mjs"),
            str(REPO_ROOT / "scripts" / "capture_bookmarks.js"),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert r.returncode == 0, r.stderr
    assert r.stdout.strip() == "ok"
