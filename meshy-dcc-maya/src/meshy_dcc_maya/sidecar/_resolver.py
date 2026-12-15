"""Find a sidecar executable using only the standard library at plug-in startup."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

__all__ = [
    "ENV_SIDECAR_BINARY",
    "SidecarBinaryError",
    "resolve_sidecar_binary",
]

ENV_SIDECAR_BINARY = "MESHY_DCC_SERVER_BIN"


class SidecarBinaryError(RuntimeError):
    """Raised when no sidecar executable can be located."""


def _supports_sidecar(binary: Path) -> bool:
    # Ask for the actual subcommand. A client-only CLI can still report a version.
    try:
        result = subprocess.run(
            [str(binary), "sidecar", "--help"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            env=dict(os.environ, MESHY_DCC_LEAVE_STAGED_UPDATE="1"),
            timeout=3,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return result.returncode == 0 and b"--host-rpc" in result.stdout


def resolve_sidecar_binary() -> Path:
    """Prefer an explicit override, then a desktop CLI, legacy executable or wheel."""
    probed: list[str] = []
    override = os.environ.get(ENV_SIDECAR_BINARY)
    if override:
        candidate = Path(override).expanduser()
        if candidate.is_file():
            return candidate
        raise SidecarBinaryError(f"Explicit {ENV_SIDECAR_BINARY} override is not a file: {override}")

    suffix = ".exe" if sys.platform == "win32" else ""
    directories = dict.fromkeys(Path(item.strip('"')) for item in os.get_exec_path() if item)
    local_appdata = os.environ.get("LOCALAPPDATA")
    if sys.platform == "win32" and local_appdata and Path(local_appdata).is_absolute():
        directories[Path(local_appdata) / "meshy-dcc" / "bin"] = None
    for name in ("meshy-dcc", "meshy-dcc-server"):
        for directory in directories:
            binary = directory / (name + suffix)
            if not binary.is_file() or not os.access(binary, os.X_OK):
                continue
            if name == "meshy-dcc-server" or _supports_sidecar(binary):
                return binary.absolute()
            probed.append(f"{binary} does not support sidecar")
    probed.append("no usable meshy-dcc or meshy-dcc-server on PATH")

    try:
        from meshy_dcc_server import binary_path  # type: ignore[import-not-found]

        candidate = Path(binary_path())
        if candidate.is_file():
            return candidate
        probed.append(f"meshy_dcc_server.binary_path()={candidate} (not a file)")
    except ImportError as exc:
        probed.append(f"meshy_dcc_server package not importable ({exc})")
    except FileNotFoundError as exc:
        # binary_path() itself raises this when its own search fails;
        # forward the message for diagnostics.
        probed.append(f"meshy_dcc_server.binary_path() raised: {exc}")

    raise SidecarBinaryError(
        "Could not locate a sidecar executable. Probed:\n  - "
        + "\n  - ".join(probed)
        + f"\nInstall the desktop meshy-dcc CLI or set {ENV_SIDECAR_BINARY} to a sidecar executable."
    )
