"""Entry points of the ``cinema4d-scene`` skill (GUI instance only)."""

from __future__ import annotations

import time
from typing import Any

from meshy_dcc_core.asset_import import ImportWarningCode
from meshy_dcc_core.skill import skill_entry, skill_error, skill_success

from ..compat import SUPPORTED, TOO_NEW, classify_host, host_allowed, unsupported_reason
from . import scene_import
from .transport import TransportError, transport_from_env


def host_matrix(health: dict[str, Any]) -> dict[str, Any]:
    return classify_host(health.get("cinema4d_version"), health.get("python_version"))


@skill_entry
def import_model(**kwargs: Any) -> dict[str, Any]:
    # Core's 120 s for the call start now; the health check below counts too.
    deadline = time.monotonic() + scene_import.IMPORT_BUDGET_SECS
    try:
        transport = transport_from_env()
    except TransportError as exc:
        return scene_import.import_failure(exc.code, "Cannot connect to Cinema 4D", exc=exc)
    health = None
    try:
        health = transport.health()
        verdict = host_matrix(health)
    except TransportError:
        verdict = None  # import_model reports the unreachable host itself
    except Exception as exc:  # noqa: BLE001 - host health may be unreadable
        return scene_import.import_failure(
            "host_unavailable", "Cannot check Cinema 4D health", exc=exc
        )
    if verdict is not None and not host_allowed(verdict):
        message = unsupported_reason(verdict)
        return skill_error(
            message,
            "unsupported_host",
            success=False,
            imported_nodes=[],
            warnings=[],
            error_message=message,
            extra={"host_matrix": verdict},
        )
    kwargs.pop("host_health", None)
    kwargs.pop("deadline", None)
    result = scene_import.import_model(transport, host_health=health, deadline=deadline, **kwargs)
    if verdict is not None and verdict["status"] == TOO_NEW and result.get("success"):
        context = result.get("context")
        if isinstance(context, dict):
            context.setdefault("warnings", []).append(
                {
                    "code": ImportWarningCode.UNKNOWN,
                    "message": unsupported_reason(verdict),
                    "detail": "host_not_verified",
                }
            )
    return result


@skill_entry
def get_scene(**_kwargs: Any) -> dict[str, Any]:
    transport = transport_from_env()
    try:
        verdict = host_matrix(transport.health())
        if not host_allowed(verdict):
            message = unsupported_reason(verdict)
            return skill_error(message, "unsupported_host", host_matrix=verdict)
        scene = transport.inspect_scene()
    except TransportError as exc:
        return skill_error(str(exc), exc.code)
    if verdict["status"] != SUPPORTED:
        scene = dict(scene, host_warning=unsupported_reason(verdict))
    return skill_success("Cinema 4D scene read.", **scene)


@skill_entry
def get_status(**_kwargs: Any) -> dict[str, Any]:
    transport = transport_from_env()
    try:
        health = transport.health()
    except TransportError as exc:
        return skill_error(
            "Cinema 4D is not reachable: %s" % exc,
            exc.code,
            ready=False,
            **transport.describe(),
        )
    verdict = host_matrix(health)
    status = dict(health)
    status.update(transport.describe())
    status["ready"] = host_allowed(verdict)
    status["host_matrix"] = verdict
    if verdict["status"] != SUPPORTED:
        status["host_warning"] = unsupported_reason(verdict)
    return skill_success("Cinema 4D status read.", **status)
