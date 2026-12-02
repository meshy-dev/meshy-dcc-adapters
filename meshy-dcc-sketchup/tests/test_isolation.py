"""Running the tests with no isolation variables at all must not write to the user's folders."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).parents[1]

# These construct a server (a log, a jobs database and a skills folder) or run
# the installer in a subprocess.
_WRITING_TESTS = (
    "tests/test_safe_stop.py::test_server_start_attaches_the_safe_stop",
    "tests/test_safe_stop.py::test_endpoint_answers_over_http",
    "tests/test_install_package.py::test_files_only_package_install_exits_zero_and_records_a_direct_launch",
)


def test_core_folders_resolve_inside_the_test_folder(tmp_path):
    from meshy_dcc_core import get_data_dir, get_log_dir

    for folder in (get_log_dir(), get_data_dir(), str(Path.home())):
        assert str(Path(folder).resolve()).startswith(str(tmp_path.resolve())), folder


def test_outside_sketchup_variables_are_dropped():
    assert not [name for name in os.environ if name.startswith("MESHY_DCC_SKETCHUP_")]
    assert "MESHY_DCC_INSTALL_PYTHON" not in os.environ


@pytest.mark.parametrize(
    "pass_locations", [False, True], ids=["no-variables", "passed-in-variables"]
)
def test_the_suite_leaves_the_real_home_and_passed_in_locations_alone(tmp_path, pass_locations):
    real_home = tmp_path / "real-home"
    real_home.mkdir()
    passed_in = tmp_path / "passed-in"
    environment = {
        name: value
        for name, value in os.environ.items()
        if not name.startswith(("MESHY_DCC_", "XDG_"))
        and name not in ("HOME", "USERPROFILE", "CFFIXED_USER_HOME")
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
            MESHY_DCC_LOG_DIR=str(passed_in / "log"),
            MESHY_DCC_REGISTRY_DIR=str(passed_in / "registry"),
            MESHY_DCC_SKETCHUP_BRIDGE_PORT="1",
            MESHY_DCC_INSTALL_PYTHON=str(passed_in / "python"),
        )

    completed = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", *_WRITING_TESTS],
        cwd=ROOT,
        env=environment,
        capture_output=True,
        text=True,
        timeout=300,
        check=False,
    )

    # Non-zero also when a test id is missing or nothing ran.
    assert completed.returncode == 0, completed.stdout[-2000:] + completed.stderr[-2000:]
    assert sorted(str(path.relative_to(real_home)) for path in real_home.rglob("*")) == []
    assert not passed_in.exists()
