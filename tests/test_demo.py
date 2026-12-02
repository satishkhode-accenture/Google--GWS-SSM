"""The client demo still works end to end (demo/selftest.py walks every screen's decision through the API).

It runs in a subprocess because the demo stubs out the cloud modules for the whole process.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def test_the_demo_walkthrough_passes():
    done = subprocess.run(
        [sys.executable, str(ROOT / "demo" / "selftest.py")],
        capture_output=True, text=True, timeout=120, cwd=ROOT,
        env={**os.environ, "DEMO_DELAY": "0", "PYTHONPATH": str(ROOT / "src")},
    )
    assert done.returncode == 0, done.stdout + done.stderr
    assert "Demo self-test passed." in done.stdout
    assert "Traceback" not in done.stderr, done.stderr      # a case failing quietly inside a background run
