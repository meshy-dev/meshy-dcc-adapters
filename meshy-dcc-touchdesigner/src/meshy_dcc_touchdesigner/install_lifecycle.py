"""Install, status, verify and uninstall for the TouchDesigner integration.

TouchDesigner has no user-level startup folder: startup code lives in an
Execute DAT inside each project. The installer therefore writes two files,
``bootstrap.py`` (puts the package's ``plugin/python`` on ``sys.path`` and
starts the adapter) and ``execute_dat.py`` (the callbacks to paste into one
Execute DAT), plus a receipt. Nothing else on the machine is touched, and
uninstall removes exactly those files, the bootstrap log in its default place
and any folder they leave empty. A bootstrap log moved elsewhere is left alone.

    ~/.meshy-dcc/touchdesigner/bootstrap.py      (MESHY_DCC_TOUCHDESIGNER_INTEGRATION_ROOT moves this folder)
    ~/.meshy-dcc/touchdesigner/execute_dat.py
    ~/.meshy-dcc/receipts/touchdesigner.json
    ~/.meshy-dcc/logs/touchdesigner-bootstrap.jsonl   (written by the bootstrap inside TouchDesigner)
"""

from __future__ import annotations

import hashlib
import json
import os
import time
import urllib.request
from pathlib import Path
from typing import Any, Optional
from urllib.parse import urlsplit

from meshy_dcc_core.install_lifecycle import query_runtime_state

from .__version__ import __version__
from .bootstrap import (
    bootstrap_error_path,
    bootstrap_error_summary,
    default_bootstrap_error_path,
    render_bootstrap,
    render_execute_dat,
)
from .install_contract import SCHEMA_VERSION, empty_verify, runtime_core_version
from .install_files import (
    inspect_install,
    install_artifacts,
    load_receipt,
    prune_empty,
    recorded_root,
    uninstall_artifacts,
)
from .install_host import (
    bundled_payload,
    payload_import_check,
    python_import_check,
    resolve_dev_python,
    resolve_touchdesigner,
    target_info,
    touchdesigner_version,
)

COMMAND = "meshy-dcc-touchdesigner"
ENV_INTEGRATION_ROOT = "MESHY_DCC_TOUCHDESIGNER_INTEGRATION_ROOT"
EXECUTE_DAT_URI = "touchdesigner://current-project/execute-dat/meshy_dcc_startup"
PROBE_TOOL = "touchdesigner_scripting__get_project_info"


def meshy_dcc_home() -> Path:
    return Path.home() / ".meshy-dcc"


def integration_root() -> Path:
    configured = os.environ.get(ENV_INTEGRATION_ROOT, "").strip()
    if configured:
        return Path(os.path.abspath(os.path.expanduser(configured)))
    return meshy_dcc_home() / "touchdesigner"


def receipt_path() -> Path:
    return meshy_dcc_home() / "receipts" / "touchdesigner.json"


def installed_root() -> Path:
    """The folder the receipt recorded, even if MESHY_DCC_TOUCHDESIGNER_INTEGRATION_ROOT changed since."""
    return recorded_root(load_receipt(receipt_path())) or integration_root()


def execute_dat_step(execute_dat: str, bootstrap_path: Path) -> dict[str, Any]:
    return {
        "id": "create-execute-dat",
        "description": (
            "In the TouchDesigner project, add one Execute DAT, replace its text with this content, turn on "
            "its Start and Exit parameters, then save the project and open it again (or make it the Startup "
            "File in Preferences). To connect the project that is open now, run this once in the Textport: "
            f"import runpy; runpy.run_path({str(bootstrap_path)!r})"
        ),
        "file_edit": {"path": EXECUTE_DAT_URI, "action": "create", "content": execute_dat},
        "why": "TouchDesigner keeps startup callbacks inside the project; there is no user startup folder",
    }


def _bootstrap_ran(summary: dict[str, Any]) -> bool:
    last = summary.get("last")
    return isinstance(last, dict) and last.get("success") is True


def plan(verb: str, dcc_path: Optional[Path], python_value: Optional[Path]) -> dict[str, Any]:
    executable = resolve_touchdesigner(dcc_path)
    host_version = touchdesigner_version(executable)
    python = resolve_dev_python(python_value)
    if python is None:
        mode = "package"
        adapter_path = str(bundled_payload())
        core_version = runtime_core_version()
        python_version = None
        site_packages = None
    else:
        mode = "python"
        info = target_info(python)
        adapter_path = info["site_packages"]
        core_version = info["meshy-dcc-core"]
        python_version = info["python_version"]
        site_packages = info["site_packages"]
    root = integration_root()
    bootstrap_path = root / "bootstrap.py"
    execute_dat_path = root / "execute_dat.py"
    bootstrap = render_bootstrap(repr(adapter_path))
    execute_dat = render_execute_dat(bootstrap_path)
    inspection = inspect_install(root, receipt_path())
    preflight: dict[str, Any] = {"id": "preflight", "status": "ok", "touchdesigner_version": host_version}
    if host_version is None:
        preflight["message"] = (
            f"The TouchDesigner version could not be read from {executable}; set "
            "MESHY_DCC_TOUCHDESIGNER_VERSION to check it. TouchDesigner 2025 or newer is supported."
        )
    return {
        "schema_version": SCHEMA_VERSION,
        "status": "planned",
        "dcc_type": "touchdesigner",
        "verb": verb,
        "adapter_version": __version__,
        "core_version": core_version,
        "touchdesigner_version": host_version or "unknown",
        "dcc_path": str(executable),
        "mode": mode,
        "adapter_path": adapter_path,
        "python": str(python) if python is not None else None,
        "python_version": python_version,
        "site_packages": site_packages,
        "integration_root": str(root),
        "installation_state": inspection["installation_state"],
        "steps": [
            preflight,
            {"id": "resolve-adapter", "status": "ok", "mode": mode, "path": adapter_path},
            {
                "id": "stage-bootstrap",
                "status": "planned",
                "source": "release-bootstrap",
                "bootstrap_file": str(bootstrap_path),
                "execute_dat_file": str(execute_dat_path),
                "bootstrap_sha256": hashlib.sha256(bootstrap.encode()).hexdigest(),
            },
            {"id": verb, "status": "planned"},
        ],
        "next_steps": [execute_dat_step(execute_dat, bootstrap_path)],
        "receipt_path": str(receipt_path()),
        "verify": empty_verify(),
        "_artifacts": {"bootstrap.py": bootstrap, "execute_dat.py": execute_dat},
    }


def apply_install(report: dict[str, Any]) -> dict[str, Any]:
    artifacts = report.pop("_artifacts")
    stage = install_artifacts(report, artifacts)
    report["status"] = "ok"
    report["installation_state"] = "current"
    report["steps"] = [stage if item["id"] == "stage-bootstrap" else item for item in report["steps"]]
    report["steps"][-1]["status"] = "installed"
    return report


def _status_next_steps(state: str, root: Path) -> list[dict[str, Any]]:
    if state != "current":
        action = "upgrade" if state == "upgrade" else "install"
        return [
            {
                "id": action,
                "description": f"Run {action} for the TouchDesigner integration",
                "command": [COMMAND, action, "--dcc-path", "<TouchDesigner executable>", "--yes", "--json"],
                "why": f"The detected installation state is {state}",
            }
        ]
    steps = []
    if not _bootstrap_ran(bootstrap_error_summary()):
        execute_dat = (root / "execute_dat.py").read_text(encoding="utf-8")
        steps.append(execute_dat_step(execute_dat, root / "bootstrap.py"))
    steps.append(
        {
            "id": "verify",
            "description": "Verify that a running TouchDesigner answers through Meshy DCC",
            "command": [COMMAND, "verify", "--json"],
            "why": "The integration files are installed",
        }
    )
    return steps


def status_report() -> dict[str, Any]:
    root = installed_root()
    inspection = inspect_install(root, receipt_path())
    state = inspection["installation_state"]
    return {
        "schema_version": SCHEMA_VERSION,
        "status": "ok",
        "dcc_type": "touchdesigner",
        "verb": "status",
        "adapter_version": __version__,
        "core_version": runtime_core_version(),
        "installation_state": state,
        "checks": inspection["checks"],
        "steps": [{"id": "inspect-install", "status": "ok"}],
        "next_steps": _status_next_steps(state, root),
        "receipt_path": str(receipt_path()),
        "verify": empty_verify(),
    }


def uninstall_report(dry_run: bool) -> dict[str, Any]:
    receipt = receipt_path()
    root = installed_root()
    inspection = inspect_install(root, receipt)
    # Only the log in the default place, inside the folder this installer owns. A log moved
    # with MESHY_DCC_TOUCHDESIGNER_BOOTSTRAP_ERROR_LOG may be a file shared with other tools.
    log = default_bootstrap_error_path()
    custom_log = bootstrap_error_path()
    kept = []
    if custom_log != log and custom_log.exists():
        kept.append(
            {
                "path": str(custom_log),
                "why": "A bootstrap log outside ~/.meshy-dcc/logs is not removed; delete it yourself if "
                "nothing else writes to it.",
            }
        )
    if dry_run:
        step = {
            "id": "remove-bootstrap",
            "status": "planned",
            "changed": inspection["installation_state"] != "fresh",
        }
        status = "planned"
        state = inspection["installation_state"]
    else:
        step = uninstall_artifacts(root, receipt, extra_files=[log])
        if step["changed"]:
            # skills/ is the folder meshy_dcc_core creates for local skills inside TouchDesigner; kept if used.
            prune_empty([root / "skills", root, receipt.parent, log.parent, meshy_dcc_home()])
        status = "ok"
        state = "fresh"
    if kept:
        step["kept"] = kept
    next_steps = []
    if step["changed"]:
        next_steps.append(
            {
                "id": "remove-execute-dat",
                "description": "Delete the Meshy DCC Execute DAT from each TouchDesigner project that has it, "
                "then save the project",
                "file_edit": {"path": EXECUTE_DAT_URI, "action": "remove"},
                "why": "The Execute DAT is stored inside the project, which the uninstaller does not edit",
            }
        )
    return {
        "schema_version": SCHEMA_VERSION,
        "status": status,
        "dcc_type": "touchdesigner",
        "verb": "uninstall",
        "adapter_version": __version__,
        "core_version": runtime_core_version(),
        "installation_state": state,
        "steps": [step],
        "next_steps": next_steps,
        "receipt_path": str(receipt),
        "verify": empty_verify(),
    }


def _probe_tool(url: str, tool: str, arguments: dict[str, Any], timeout: float) -> dict[str, Any]:
    address = urlsplit(url)
    if address.scheme != "http" or address.hostname not in {"127.0.0.1", "::1", "localhost"}:
        return {"success": False, "message": "TouchDesigner registry entry has no local MCP endpoint."}
    payload = {
        "jsonrpc": "2.0",
        "id": "install-verify",
        "method": "tools/call",
        "params": {"name": tool, "arguments": arguments},
    }
    request = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json", "Accept": "application/json, text/event-stream"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=max(0.1, timeout)) as response:
            reply = json.load(response)
    except (OSError, ValueError) as exc:
        return {"success": False, "message": f"TouchDesigner MCP probe for {tool} failed: {exc}"}
    result = reply.get("result") if isinstance(reply, dict) else None
    if not isinstance(result, dict) or reply.get("error") or result.get("isError") or result.get("success") is False:
        return {"success": False, "message": f"TouchDesigner did not complete {tool}.", "response": reply}
    return {"success": True, "tool_name": tool, "result": result}


def wait_for_touchdesigner_ready(timeout: float) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    while True:
        state = query_runtime_state(dcc_type="touchdesigner", role="runtime", include_dead=False)
        endpoints = [entry["mcp_url"] for entry in state["entries"] if entry.get("mcp_url")]
        if len(endpoints) > 1:
            return {"success": False, "message": "Multiple TouchDesigner instances are registered."}
        if endpoints:
            url = endpoints[0]
            ready = _probe_tool(
                url,
                "load_skill",
                {"skill_name": "touchdesigner-scripting"},
                deadline - time.monotonic(),
            )
            if ready["success"]:
                ready = _probe_tool(url, PROBE_TOOL, {}, deadline - time.monotonic())
        else:
            ready = {"success": False, "message": "No TouchDesigner instance is registered."}
        remaining = deadline - time.monotonic()
        if ready["success"] or remaining <= 0:
            return ready
        time.sleep(min(0.25, remaining))


def verify_report(python_value: Optional[Path], timeout: float) -> dict[str, Any]:
    root = installed_root()
    inspection = inspect_install(root, receipt_path())
    bootstrap = bootstrap_error_summary()
    result: dict[str, Any] = {
        "directly_usable": False,
        "failure_stage": None,
        "failure_reason": None,
        "artifact": {"success": False},
        "import": {"success": False},
        "bootstrap": bootstrap,
        "readiness": {"success": False},
    }
    if inspection["installation_state"] != "current":
        result.update(
            failure_stage="artifact",
            failure_reason=f"Install artifacts are {inspection['installation_state']}",
        )
    else:
        result["artifact"] = {"success": True, **inspection["checks"]}
        receipt = inspection["receipt"]
        if python_value is not None or receipt.get("mode") == "python":
            configured_python = python_value or Path(str(receipt.get("python", "")))
            result["import"] = python_import_check(Path(os.path.abspath(configured_python.expanduser())))
        else:
            result["import"] = payload_import_check(str(receipt.get("adapter_path", "")))
        if not result["import"].get("success"):
            result.update(
                failure_stage="import",
                failure_reason=result["import"].get("reason", "Target import failed"),
            )
        elif bootstrap["last"] is not None and not bootstrap["last"].get("success"):
            result.update(
                failure_stage="bootstrap",
                failure_reason=bootstrap["last"].get("reason", "TouchDesigner bootstrap failed"),
            )
        else:
            readiness = wait_for_touchdesigner_ready(max(0.0, timeout))
            result["readiness"] = readiness
            if not readiness.get("success"):
                result.update(
                    failure_stage="readiness",
                    failure_reason=readiness.get("message", "TouchDesigner adapter is not ready"),
                )
            else:
                result["directly_usable"] = True
    return {
        "schema_version": SCHEMA_VERSION,
        "status": "ok" if result["directly_usable"] else "failed",
        "dcc_type": "touchdesigner",
        "verb": "verify",
        "adapter_version": __version__,
        "core_version": runtime_core_version(),
        "installation_state": inspection["installation_state"],
        "steps": [
            {
                "id": "verify-to-usable",
                "status": "ok" if result["directly_usable"] else "failed",
            }
        ],
        "next_steps": [] if result["directly_usable"] else status_report()["next_steps"],
        "receipt_path": str(receipt_path()),
        "verify": result,
    }
