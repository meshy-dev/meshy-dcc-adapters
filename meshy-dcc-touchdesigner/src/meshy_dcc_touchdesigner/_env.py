"""Environment-variable resolution for ``TouchDesignerMcpServer``.

Centralises every ``MESHY_DCC_TOUCHDESIGNER_*`` env var used by the server.
All helpers are pure functions: they read :data:`os.environ` and return
plain Python values; they never mutate global state.
"""

from __future__ import annotations

import os
from typing import Optional

# ── Public env-var names ─────────────────────────────────────────────────
ENV_METRICS = "MESHY_DCC_TOUCHDESIGNER_METRICS"
ENV_JOB_STORAGE = "MESHY_DCC_TOUCHDESIGNER_JOB_STORAGE"
ENV_ENABLE_WORKFLOWS = "MESHY_DCC_TOUCHDESIGNER_ENABLE_WORKFLOWS"
ENV_ENABLE_GATEWAY_FAILOVER = "MESHY_DCC_TOUCHDESIGNER_ENABLE_GATEWAY_FAILOVER"

_TRUTHY = ("1", "true", "yes", "on")


def _env_truthy(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in _TRUTHY


def resolve_metrics_enabled(metrics_enabled: Optional[bool]) -> bool:
    if metrics_enabled is not None:
        return bool(metrics_enabled)
    return os.environ.get(ENV_METRICS, "").strip() == "1"


def resolve_job_storage(job_storage_path: Optional[str]) -> Optional[str]:
    if job_storage_path is not None:
        return job_storage_path
    env_path = os.environ.get(ENV_JOB_STORAGE, "").strip()
    if env_path:
        return env_path
    return None


def resolve_enable_workflows(enable_workflows: Optional[bool] = None) -> bool:
    if enable_workflows is not None:
        return bool(enable_workflows)
    return _env_truthy(ENV_ENABLE_WORKFLOWS)


def resolve_enable_gateway_failover(enable_gateway_failover: Optional[bool]) -> bool:
    if enable_gateway_failover is not None:
        return bool(enable_gateway_failover)
    if os.environ.get(ENV_ENABLE_GATEWAY_FAILOVER, "").strip():
        return _env_truthy(ENV_ENABLE_GATEWAY_FAILOVER)
    return True
