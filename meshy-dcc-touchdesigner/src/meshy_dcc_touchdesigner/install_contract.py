"""Exit codes and schema versions shared by the installer's reports."""

from __future__ import annotations

from importlib.metadata import PackageNotFoundError, version

import meshy_dcc_core as _core

EXIT_OK = _core.INSTALL_EXIT_OK
EXIT_PREFLIGHT = _core.INSTALL_EXIT_PREFLIGHT
EXIT_ACQUIRE = _core.INSTALL_EXIT_ACQUIRE
EXIT_INSTALL = _core.INSTALL_EXIT_INSTALL
EXIT_VERIFY = _core.INSTALL_EXIT_VERIFY
EXIT_REQUIRES_RESTART = _core.INSTALL_EXIT_REQUIRES_RESTART

# The `schema_version` of every report, the `const` the published Install SOP
# schema pins (tests/test_install_lifecycle.py checks it against the core).
SCHEMA_VERSION = 1

# The install receipt is this adapter's own file format, versioned on its own.
RECEIPT_SCHEMA_VERSION = 1

LIFECYCLE_VERBS = {"install", "status", "verify", "uninstall", "upgrade"}


class InstallFailure(ValueError):
    def __init__(self, exit_code: int, stage: str, reason: str):
        super().__init__(reason)
        self.exit_code = exit_code
        self.stage = stage
        self.reason = reason


def empty_verify() -> dict[str, object]:
    return {"directly_usable": False, "failure_stage": None, "failure_reason": None}


def runtime_core_version() -> str:
    try:
        return version("meshy-dcc-core")
    except PackageNotFoundError:
        return "unavailable"
