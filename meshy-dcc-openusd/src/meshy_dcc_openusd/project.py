"""One OpenUSD workspace per project, for ``meshy-dcc install`` and ``start-instance``.

OpenUSD has no application to install into: the adapter authors USD files on
disk. A project is a directory of stages, assets and packages.
``install-project`` checks that this Python can import Pixar's ``pxr`` and
records the project's start-instance launch plan; ``serve --project`` runs the
adapter with that project as its first workspace root and working directory.
"""

from __future__ import annotations

import argparse
import json
import os
import stat
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import List, Optional, Sequence

from meshy_dcc_openusd.meshy_import import ROOTS_ENV

LAUNCH_PLAN = Path(".meshy-dcc") / "launch-plan.json"


def install_project(argv: Sequence[str]) -> int:
    parser = argparse.ArgumentParser(prog="meshy-dcc-openusd install-project")
    parser.add_argument("project", type=Path)
    parser.add_argument("--sidecar", type=Path, required=True, help="Launcher start-instance runs")
    args = parser.parse_args(argv)
    project = args.project.expanduser().absolute()
    sidecar = args.sidecar.expanduser().absolute()
    report = {"ok": False, "project": str(project)}
    try:
        if not project.is_dir():
            raise ValueError("project is not a directory: %s" % project)
        if not sidecar.is_file():
            raise ValueError("sidecar not found: %s" % sidecar)
        from meshy_dcc_openusd.runtime import detect_runtime
        from meshy_dcc_openusd.server import openusd_version

        if not detect_runtime().has_pxr:
            raise ValueError("Pixar USD (pxr) is not importable in this Python; reinstall the OpenUSD package")
        report["openusd"] = {"runtime": "pxr", "version": openusd_version()}
        plan = {
            "schema_version": 1,
            "dcc_type": "openusd",
            "executable": str(sidecar),
            "argv": ["{executable}", "serve", "--project", "{project}"],
        }
        project_root = project.resolve(strict=True)
        plan_path = project_root / LAUNCH_PLAN
        folder = plan_path.parent
        ignore = folder / ".gitignore"
        if _project_entry(folder, directory=True) is not None:
            _project_entry(ignore)
            _check_plan_owner(plan_path)
        else:
            _require_project_directory(project_root)
            folder.mkdir(exist_ok=True)

        _require_project_directory(folder)
        with TemporaryDirectory(dir=folder) as staging:
            staging_dir = Path(staging)
            _require_project_directory(folder)
            _require_project_directory(staging_dir)
            staged = staging_dir / plan_path.name
            with staged.open("x", encoding="utf-8") as stream:
                stream.write(json.dumps(plan, indent=2) + "\n")

            _require_project_directory(folder)
            _check_plan_owner(plan_path)
            if _project_entry(ignore) is None:
                with ignore.open("x", encoding="utf-8") as stream:
                    stream.write("*\n")
            _require_project_directory(folder)
            _require_project_directory(staging_dir)
            os.replace(staged, plan_path)
        report.update(ok=True, launch_plan=str(project / LAUNCH_PLAN))
    except (OSError, ValueError) as exc:
        report["error"] = str(exc)
    print(json.dumps(report, sort_keys=True))
    return 0 if report["ok"] else 1


def _project_entry(path: Path, *, directory: bool = False) -> Optional[os.stat_result]:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if stat.S_ISLNK(info.st_mode):
        raise ValueError(f"{path} is a symbolic link")
    if getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise ValueError(f"{path} is a Windows reparse point")
    if directory and not stat.S_ISDIR(info.st_mode):
        raise ValueError(f"{path} is not a directory")
    # All callers use paths beneath the resolved project root. A different
    # resolved path means an ancestor or this entry redirects the operation.
    try:
        resolved = path.resolve(strict=True)
    except RuntimeError as exc:
        raise ValueError(f"{path} could not be resolved: {exc}") from exc
    if resolved != path:
        raise ValueError(f"{path} resolves to a different path: {resolved}")
    return info


def _require_project_directory(path: Path) -> None:
    if _project_entry(path, directory=True) is None:
        raise ValueError(f"Cannot install OpenUSD: {path} is no longer a directory.")


def _check_plan_owner(path: Path) -> None:
    existing = None
    reason = ""
    try:
        info = _project_entry(path)
        if info is None:
            return
        if stat.S_ISREG(info.st_mode):
            existing = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        reason = f" ({exc})"
    owner = existing.get("dcc_type") if isinstance(existing, dict) else None
    if not isinstance(owner, str) or not owner.strip():
        raise ValueError(
            f"Cannot install OpenUSD: cannot identify the owner of {path}{reason}. "
            "Choose a separate project directory for OpenUSD."
        )
    if owner.lower() != "openusd":
        raise ValueError(
            f"Cannot install OpenUSD: {path} belongs to {owner!r}. "
            "Choose a separate project directory for OpenUSD."
        )


def enter_project(project: Path) -> Path:
    """Make *project* the first workspace root and the working directory."""
    project = project.expanduser().absolute()
    if not project.is_dir():
        raise ValueError("project is not a directory: %s" % project)
    os.environ[ROOTS_ENV] = os.pathsep.join(_roots(project, os.environ.get(ROOTS_ENV)))
    # Relative tool paths (scene.usda, assets/, packages/) resolve against the project.
    os.chdir(str(project))
    return project


def _roots(project: Path, extra: Optional[str]) -> List[str]:
    """The project first, then any roots the operator already configured."""
    roots = [str(project)]
    for item in (extra or "").split(os.pathsep):
        if item.strip() and item.strip() not in roots:
            roots.append(item.strip())
    return roots
