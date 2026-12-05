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
        plan_path = project / LAUNCH_PLAN
        if plan_path.exists() or plan_path.is_symlink():
            existing = None
            if not plan_path.is_symlink() and plan_path.is_file():
                try:
                    existing = json.loads(plan_path.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    pass
            owner = existing.get("dcc_type") if isinstance(existing, dict) else None
            if not isinstance(owner, str) or not owner.strip():
                raise ValueError(
                    f"Cannot install OpenUSD: cannot identify the owner of {plan_path}. "
                    "Choose a separate project directory for OpenUSD."
                )
            if owner.lower() != plan["dcc_type"]:
                raise ValueError(
                    f"Cannot install OpenUSD: {plan_path} belongs to {owner!r}. "
                    "Choose a separate project directory for OpenUSD."
                )

        folder = plan_path.parent
        folder.mkdir(exist_ok=True)
        ignore = folder / ".gitignore"
        if not ignore.exists():
            ignore.write_text("*\n", encoding="utf-8")
        with TemporaryDirectory(dir=folder) as staging:
            staged = Path(staging) / plan_path.name
            staged.write_text(json.dumps(plan, indent=2) + "\n", encoding="utf-8")
            os.replace(staged, plan_path)
        report.update(ok=True, launch_plan=str(plan_path))
    except (OSError, ValueError) as exc:
        report["error"] = str(exc)
    print(json.dumps(report, sort_keys=True))
    return 0 if report["ok"] else 1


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
