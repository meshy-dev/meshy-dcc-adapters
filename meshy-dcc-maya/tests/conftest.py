"""Shared test fixtures and helpers for meshy-dcc-maya tests.

Provides:
- ``load_skill_script(skill_dir, script_name)`` — load a skill script by path
- ``make_mock_maya(cmds_attrs, mel_attrs)`` — build a (mock_maya, mock_cmds, mock_mel) triple
- ``wire_named_undo_queue(cmds)`` — give a mock a named undo queue so MayaUndoChunk can prove ownership
- ``mock_maya_modules`` — autouse fixture for server tests
- ``load_and_call(rel_path, mock_cmds, func_name, **kwargs)`` — load + call with mock active
- ``load_and_call_with_mel(rel_path, mock_cmds, mock_mel, **kwargs)`` — like load_and_call but also patches maya.mel
- ``gateway_client`` — GatewayTestClient for multi-instance testing
- ``temp_registry_dir`` — temp directory for FileRegistry
- ``maya_instance_manager`` — MayaInstanceManager for launching instances
"""

# Import future modules
from __future__ import annotations

# Import built-in modules
import importlib.util
import os
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from unittest.mock import MagicMock, patch

# Import third-party modules
import pytest
from fake_maya_scene import FakeScene, open_maya

SKILLS_ROOT = Path(__file__).parent.parent / "src" / "meshy_dcc_maya" / "skills"

_MOD_COUNTER = [0]


def load_skill_script(skill_dir: str, script_name: str):
    """Load a skill script module by path.

    Uses a unique module name per call to avoid module cache collisions
    when the same script is loaded multiple times in a test session.

    Args:
        skill_dir: Directory name under ``skills/`` (may contain hyphens).
        script_name: Script stem name (without ``.py`` extension).

    Returns:
        The loaded module object.
    """
    _MOD_COUNTER[0] += 1
    script_path = SKILLS_ROOT / skill_dir / "scripts" / "{}.py".format(script_name)
    module_name = "skill_{}_{}_{}".format(skill_dir.replace("-", "_"), script_name, _MOD_COUNTER[0])
    spec = importlib.util.spec_from_file_location(module_name, str(script_path))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(autouse=True)
def _job_store_per_test(tmp_path, monkeypatch):
    """Give each test its own SQLite job store.

    Core's default store is one file per process, leased until its server
    stops. Tests leave servers running, so a later test in the same worker
    would find the file taken and refuse to start.
    """
    if "MESHY_DCC_JOB_STORAGE_PATH" not in os.environ:
        monkeypatch.setenv("MESHY_DCC_JOB_STORAGE_PATH", str(tmp_path / "jobs.db"))


def make_mock_maya(
    cmds_attrs: Optional[Dict] = None,
    mel_attrs: Optional[Dict] = None,
) -> Tuple[MagicMock, MagicMock, MagicMock]:
    """Return ``(mock_maya, mock_cmds, mock_mel)`` with ``.cmds`` and ``.mel`` wired.

    Args:
        cmds_attrs: Optional dict of attribute name → return value to set on
            ``mock_cmds`` (e.g. ``{"objExists": MagicMock(return_value=True)}``).
        mel_attrs: Optional dict of attribute name → return value to set on
            ``mock_mel``.

    Returns:
        Tuple of ``(mock_maya, mock_cmds, mock_mel)``.
    """
    mock_cmds = MagicMock()
    mock_mel = MagicMock()
    mock_maya = MagicMock()
    mock_maya.cmds = mock_cmds
    mock_maya.mel = mock_mel
    if cmds_attrs:
        for k, v in cmds_attrs.items():
            setattr(mock_cmds, k, v)
    if mel_attrs:
        for k, v in mel_attrs.items():
            setattr(mock_mel, k, v)
    return mock_maya, mock_cmds, mock_mel


def wire_named_undo_queue(cmds, undo_enabled=True):
    """Give a mock ``cmds`` a named undo queue.

    ``MayaUndoChunk`` only undoes when the top undo item carries its own chunk
    name, so a bare ``undoInfo.return_value = True`` can no longer exercise a
    rollback. ``closeChunk`` publishes the chunk opened last as the top item.
    """
    state = {"open": None, "top": None}

    def _undo_info(**kwargs):
        if kwargs.get("query") and kwargs.get("state"):
            return undo_enabled
        if kwargs.get("query") and kwargs.get("undoName"):
            return state["top"]
        if kwargs.get("openChunk"):
            state["open"] = kwargs.get("chunkName")
        elif kwargs.get("closeChunk") and state["open"] is not None:
            state["top"], state["open"] = state["open"], None
        return None

    cmds.undoInfo.side_effect = _undo_info
    return cmds


_LOAD_COUNTER = [0]


def maya_modules(mock_cmds: Any, mock_mel: Any) -> Dict[str, Any]:
    """The ``maya`` modules. OpenMaya has the nodes of *mock_cmds*, unless a test installed its own."""

    def uuids(curves: bool) -> List[str]:
        if isinstance(mock_cmds, FakeScene):
            nodes = mock_cmds.nodes.items()
            return [uid for uid, node in nodes if not curves or node["type"].startswith("animCurve")]
        names = list((mock_cmds.ls(long=True, type="animCurve") if curves else mock_cmds.ls(long=True)) or [])
        return list(mock_cmds.ls(names, uuid=True) or []) if names else []

    api = open_maya(uuids)
    mock_maya = MagicMock()
    mock_maya.cmds = mock_cmds
    mock_maya.mel = mock_mel
    mock_maya.api.OpenMaya = api
    modules = {"maya": mock_maya, "maya.cmds": mock_cmds, "maya.mel": mock_mel}
    if "maya.api" not in sys.modules:
        modules.update({"maya.api": mock_maya.api, "maya.api.OpenMaya": api})
    return modules


def load_and_call(rel_path: str, mock_cmds: MagicMock, func_name: str = "main", **kwargs) -> Any:
    """Load a skill script and call a function with the Maya mock active throughout.

    This helper ensures the ``maya`` / ``maya.cmds`` mock is patched both during
    module *loading* and function *execution*, which is required for scripts that
    do ``import maya.cmds as cmds`` at the top level of the function body.

    Args:
        rel_path: Path relative to the ``skills/`` root, e.g.
            ``"maya-scene/scripts/create_object.py"``.
        mock_cmds: The :class:`~unittest.mock.MagicMock` to use as ``maya.cmds``.
        func_name: Name of the callable to invoke (default: ``"main"``).
        **kwargs: Keyword arguments forwarded to the callable.

    Returns:
        Whatever the skill function returns (typically an ToolResult dict).
    """
    _LOAD_COUNTER[0] += 1

    fpath = SKILLS_ROOT / rel_path
    mod_name = "skill_lac_{}_{}".format(fpath.stem, _LOAD_COUNTER[0])
    spec = importlib.util.spec_from_file_location(mod_name, str(fpath))
    mod = importlib.util.module_from_spec(spec)
    with patch.dict(sys.modules, maya_modules(mock_cmds, MagicMock())):
        spec.loader.exec_module(mod)
        fn = getattr(mod, func_name)
        return fn(**kwargs)


def load_and_call_with_mel(
    rel_path: str,
    mock_cmds: MagicMock,
    mock_mel: Optional[MagicMock] = None,
    func_name: str = "main",
    **kwargs,
) -> Any:
    """Load a skill script and call a function with maya.cmds AND maya.mel mocked.

    Extends :func:`load_and_call` for scripts that also ``import maya.mel as mel``
    inside the function body.

    Args:
        rel_path: Path relative to the ``skills/`` root.
        mock_cmds: The :class:`~unittest.mock.MagicMock` to use as ``maya.cmds``.
        mock_mel: Optional mock for ``maya.mel``; a new :class:`MagicMock` is
            created if not provided.
        func_name: Name of the callable to invoke (default: ``"main"``).
        **kwargs: Keyword arguments forwarded to the callable.

    Returns:
        Whatever the skill function returns (typically an ToolResult dict).
    """
    _LOAD_COUNTER[0] += 1
    if mock_mel is None:
        mock_mel = MagicMock()

    if Path(rel_path).stem in {"import_to_scene", "import_fbx"} and isinstance(mock_mel, MagicMock):
        # An unconfigured MEL mock represents a fresh session with an empty take.
        if isinstance(mock_mel.eval.return_value, MagicMock):
            mock_mel.eval.return_value = ""
    fpath = SKILLS_ROOT / rel_path
    mod_name = "skill_lacm_{}_{}".format(fpath.stem, _LOAD_COUNTER[0])
    spec = importlib.util.spec_from_file_location(mod_name, str(fpath))
    mod = importlib.util.module_from_spec(spec)
    with patch.dict(sys.modules, maya_modules(mock_cmds, mock_mel)):
        spec.loader.exec_module(mod)
        fn = getattr(mod, func_name)
        return fn(**kwargs)


# ──────────────────────────────────────────────────────────────────────────
# Multi-Instance Gateway Testing Fixtures
# ──────────────────────────────────────────────────────────────────────────


class GatewayTestClient:
    """HTTP client for gateway interaction and assertions."""

    def __init__(self, gateway_url: str, timeout: int = 10):
        """Initialize gateway test client."""
        import requests  # noqa: PLC0415 — lazy import to avoid top-level dep in E2E

        self.gateway_url = gateway_url.rstrip("/")
        self.timeout = timeout
        self.session = requests.Session()

    def health_check(self) -> bool:
        """Check if gateway is healthy."""
        try:
            resp = self.session.get(f"{self.gateway_url}/health", timeout=self.timeout)
            return resp.status_code == 200
        except Exception:
            return False

    def list_instances(self, dcc_type: str = "maya"):
        """Get list of registered instances."""
        try:
            # Try to call gateway tool
            resp = self.session.post(
                f"{self.gateway_url}/mcp/tools/call",
                json={"name": "list_instances", "arguments": {"dcc_type": dcc_type}},
                timeout=self.timeout,
            )
            data = resp.json()
            if isinstance(data, dict) and "instances" in data:
                return data["instances"]
            elif isinstance(data, list):
                return data
            return []
        except Exception:
            return []

    def find_gateway_instance(self) -> Optional[str]:
        """Find which instance is the current gateway."""
        try:
            resp = self.session.post(
                f"{self.gateway_url}/mcp/tools/call",
                json={"name": "get_gateway_info", "arguments": {}},
                timeout=self.timeout,
            )
            data = resp.json()
            if isinstance(data, dict):
                return data.get("gateway_instance_id")
        except Exception:
            pass
        return None

    def wait_for_gateway(self, max_retries: int = 30, retry_delay: float = 1.0) -> bool:
        """Wait for gateway to become available."""
        for _ in range(max_retries):
            if self.health_check():
                return True
            time.sleep(retry_delay)
        return False

    def wait_for_instance_count(
        self,
        expected_count: int,
        dcc_type: str = "maya",
        max_retries: int = 20,
        retry_delay: float = 0.5,
    ) -> bool:
        """Wait for expected number of instances to register."""
        for _ in range(max_retries):
            instances = self.list_instances(dcc_type)
            if len(instances) >= expected_count:
                return True
            time.sleep(retry_delay)
        return False


@pytest.fixture
def gateway_client() -> GatewayTestClient:
    """Fixture providing a gateway test client."""
    return GatewayTestClient("http://127.0.0.1:19765")


@pytest.fixture
def temp_registry_dir(tmp_path):
    """Fixture providing a temporary directory for FileRegistry."""
    registry_dir = tmp_path / "registry"
    registry_dir.mkdir()
    return str(registry_dir)


@pytest.fixture
def maya_instance_manager(temp_registry_dir):
    """Fixture providing a Maya instance manager (local or Docker).

    Automatically selects appropriate manager based on environment:
    - If MESHY_DCC_FORCE_DOCKER=1, uses Docker
    - If Docker available with images, prefers Docker
    - Otherwise falls back to local mayapy
    - Skips tests if neither is available
    """
    try:
        from fixtures.instance_factory import get_instance_manager
    except ImportError:
        pytest.skip("instance_factory not available")

    try:
        # Try to get an appropriate instance manager
        manager = get_instance_manager(gateway_port=19765, registry_dir=temp_registry_dir)
        yield manager
        manager.cleanup()
    except RuntimeError as exc:
        pytest.skip(f"No suitable instance manager available: {exc}")


def maya_ls(names, uuid_of):
    """``cmds.ls`` over the nodes *names*. As in Maya, ``uuid=True`` without objects gives names."""

    def ls(*args, **kwargs):
        asked = [name for arg in args for name in ([arg] if isinstance(arg, str) else arg)]
        return [uuid_of(name) for name in asked] if asked and kwargs.get("uuid") else asked or list(names)

    return ls
