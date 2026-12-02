"""The two files TouchDesigner runs: the bootstrap and the Execute DAT callbacks."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

_TEMPLATE_PATH = Path(__file__).resolve().parent / "resources" / "bootstrap.py.tmpl"
ENV_BOOTSTRAP_ERROR_LOG = "MESHY_DCC_TOUCHDESIGNER_BOOTSTRAP_ERROR_LOG"


def render_bootstrap(adapter_path_expression: str) -> str:
    return _TEMPLATE_PATH.read_text(encoding="utf-8").replace("{adapter_path}", adapter_path_expression)


def render_execute_dat(bootstrap_path: Path) -> str:
    bootstrap = repr(str(bootstrap_path.resolve(strict=False)))
    return (
        '"""Meshy DCC startup callbacks for a TouchDesigner Execute DAT.\n'
        "\n"
        "Turn on this Execute DAT's Start and Exit parameters, then save the project.\n"
        '"""\n'
        "\n"
        "\n"
        "def onStart():\n"
        "    import runpy\n"
        "\n"
        f"    runpy.run_path({bootstrap}, run_name='__meshy_dcc_touchdesigner_bootstrap__')\n"
        "    return\n"
        "\n"
        "\n"
        "def onExit():\n"
        "    import sys\n"
        "\n"
        "    adapter = sys.modules.get('meshy_dcc_touchdesigner')\n"
        "    if adapter is not None:\n"
        "        adapter.stop_server()\n"
        "    return\n"
    )


def default_bootstrap_error_path() -> Path:
    return Path.home() / ".meshy-dcc" / "logs" / "touchdesigner-bootstrap.jsonl"


def bootstrap_error_path() -> Path:
    configured = os.environ.get(ENV_BOOTSTRAP_ERROR_LOG)
    if configured:
        return Path(configured).expanduser().resolve(strict=False)
    return default_bootstrap_error_path()


def bootstrap_error_summary() -> dict[str, Any]:
    path = bootstrap_error_path()
    if not path.is_file():
        return {"path": str(path), "last": None, "records_read": 0}
    try:
        lines = path.read_bytes()[-262144:].splitlines()
    except OSError as exc:
        return {"path": str(path), "last": {"success": False, "reason": str(exc)}, "records_read": 0}
    records = []
    for line in lines:
        try:
            payload = json.loads(line)
        except (UnicodeDecodeError, json.JSONDecodeError):
            continue
        if isinstance(payload, dict):
            records.append(payload)
    return {"path": str(path), "last": records[-1] if records else None, "records_read": len(records)}
