"""Set up ZBrush launch plans for this user or for a specific project.

Meshy DCC starts ZBrush with the packaged bridge via -script. A manually
opened ZBrush does not load it. No startup files or settings are changed.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
from pathlib import Path
from typing import TYPE_CHECKING, Any, Optional

from meshy_dcc_zbrush.__version__ import __version__

if TYPE_CHECKING:
    from meshy_dcc_zbrush.install_lifecycle import LifecycleRequest

PROJECT_IGNORE = "# Meshy DCC for ZBrush\n*\n"
LAUNCH_PLAN_RELATIVE = Path(".meshy-dcc") / "launch-plan.json"
EXECUTABLE_ENV = "MESHY_DCC_ZBRUSH_EXECUTABLE"


def bridge_script() -> Path:
    """The bridge ZBrush runs with ``-script`` (packaged inside the wheel)."""
    return Path(__file__).resolve().parent / "plugin" / "mcp_socket_bridge.py"


def _atomic_write(path: Path, text: str) -> None:
    fd, name = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(text)
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


def _setup(path: Path, dcc_path: Path, project: Optional[Path] = None) -> dict[str, Any]:
    from meshy_dcc_zbrush.install_lifecycle import _probe_zbrush_host

    bridge = bridge_script()
    if not bridge.is_file():
        raise ValueError(f"the ZBrush bridge is missing from this package: {bridge}")
    host = _probe_zbrush_host(dcc_path)
    if project is None:
        path.parent.mkdir(parents=True, exist_ok=True)
        _check_global_plan(path, Path(host["dcc_path"]), upgrading=True)
    else:
        path.parent.mkdir(exist_ok=True)
        ignore = path.parent / ".gitignore"
        if not ignore.exists():
            ignore.write_text(PROJECT_IGNORE, encoding="utf-8")
    plan = {
        "schema_version": 1,
        "dcc_type": "zbrush",
        "executable": host["dcc_path"],
        "argv": ["{executable}", "-script", str(bridge)],
        "version": host["zbrush_version"],
    }
    _atomic_write(path, json.dumps(plan, indent=2) + "\n")
    return {
        "status": "installed",
        "adapter_version": __version__,
        **({"project": str(project)} if project is not None else {}),
        "launch_plan": str(path),
        "executable": host["dcc_path"],
        "zbrush_version": host["zbrush_version"],
        "bridge": str(bridge),
    }


def setup_project(project: Path, dcc_path: Path) -> dict[str, Any]:
    if not project.is_absolute() or not project.is_dir():
        raise ValueError(f"project must be an absolute path to an existing folder: {project}")
    return _setup(project / LAUNCH_PLAN_RELATIVE, dcc_path, project)


def _global_path() -> Path:
    from meshy_dcc_core import default_registry_dir

    return Path(default_registry_dir()) / "launch-plans" / "zbrush.json"


def setup_global(dcc_path: Path) -> dict[str, Any]:
    return _setup(_global_path(), dcc_path)


def _linked(path: Path) -> bool:
    from meshy_dcc_zbrush.install_lifecycle import _is_windows_reparse_point

    return path.is_symlink() or _is_windows_reparse_point(path)


def _read_object(path: Path) -> dict[str, Any]:
    if _linked(path) or not path.is_file():
        return {}
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _same_location(first: Path, second: Path) -> bool:
    # Core can record a Windows path with an extended-length prefix.
    try:
        return first == second or first.samefile(second)
    except (OSError, ValueError):
        return False


def _matches_plan(data: dict[str, Any], host: Optional[Path], *, bridge: Optional[Path] = None) -> bool:
    if set(data) != {"schema_version", "dcc_type", "argv", "executable", "version"}:
        return False
    argv = data["argv"]
    exe = data["executable"]
    if (
        data["schema_version"] != 1
        or data["dcc_type"] != "zbrush"
        or not isinstance(argv, list)
        or len(argv) != 3
        or argv[:2] != ["{executable}", "-script"]
        or not isinstance(argv[2], str)
        or not Path(argv[2]).is_absolute()
        or not _same_location(bridge or bridge_script(), Path(argv[2]))
        or not isinstance(exe, str)
        or not Path(exe).is_absolute()
    ):
        return False
    executable = Path(exe)
    return (
        host is None
        or _same_location(host, executable)
        or (host.suffix.lower() == ".app" and host in executable.parents)
    )


def _previous_bridge() -> Optional[Path]:
    """An upgrade moves the same script to a new versioned package directory."""
    from meshy_dcc_core import get_data_dir

    receipt = _read_object(Path(get_data_dir()) / "installs" / "zbrush.json")
    package = receipt.get("package_dir")
    if receipt.get("dcc_type") != "zbrush" or receipt.get("project") is not None:
        return None
    if not isinstance(package, str) or not Path(package).is_absolute():
        return None
    script = bridge_script()
    python = next((parent for parent in script.parents if parent.name == "python"), None)
    return Path(package) / "python" / script.relative_to(python) if python else None


def _check_global_plan(path: Path, host: Optional[Path], *, upgrading: bool = False) -> bool:
    if _linked(path.parent) or _linked(path):
        raise ValueError(f"Refusing a redirected launch plan: {path}")
    if not path.exists():
        return False
    data = _read_object(path)
    if _matches_plan(data, host):
        return True
    if upgrading:
        previous = _previous_bridge()
        if previous and _matches_plan(data, host, bridge=previous):
            return True
    raise ValueError(f"Existing launch plan does not match this package and ZBrush: {path}")


def uninstall_global(dcc_path: Optional[Path] = None, *, yes: bool = True) -> dict[str, Any]:
    path = _global_path()
    host = dcc_path.expanduser().resolve() if dcc_path else None
    exists = _check_global_plan(path, host)
    if yes and exists:
        path.unlink()
    return {
        "status": "uninstalled" if yes else "planned",
        "changed": yes and exists,
        "launch_plan": str(path),
    }


def uninstall_project(request: LifecycleRequest) -> dict[str, Any]:
    """Match Core's project receipts against the executable in each launch plan."""
    from meshy_dcc_core import get_data_dir

    from meshy_dcc_zbrush.install_lifecycle import EXIT_OK, EXIT_PREFLIGHT, RECEIPT_RELATIVE, LifecycleFailure, _result

    selected = request.project.expanduser().resolve() if request.project else None
    host = request.dcc_path.expanduser().resolve() if request.dcc_path else None
    candidates: dict[Path, Optional[Path]] = {}
    if selected is not None:
        candidates[selected] = None
    receipts = Path(get_data_dir()) / "installs"
    if not _linked(receipts):
        for receipt_path in receipts.glob("zbrush-*.json"):
            record = _read_object(receipt_path)
            raw = record.get("project")
            if record.get("dcc_type") != "zbrush" or not isinstance(raw, str) or not Path(raw).is_absolute():
                continue
            project = Path(raw)
            if _linked(project) or not project.is_dir():
                continue
            if selected is None or _same_location(project, selected):
                candidates[selected or project] = receipt_path

    matches = []
    for project, receipt in candidates.items():
        plan = project / LAUNCH_PLAN_RELATIVE
        if _linked(plan.parent):
            continue
        data = _read_object(plan)
        if _matches_plan(data, host):
            matches.append((plan, receipt, data))
    if selected is None:
        # An environment hint can signal ambiguity, never consent to remove shared files.
        roots = [os.environ.get("ZBRUSH_USER_ASSETS_DIR")]
        roots.extend(os.environ.get("ZBRUSH_PLUGIN_PATH", "").split(os.pathsep))
        if any((Path(os.path.expanduser(root)) / RECEIPT_RELATIVE).is_file() for root in roots if root):
            raise LifecycleFailure(
                EXIT_PREFLIGHT,
                "project",
                "Found a shared ZBrush receipt. Pass --project for a project or --asset-dir for the shared installation.",
            )
    if len(matches) != 1:
        raise LifecycleFailure(
            EXIT_PREFLIGHT, "project", f"Found {len(matches)} matching ZBrush projects. Pass --project to select one."
        )
    plan, receipt, data = matches[0]
    detected = {"project": str(plan.parent.parent), "dcc_path": data["executable"]}
    if request.dry_run or not request.yes:
        return _result(
            request,
            status="planned",
            exit_code=EXIT_OK,
            stage="plan",
            detected=detected,
            reason=f"Pass --yes to remove {plan}",
            receipt=receipt,
        )
    if _linked(plan.parent) or _read_object(plan) != data:
        raise LifecycleFailure(EXIT_PREFLIGHT, "project", "The project launch plan changed")
    ignore = plan.parent / ".gitignore"
    expected = PROJECT_IGNORE.replace("\n", os.linesep).encode()
    if (
        not _linked(ignore)
        and ignore.is_file()
        and ignore.stat().st_size == len(expected)
        and ignore.read_bytes() == expected
    ):
        ignore.unlink()
    plan.unlink()
    try:
        plan.parent.rmdir()
    except OSError:
        pass
    if receipt is not None:
        receipt.unlink()
    return _result(
        request,
        status="uninstalled",
        exit_code=EXIT_OK,
        stage="complete",
        changed=True,
        reason=f"Removed {plan}",
        detected=detected,
    )


def main(argv: Optional[list[str]] = None, *, operation: str = "setup-project") -> int:
    parser = argparse.ArgumentParser(prog=f"meshy-dcc-zbrush {operation}", description=__doc__.splitlines()[0])
    if operation == "setup-project":
        parser.add_argument("project", type=Path, help="Folder that holds the ZBrush work")
    else:
        parser.add_argument("--yes", action="store_true", help="Confirm removal of the global launch plan")
    parser.add_argument(
        "--dcc-path",
        type=Path,
        default=os.environ.get(EXECUTABLE_ENV) or None,
        help=f"ZBrush.app or ZBrush.exe (or set {EXECUTABLE_ENV})",
    )
    parser.add_argument("--json", action="store_true", dest="json_output")
    args = parser.parse_args(argv)
    try:
        if operation == "uninstall-global":
            report = uninstall_global(args.dcc_path, yes=args.yes)
        elif args.dcc_path is None:
            raise ValueError(f"pass --dcc-path or set {EXECUTABLE_ENV}")
        elif operation == "setup-global":
            report = setup_global(args.dcc_path)
        else:
            report = setup_project(args.project, args.dcc_path)
        code = 0
    except Exception as exc:  # noqa: BLE001 - one JSON failure report for the installer
        report = {"status": "failed", "reason": str(getattr(exc, "reason", exc))}
        if operation == "setup-project":
            report["project"] = str(args.project)
        code = 10
    if args.json_output:
        print(json.dumps(report, sort_keys=True))
    else:
        print(f"{report['status']}: {report.get('launch_plan') or report.get('reason')}", file=sys.stdout)
    return code
