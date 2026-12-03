"""Where TouchDesigner and the adapter payload are, checked before anything is written."""

from __future__ import annotations

import json
import os
import plistlib
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Optional

from .__version__ import __version__
from ._core_compat import MIN_CORE_VERSION, _release_tuple
from .install_contract import EXIT_PREFLIGHT, InstallFailure

ENV_PATH = "MESHY_DCC_TOUCHDESIGNER_PATH"
ENV_VERSION = "MESHY_DCC_TOUCHDESIGNER_VERSION"
ENV_DEV_PYTHON = "MESHY_DCC_INSTALL_PYTHON"
MACOS_DEFAULT = Path("/Applications/TouchDesigner.app")
MINIMUM_YEAR = 2025
# Install folders such as "TouchDesigner.2025.30060"; the app bundle reports "2025.30060" or "2025.30060.0".
_PATH_VERSION = re.compile(r"TouchDesigner[. _-]*(20\d{2}\.\d+)", re.IGNORECASE)
_BUNDLE_VERSION = re.compile(r"^(20\d{2}\.\d+(?:\.\d+)?)$")


def resolve_touchdesigner(value: Optional[Path]) -> Path:
    configured = value
    if configured is None and os.environ.get(ENV_PATH):
        configured = Path(os.environ[ENV_PATH])
    if configured is None:
        discovered = shutil.which("TouchDesigner.exe") or shutil.which("TouchDesigner")
        if discovered:
            configured = Path(discovered)
        elif sys.platform == "darwin" and MACOS_DEFAULT.is_dir():
            configured = MACOS_DEFAULT
    if configured is None:
        raise InstallFailure(EXIT_PREFLIGHT, "host", "TouchDesigner was not found; pass --dcc-path")
    resolved = configured.expanduser().resolve()
    if resolved.is_dir():
        candidates = (
            resolved / "bin" / "TouchDesigner.exe",
            resolved / "Contents" / "MacOS" / "TouchDesigner",
        )
        resolved = next((candidate for candidate in candidates if candidate.is_file()), resolved)
    if not resolved.is_file():
        raise InstallFailure(EXIT_PREFLIGHT, "host", f"TouchDesigner executable not found: {resolved}")
    return resolved


def _bundle_version(executable: Path) -> Optional[str]:
    application = next((parent for parent in executable.parents if parent.suffix.lower() == ".app"), None)
    plist_path = application / "Contents" / "Info.plist" if application is not None else None
    if plist_path is None or not plist_path.is_file():
        return None
    try:
        with plist_path.open("rb") as stream:
            metadata = plistlib.load(stream)
    except (OSError, plistlib.InvalidFileException, ValueError):
        return None
    for key in ("CFBundleShortVersionString", "CFBundleVersion"):
        match = _BUNDLE_VERSION.match(str(metadata.get(key) or "").strip())
        if match:
            return match.group(1)
    return None


def touchdesigner_version(executable: Path) -> Optional[str]:
    """The ``year.build`` release, or None when neither the bundle nor the path names one.

    TouchDesigner older than 2025 is refused. An unknown version is allowed (a
    Windows install in the default folder carries none in its path); the
    installer says so in its report.
    """
    configured = os.environ.get(ENV_VERSION, "").strip()
    version_value = None
    if configured:
        match = _BUNDLE_VERSION.match(configured) or _PATH_VERSION.search(configured)
        if match is None:
            raise InstallFailure(EXIT_PREFLIGHT, "host_version", f"{ENV_VERSION} is not a TouchDesigner release")
        version_value = match.group(1)
    else:
        version_value = _bundle_version(executable)
        if version_value is None:
            match = _PATH_VERSION.search(str(executable))
            version_value = match.group(1) if match else None
    if version_value is not None and int(version_value.split(".", 1)[0]) < MINIMUM_YEAR:
        raise InstallFailure(
            EXIT_PREFLIGHT, "host_version", f"TouchDesigner {MINIMUM_YEAR} or newer is required, found {version_value}"
        )
    return version_value


# ── the adapter payload ───────────────────────────────────────────────────────


def payload_dir() -> Path:
    """The folder holding this package; in a release package also ``meshy_dcc_core`` (links not followed)."""
    return Path(os.path.abspath(__file__)).parents[1]


def payload_problem(path: Path) -> Optional[str]:
    missing = [name for name in ("meshy_dcc_core", "meshy_dcc_touchdesigner") if not (path / name).is_dir()]
    if missing:
        return f"{path} does not hold {' and '.join(missing)}"
    return None


def bundled_payload() -> Path:
    payload = payload_dir()
    problem = payload_problem(payload)
    if problem is not None:
        raise InstallFailure(
            EXIT_PREFLIGHT,
            "payload",
            f"{problem}. Run the installer from the Meshy DCC package (bin/meshy-dcc-touchdesigner), "
            "or pass --python for a development install.",
        )
    return payload


def payload_import_check(adapter_path: str) -> dict[str, object]:
    problem = payload_problem(Path(adapter_path))
    if problem is not None:
        return {"success": False, "reason": problem}
    return {"success": True, "adapter_path": adapter_path}


# ── development installs into another Python ─────────────────────────────────


def resolve_dev_python(value: Optional[Path]) -> Optional[Path]:
    configured = value
    if configured is None and os.environ.get(ENV_DEV_PYTHON):
        configured = Path(os.environ[ENV_DEV_PYTHON])
    if configured is None:
        return None
    # Absolute but not resolved: a virtual environment's python is often a symlink to the base
    # interpreter, and following it would leave the environment (Python finds pyvenv.cfg next to
    # the path it was started from).
    python = Path(os.path.abspath(configured.expanduser()))
    if not python.is_file():
        raise InstallFailure(EXIT_PREFLIGHT, "python", f"Python interpreter not found: {python}")
    return python


def target_info(python: Path) -> dict[str, str]:
    code = (
        "import importlib.metadata as m, json, platform, sysconfig; "
        "print(json.dumps({'python_version': platform.python_version(), "
        "'meshy-dcc-core': m.version('meshy-dcc-core'), "
        "'meshy-dcc-touchdesigner': m.version('meshy-dcc-touchdesigner'), "
        "'site_packages': sysconfig.get_paths()['purelib']}))"
    )
    try:
        completed = subprocess.run([str(python), "-c", code], capture_output=True, text=True, timeout=15, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise InstallFailure(EXIT_PREFLIGHT, "python", str(exc)) from exc
    if completed.returncode:
        details = completed.stderr.strip().splitlines()
        raise InstallFailure(
            EXIT_PREFLIGHT,
            "python",
            details[-1] if details else "Target Python metadata query failed",
        )
    try:
        payload = json.loads(completed.stdout.strip())
    except json.JSONDecodeError as exc:
        raise InstallFailure(EXIT_PREFLIGHT, "python", "Invalid target Python metadata") from exc
    if not isinstance(payload, dict):
        raise InstallFailure(EXIT_PREFLIGHT, "python", "Target Python metadata must be an object")
    python_version = str(payload.get("python_version", ""))
    try:
        python_minor = tuple(int(item) for item in python_version.split(".")[:2])
    except ValueError:
        python_minor = ()
    if python_minor != (3, 11):
        raise InstallFailure(EXIT_PREFLIGHT, "python", "TouchDesigner 2025 requires Python 3.11")
    core_version = str(payload.get("meshy-dcc-core", ""))
    try:
        core_compatible = _release_tuple(core_version) >= _release_tuple(MIN_CORE_VERSION)
    except RuntimeError as exc:
        raise InstallFailure(
            EXIT_PREFLIGHT, "core", f"meshy-dcc-core has an invalid version: {core_version!r}"
        ) from exc
    if not core_compatible:
        raise InstallFailure(
            EXIT_PREFLIGHT,
            "core",
            f"meshy-dcc-core {core_version} is unsupported; {MIN_CORE_VERSION} or newer is required",
        )
    adapter_version = str(payload.get("meshy-dcc-touchdesigner", ""))
    if adapter_version != __version__:
        raise InstallFailure(
            EXIT_PREFLIGHT,
            "adapter",
            f"Target Python has meshy-dcc-touchdesigner {adapter_version}; installer is {__version__}",
        )
    site_packages_value = str(payload.get("site_packages", "")).strip()
    if not site_packages_value:
        raise InstallFailure(EXIT_PREFLIGHT, "python", "Target site-packages was not reported")
    site_packages = Path(site_packages_value).expanduser().resolve(strict=False)
    payload["site_packages"] = str(site_packages)
    return {str(key): str(item) for key, item in payload.items()}


def python_import_check(python: Path) -> dict[str, object]:
    if not python.is_file():
        return {"success": False, "reason": f"Python interpreter not found: {python}"}
    code = (
        "import meshy_dcc_touchdesigner, json; "
        "print(json.dumps({'success': True, 'version': meshy_dcc_touchdesigner.__version__}))"
    )
    try:
        completed = subprocess.run([str(python), "-c", code], capture_output=True, text=True, timeout=15, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {"success": False, "reason": str(exc)}
    if completed.returncode:
        details = completed.stderr.strip().splitlines()
        return {
            "success": False,
            "reason": details[-1] if details else "Target import failed",
        }
    try:
        payload = json.loads(completed.stdout.strip())
    except json.JSONDecodeError:
        return {"success": False, "reason": "Invalid target import response"}
    if not isinstance(payload, dict) or not payload.get("success"):
        return {"success": False, "reason": "Target import did not report success"}
    return payload
