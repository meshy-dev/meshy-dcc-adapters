"""3ds Max quotes scene names in its errors: a result may hold them, the log must not."""

from __future__ import annotations

import logging
import sys
import types

import pytest

from meshy_dcc_3dsmax import _semantic_index, api, context_snapshot
from meshy_dcc_3dsmax._project_tools import MaxSceneResolver, ProjectToolsIntegration
from meshy_dcc_3dsmax._resources import MaxResourceBinder

NAME = "Hero secret walk"


def _fail(*_args, **_kwargs):
    raise RuntimeError("-- Runtime error: Base Layer / {}".format(NAME))


class _Runtime:
    def __getattr__(self, name):
        _fail()


class _Broken:
    def __iter__(self):
        _fail()

    def __str__(self):
        _fail()


@pytest.fixture
def log(caplog):
    caplog.set_level(logging.DEBUG)
    return caplog


def test_a_failed_tool_says_in_the_log_only_which_kind_of_error_it_was(monkeypatch, log):
    monkeypatch.setitem(sys.modules, "pymxs", types.SimpleNamespace(runtime=object()))

    result = api.with_max(_fail)()

    assert NAME in str(result)
    assert "RuntimeError" in log.text and NAME not in log.text


def _snapshot(runtime):
    context_snapshot._safe_attr(runtime, "maxFileName")
    scene = types.SimpleNamespace(
        selection=_Broken(), objects=_Broken(), units=types.SimpleNamespace(SystemType=_Broken())
    )
    context_snapshot._safe_selection_names(scene)
    context_snapshot._safe_node_count(scene)
    context_snapshot._safe_units(scene)


def _scene_path(runtime):
    MaxSceneResolver().current_scene()
    ProjectToolsIntegration(scene_resolver=types.SimpleNamespace(current_scene=_fail))._safe_resolve_scene()


def _resources(runtime):
    binder = MaxResourceBinder(snapshot_provider=_fail)
    binder.handle = types.SimpleNamespace(set_scene=_fail)
    binder.publish_scene()
    binder.publish_scene({"scene": NAME})


def _search(runtime):
    fusion = types.SimpleNamespace(search=_fail)
    _semantic_index.MaxSemanticIndex(fusion, "hash").recall(NAME)


@pytest.mark.parametrize("read", [_snapshot, _scene_path, _resources, _search])
def test_a_scene_that_cannot_be_read_leaves_no_names_in_the_log(monkeypatch, log, read):
    runtime = _Runtime()
    monkeypatch.setitem(sys.modules, "pymxs", types.SimpleNamespace(runtime=runtime))

    read(runtime)

    assert "RuntimeError" in log.text and NAME not in log.text
