from __future__ import annotations

from pathlib import Path

import yaml

PROJECT_SKILL = (
    Path(__file__).resolve().parents[1] / "src" / "meshy_dcc_substance3d_painter" / "skills" / "painter-project"
)


# The scene import tool answers in one call: a caller waits for its result instead of polling a job.
SYNCHRONOUS = {"create_project"}


def test_main_thread_project_tools_advertise_the_job_envelope_contract():
    manifest = yaml.safe_load(PROJECT_SKILL.joinpath("tools.yaml").read_text(encoding="utf-8"))

    incorrectly_synchronous = [
        tool["name"]
        for tool in manifest["tools"]
        if tool["affinity"] == "main" and tool["execution"] != "async" and tool["name"] not in SYNCHRONOUS
    ]

    assert incorrectly_synchronous == []


def test_the_scene_import_tool_is_synchronous_within_the_import_budget():
    manifest = yaml.safe_load(PROJECT_SKILL.joinpath("tools.yaml").read_text(encoding="utf-8"))
    tool = next(tool for tool in manifest["tools"] if tool["name"] == "create_project")

    assert tool["execution"] == "sync"
    assert tool["affinity"] == "main"
    assert tool["timeout_hint_secs"] <= 120
