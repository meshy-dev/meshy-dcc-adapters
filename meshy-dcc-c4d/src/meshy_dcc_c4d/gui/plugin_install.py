"""Install the Meshy DCC plugin into Cinema 4D's user plugin folders.

``meshy-dcc-c4d install --gui`` copies ``c4d_plugin/meshy_dcc_c4d.pyp`` into
``<preferences>/plugins/meshy_dcc_c4d/`` with a ``sidecar.json`` naming this
package's Python, so the next Cinema 4D start loads the plugin and the plugin
starts the sidecar.

Where the preferences are: Cinema 4D keeps one folder per installation,
``<install folder name>_<8 hex digits>``, under ``%APPDATA%\\Maxon`` on Windows
and ``~/Library/Preferences/Maxon`` on macOS. c4dpy, Commandline, Team Render
and the Agent use the same name with a further suffix (``_p``, ``_x``, ``_c``,
``_s``, ``_m``); those are left alone. ``--dcc-path`` narrows the choice to
the folders of that installation; without it every Cinema 4D preferences
folder gets the plugin. ``MESHY_DCC_C4D_PLUGINS_DIR`` (or ``--plugins-dir``)
names the plugin folder directly, for tests and for a plugin path given to
Cinema 4D with ``g_additionalModulePath``.

Each installed folder carries ``install-receipt.json``; the list of installed
folders is also kept in ``<state>/gui-plugin.json`` so ``uninstall --gui``
finds a folder given with ``--plugins-dir``. Uninstall removes only folders
whose receipt says this adapter wrote them; with ``--plugins-dir``,
``MESHY_DCC_C4D_PLUGINS_DIR`` or ``--dcc-path`` it removes only the plugin in
the folder they name.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import sys
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any, Iterable, Mapping, Optional

from ..__version__ import __version__

OWNER = "meshy-dcc-c4d"
PLUGIN_FOLDER = "meshy_dcc_c4d"
PLUGIN_FILE = "meshy_dcc_c4d.pyp"
SIDECAR_FILE = "sidecar.json"
RECEIPT_FILE = "install-receipt.json"
CENTRAL_RECEIPT = "gui-plugin.json"
PLUGINS_DIR_ENV = "MESHY_DCC_C4D_PLUGINS_DIR"
PREFS_ROOT_ENV = "MESHY_DCC_C4D_PREFS_ROOT"
STATE_ENV = "MESHY_DCC_C4D_STATE_DIR"
PLUGIN_SOURCE = Path(__file__).resolve().parents[1] / "c4d_plugin" / PLUGIN_FILE
_WINDOWS = os.name == "nt"
_PREFS_NAME = re.compile(r"^(?P<install>.+)_(?P<hash>[0-9A-Fa-f]{8})$")
# "Maxon Cinema 4D R21", "CINEMA 4D R20": releases before R23 run Python 2.7.
_OLD_RELEASE = re.compile(r"\b[RS](?P<release>\d{2})\b", re.I)


class PluginInstallError(RuntimeError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def plugin_id() -> int:
    text = PLUGIN_SOURCE.read_text(encoding="utf-8")
    match = re.search(r"^PLUGIN_ID = (\d+)$", text, re.M)
    return int(match.group(1)) if match else 0


def default_prefs_root(environ: Optional[Mapping[str, str]] = None) -> Optional[Path]:
    source = os.environ if environ is None else environ
    configured = source.get(PREFS_ROOT_ENV, "").strip()
    if configured:
        return Path(configured).expanduser()
    if _WINDOWS:
        appdata = source.get("APPDATA", "").strip()
        return Path(appdata) / "Maxon" if appdata else None
    if sys.platform == "darwin":
        home = source.get("HOME", "").strip()
        return (Path(home) if home else Path.home()) / "Library" / "Preferences" / "Maxon"
    return None


def _before_r23(install: str) -> bool:
    match = _OLD_RELEASE.search(install)
    return match is not None and int(match.group("release")) < 23


def is_gui_prefs_folder(path: Path, wanted: Optional[str] = None) -> bool:
    """A Cinema 4D GUI preferences folder: ``<install>_<8 hex>`` with Cinema 4D's own layout."""
    match = _PREFS_NAME.fullmatch(path.name)
    if not match or path.is_symlink() or not path.is_dir():
        return False
    install = match.group("install")
    if _before_r23(install) or not (path / "prefs").is_dir():
        return False
    # On first launch Cinema 4D can create just prefs. For a custom install
    # name, require either an explicit match or the established GUI layout.
    if wanted is not None:
        return install.casefold() == wanted.casefold()
    if re.search(r"\bCinema 4D\b", install, re.I):
        return True
    return (path / "plugins").is_dir() or (path / "library").is_dir()


def install_folder_name(dcc_path: Path) -> str:
    """``Maxon Cinema 4D 2027`` for ``.../Maxon Cinema 4D 2027/Cinema 4D.exe``.

    On macOS the path may be the bundle (``.../Cinema 4D.app``) or, as Meshy
    DCC Core passes it, the binary inside it
    (``.../Cinema 4D.app/Contents/MacOS/Cinema 4D``).
    """
    path = Path(dcc_path)
    for item in (path, *path.parents):
        if item.suffix.lower() == ".app":
            return item.parent.name
    if path.suffix.lower() == ".exe" or path.name.lower() == "cinema 4d":
        path = path.parent
    return path.name


def discover_plugin_dirs(
    dcc_path: Optional[Path] = None,
    plugins_dir: Optional[Path] = None,
    environ: Optional[Mapping[str, str]] = None,
) -> list[Path]:
    """The ``plugins`` folders to install into, most specific source first."""
    source = os.environ if environ is None else environ
    explicit = plugins_dir or (
        Path(source[PLUGINS_DIR_ENV]) if source.get(PLUGINS_DIR_ENV, "").strip() else None
    )
    if explicit is not None:
        return [Path(explicit).expanduser().absolute()]
    root = default_prefs_root(source)
    if root is None or not root.is_dir():
        return []
    wanted = install_folder_name(dcc_path) if dcc_path is not None else None
    folders = sorted(item for item in root.iterdir() if is_gui_prefs_folder(item, wanted))
    return [item / "plugins" for item in folders]


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _read_json(path: Path) -> Optional[dict[str, Any]]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return payload if isinstance(payload, dict) else None


def _write_json(path: Path, payload: Mapping[str, Any]) -> None:
    descriptor, temporary = tempfile.mkstemp(prefix=".%s." % path.name, dir=str(path.parent))
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            stream.write(json.dumps(payload, indent=2, sort_keys=True) + "\n")
        os.replace(temporary, str(path))
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise


def owned(folder: Path) -> bool:
    receipt = _read_json(folder / RECEIPT_FILE) or {}
    return receipt.get("owner") == OWNER


def state_root(
    environ: Optional[Mapping[str, str]] = None, override: Optional[Path] = None
) -> Path:
    if override is not None:
        return Path(override).expanduser().absolute()
    from ..install import _default_state_root

    return _default_state_root(dict(os.environ if environ is None else environ))


def sidecar_argv(python: Optional[Path] = None) -> list[str]:
    return [str(Path(python or sys.executable).absolute()), "-I", "-m", "meshy_dcc_c4d"]


def _place(target: Path, python: Optional[Path]) -> dict[str, Any]:
    """Write the plugin folder next to *target* and swap it in."""
    parent = target.parent
    parent.mkdir(parents=True, exist_ok=True)
    incoming = parent / (".%s.%s" % (PLUGIN_FOLDER, uuid.uuid4().hex[:8]))
    incoming.mkdir()
    try:
        shutil.copyfile(str(PLUGIN_SOURCE), str(incoming / PLUGIN_FILE))
        argv = sidecar_argv(python)
        _write_json(incoming / SIDECAR_FILE, {"schema_version": 1, "argv": argv})
        receipt = {
            "schema_version": 1,
            "owner": OWNER,
            "adapter_version": __version__,
            "plugin_id": plugin_id(),
            "installed_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "files": {
                name: _sha256(incoming / name) for name in (PLUGIN_FILE, SIDECAR_FILE)
            },
            "sidecar_argv": argv,
        }
        _write_json(incoming / RECEIPT_FILE, receipt)
        previous = None
        if target.exists():
            previous = parent / (".%s.old.%s" % (PLUGIN_FOLDER, uuid.uuid4().hex[:8]))
            os.replace(str(target), str(previous))
        try:
            os.replace(str(incoming), str(target))
        except BaseException:
            if previous is not None:
                os.replace(str(previous), str(target))
            raise
        if previous is not None:
            shutil.rmtree(previous, ignore_errors=True)
        return receipt
    finally:
        if incoming.exists():
            shutil.rmtree(incoming, ignore_errors=True)


def install_gui(
    *,
    execute: bool,
    dcc_path: Optional[Path] = None,
    plugins_dir: Optional[Path] = None,
    python: Optional[Path] = None,
    environ: Optional[Mapping[str, str]] = None,
    state_dir: Optional[Path] = None,
) -> dict[str, Any]:
    targets = [
        folder / PLUGIN_FOLDER for folder in discover_plugin_dirs(dcc_path, plugins_dir, environ)
    ]
    if not targets:
        raise PluginInstallError(
            "prefs_not_found",
            "No Cinema 4D preferences folder was found%s. Start Cinema 4D once so it creates "
            "one, then install again, or pass --plugins-dir."
            % (" for %s" % dcc_path if dcc_path else ""),
        )
    for target in targets:
        if target.is_symlink() or (target.exists() and not owned(target)):
            raise PluginInstallError(
                "foreign_plugin",
                "%s exists and was not installed by %s; remove it first" % (target, OWNER),
            )
    result: dict[str, Any] = {
        "status": "ok" if execute else "planned",
        "operation": "install",
        "mode": "gui",
        "dcc_type": "c4d",
        "adapter_version": __version__,
        "plugin_id": plugin_id(),
        "plugin_folders": [str(target) for target in targets],
        "files": [PLUGIN_FILE, SIDECAR_FILE, RECEIPT_FILE],
        "sidecar_argv": sidecar_argv(python),
        "next_steps": ["Restart Cinema 4D so it loads the plugin."],
    }
    if not execute:
        return result
    receipts = [_place(target, python) for target in targets]
    root = state_root(environ, state_dir)
    root.mkdir(parents=True, exist_ok=True)
    central = _read_json(root / CENTRAL_RECEIPT) or {}
    known = [str(item) for item in central.get("plugin_folders") or [] if isinstance(item, str)]
    for target in targets:
        if str(target) not in known:
            known.append(str(target))
    _write_json(
        root / CENTRAL_RECEIPT,
        {
            "schema_version": 1,
            "owner": OWNER,
            "adapter_version": __version__,
            "plugin_folders": known,
        },
    )
    result["receipt"] = str(root / CENTRAL_RECEIPT)
    result["plugin_sha256"] = receipts[0]["files"][PLUGIN_FILE]
    return result


def _installed_folders(
    dcc_path: Optional[Path],
    plugins_dir: Optional[Path],
    environ: Optional[Mapping[str, str]],
    state_dir: Optional[Path] = None,
) -> list[Path]:
    source = os.environ if environ is None else environ
    candidates: list[Path] = []
    # A named folder or installation narrows the removal to it; only without
    # one does the list of every installed folder count.
    named = (
        plugins_dir is not None
        or dcc_path is not None
        or bool(source.get(PLUGINS_DIR_ENV, "").strip())
    )
    if not named:
        central = _read_json(state_root(environ, state_dir) / CENTRAL_RECEIPT) or {}
        candidates.extend(
            Path(item) for item in central.get("plugin_folders") or [] if isinstance(item, str)
        )
    candidates.extend(
        folder / PLUGIN_FOLDER for folder in discover_plugin_dirs(dcc_path, plugins_dir, environ)
    )
    unique: list[Path] = []
    for item in candidates:
        if item not in unique and item.is_dir() and not item.is_symlink() and owned(item):
            unique.append(item)
    return unique


def uninstall_gui(
    *,
    execute: bool,
    dcc_path: Optional[Path] = None,
    plugins_dir: Optional[Path] = None,
    environ: Optional[Mapping[str, str]] = None,
    state_dir: Optional[Path] = None,
) -> dict[str, Any]:
    folders = _installed_folders(dcc_path, plugins_dir, environ, state_dir)
    result: dict[str, Any] = {
        "status": "ok" if execute else "planned",
        "operation": "uninstall",
        "mode": "gui",
        "dcc_type": "c4d",
        "plugin_folders": [str(folder) for folder in folders],
        "next_steps": ["Restart Cinema 4D to unload the plugin."] if folders else [],
    }
    if not execute:
        return result
    for folder in folders:
        shutil.rmtree(folder)
    root = state_root(environ, state_dir)
    central_path = root / CENTRAL_RECEIPT
    central = _read_json(central_path)
    if central is not None:
        remaining = [
            item
            for item in central.get("plugin_folders") or []
            if isinstance(item, str) and Path(item).is_dir() and owned(Path(item))
        ]
        if remaining:
            central["plugin_folders"] = remaining
            _write_json(central_path, central)
        else:
            central_path.unlink()
    return result


def installed_folders(paths: Iterable[Path]) -> list[str]:
    return [str(path) for path in paths if (path / RECEIPT_FILE).is_file()]
