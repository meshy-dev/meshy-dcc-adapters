"""Keep every test away from the real home folder, registry, data folder and gateway.

Constructing or starting a server makes meshy_dcc_core write logs, a jobs
database, a local skills folder and registry entries under the home folder,
and take part in the gateway election on the default port. This runs before
any test module is imported: it drops every ``MESHY_DCC_*`` variable passed in
from outside and points home, data, registry, gateway and the integration
folder at a temporary folder. Each test then gets its own folders under
``tmp_path``.
"""

from __future__ import annotations

import atexit
import os
import shutil
import socket
import tempfile
from pathlib import Path

import pytest

_HOME_VARIABLES = ("HOME", "USERPROFILE", "CFFIXED_USER_HOME")
_XDG_VARIABLES = ("XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_CACHE_HOME", "XDG_STATE_HOME")
_LOCATION_VARIABLES = {
    "MESHY_DCC_DATA_DIR": "data",
    "MESHY_DCC_REGISTRY_DIR": "registry",
    "MESHY_DCC_GATEWAY_ADMIN_DB": "admin.sqlite",
    "MESHY_DCC_LOG_DIR": "logs",
    "MESHY_DCC_CHECKPOINT_DIR": "checkpoints",
    "MESHY_DCC_EMBEDDING_CACHE_DIR": "embeddings",
    "MESHY_DCC_SCRIPT_MATERIALIZATION_ROOT": "scripts",
    "MESHY_DCC_MARKETPLACE_INSTALL_ROOT": "marketplace",
    "MESHY_DCC_UPDATE_CACHE_DIR": "update-cache",
    "MESHY_DCC_INSTALL_CACHE": "install-catalog.json",
    "MESHY_DCC_TOUCHDESIGNER_INTEGRATION_ROOT": "touchdesigner-integration",
}


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def _isolated_environment(root: Path) -> dict[str, str]:
    environment = {name: str(root / "home") for name in _HOME_VARIABLES}
    environment.update({name: str(root / "xdg" / name.lower()) for name in _XDG_VARIABLES})
    environment.update({name: str(root / leaf) for name, leaf in _LOCATION_VARIABLES.items()})
    environment.update(MESHY_DCC_TELEMETRY="0", DO_NOT_TRACK="1")
    return environment


def _isolate_session() -> None:
    root = Path(tempfile.mkdtemp(prefix="meshy-dcc-touchdesigner-tests-"))
    atexit.register(shutil.rmtree, root, True)
    for name in [name for name in os.environ if name.startswith("MESHY_DCC_")]:
        del os.environ[name]
    os.environ.update(_isolated_environment(root))
    os.environ["MESHY_DCC_GATEWAY_PORT"] = str(_free_port())


_isolate_session()


@pytest.fixture(autouse=True)
def _isolated_folders(tmp_path, monkeypatch):
    """Fresh home, data, registry and integration folders for every test."""
    for name, value in _isolated_environment(tmp_path / ".isolated").items():
        monkeypatch.setenv(name, value)
