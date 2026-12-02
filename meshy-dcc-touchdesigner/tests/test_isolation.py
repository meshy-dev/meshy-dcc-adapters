"""Running the tests with no isolation variables at all must not write to the user's folders."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).parents[1]


@pytest.mark.parametrize("pass_locations", [False, True], ids=["no-variables", "passed-in-variables"])
def test_the_suite_leaves_the_real_home_and_passed_in_locations_alone(tmp_path, pass_locations):
    real_home = tmp_path / "real-home"
    real_home.mkdir()
    passed_in = tmp_path / "passed-in"
    environment = {
        name: value
        for name, value in os.environ.items()
        if not name.startswith(("MESHY_DCC_", "XDG_")) and name not in ("HOME", "USERPROFILE", "CFFIXED_USER_HOME")
    }
    environment.update(
        HOME=str(real_home),
        USERPROFILE=str(real_home),
        CFFIXED_USER_HOME=str(real_home),
        PYTHONPATH=os.pathsep.join([str(ROOT / "src"), str(ROOT)]),
    )
    if pass_locations:
        environment.update(
            MESHY_DCC_DATA_DIR=str(passed_in / "data"),
            MESHY_DCC_REGISTRY_DIR=str(passed_in / "registry"),
            MESHY_DCC_TOUCHDESIGNER_INTEGRATION_ROOT=str(passed_in / "integration"),
            MESHY_DCC_TOUCHDESIGNER_BOOTSTRAP_ERROR_LOG=str(passed_in / "bootstrap.jsonl"),
        )

    completed = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-q",
            "-p",
            "no:cacheprovider",
            "tests/test_server.py::TestTouchDesignerMcpServerBasic::test_instantiation",
            "tests/test_server.py::TestServerLifecycle::test_start_and_stop",
            "tests/test_install_lifecycle.py::test_install_stages_bootstrap_and_receipt_idempotently",
        ],
        cwd=ROOT,
        env=environment,
        capture_output=True,
        text=True,
        timeout=300,
        check=False,
    )

    assert completed.returncode == 0, completed.stdout[-2000:] + completed.stderr[-2000:]
    assert "3 passed" in completed.stdout
    assert sorted(str(path.relative_to(real_home)) for path in real_home.rglob("*")) == []
    assert not passed_in.exists()
