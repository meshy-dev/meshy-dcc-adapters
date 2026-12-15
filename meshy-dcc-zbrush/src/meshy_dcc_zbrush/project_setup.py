"""Set up a project folder so ``meshy-dcc start-instance`` can launch ZBrush.

ZBrush has no project directory of its own; the project is the folder that
holds the work (models to import, saved ``.zpr`` and ``.ztl`` files). Setup
writes one file, ``<project>/.meshy-dcc/launch-plan.json``: start ZBrush with
``-script`` pointing at the bridge inside this package. Nothing is written into
the ZBrush installation or the user's ZBrush settings, so a ZBrush the user
opens by hand does not load the bridge.

``meshy-dcc install --dcc-type zbrush --project <folder>`` runs
``meshy-dcc-zbrush setup-project <folder> --dcc-path <ZBrush> --json`` from the
package with the package's own Python.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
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
    staging = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    staging.write_text(text, encoding="utf-8")
    os.replace(staging, path)


def setup_project(project: Path, dcc_path: Path) -> dict[str, Any]:
    """Validate ZBrush and write the project's launch plan; return the report."""
    from meshy_dcc_zbrush.install_lifecycle import _probe_zbrush_host  # noqa: PLC0415

    if not project.is_absolute() or not project.is_dir():
        raise ValueError(f"project must be an absolute path to an existing folder: {project}")
    bridge = bridge_script()
    if not bridge.is_file():
        raise ValueError(f"the ZBrush bridge is missing from this package: {bridge}")
    host = _probe_zbrush_host(dcc_path)
    state = project / LAUNCH_PLAN_RELATIVE.parent
    state.mkdir(exist_ok=True)
    ignore = state / ".gitignore"
    if not ignore.exists():
        # The plan holds machine-local paths.
        ignore.write_text(PROJECT_IGNORE, encoding="utf-8")
    plan = {
        "schema_version": 1,
        "dcc_type": "zbrush",
        "executable": host["dcc_path"],
        "argv": ["{executable}", "-script", str(bridge)],
        "version": host["zbrush_version"],
    }
    _atomic_write(project / LAUNCH_PLAN_RELATIVE, json.dumps(plan, indent=2) + "\n")
    return {
        "status": "installed",
        "adapter_version": __version__,
        "project": str(project),
        "launch_plan": str(project / LAUNCH_PLAN_RELATIVE),
        "executable": host["dcc_path"],
        "zbrush_version": host["zbrush_version"],
        "bridge": str(bridge),
    }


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


def _matches_plan(data: dict[str, Any], host: Optional[Path]) -> bool:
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
        or not _same_location(bridge_script(), Path(argv[2]))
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
        for receipt in receipts.glob("zbrush-*.json"):
            record = _read_object(receipt)
            raw = record.get("project")
            if record.get("dcc_type") != "zbrush" or not isinstance(raw, str) or not Path(raw).is_absolute():
                continue
            project = Path(raw)
            if _linked(project) or not project.is_dir():
                continue
            if selected is None or _same_location(project, selected):
                candidates[selected or project] = receipt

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


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="meshy-dcc-zbrush setup-project", description=__doc__.splitlines()[0])
    parser.add_argument("project", type=Path, help="Folder that holds the ZBrush work")
    parser.add_argument(
        "--dcc-path",
        type=Path,
        default=os.environ.get(EXECUTABLE_ENV) or None,
        help=f"ZBrush.app or ZBrush.exe (or set {EXECUTABLE_ENV})",
    )
    parser.add_argument("--json", action="store_true", dest="json_output")
    args = parser.parse_args(argv)
    try:
        if args.dcc_path is None:
            raise ValueError(f"pass --dcc-path or set {EXECUTABLE_ENV}")
        report = setup_project(args.project, Path(args.dcc_path))
        code = 0
    except Exception as exc:  # noqa: BLE001 - one JSON failure report for the installer
        report = {"status": "failed", "reason": str(getattr(exc, "reason", exc)), "project": str(args.project)}
        code = 10
    if args.json_output:
        print(json.dumps(report, sort_keys=True))
    else:
        print(f"{report['status']}: {report.get('launch_plan') or report.get('reason')}", file=sys.stdout)
    return code
