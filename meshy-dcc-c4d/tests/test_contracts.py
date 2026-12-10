from pathlib import Path
from unittest.mock import patch

import yaml

from meshy_dcc_c4d.server import Cinema4dMcpServer

ROOT = Path(__file__).parents[1]
SKILLS = ROOT / "src" / "meshy_dcc_c4d" / "skills"


def test_server_uses_core_canonical_c4d_type():
    with (
        patch("meshy_dcc_c4d.server.DccServerOptions.from_env") as from_env,
        patch("meshy_dcc_c4d.server.DccServerBase.__init__", return_value=None),
    ):
        Cinema4dMcpServer()

    assert from_env.call_args.args[0] == "c4d"


def test_server_discovers_adapter_skills_under_c4d():
    server = Cinema4dMcpServer(port=0)
    server.register_builtin_actions()

    names = {skill["name"] for skill in server.list_skills()}

    assert {"cinema4d-modeling", "cinema4d-session"}.issubset(names)
    assert server.load_skill("cinema4d-session") is True
    assert server.load_skill("cinema4d-modeling") is True


def test_skill_contracts_are_complete_and_bounded():
    names = set()
    for tools_path in SKILLS.glob("*/tools.yaml"):
        payload = yaml.safe_load(tools_path.read_text(encoding="utf-8"))
        for tool in payload["tools"]:
            assert tool["name"] not in names
            names.add(tool["name"])
            assert (tools_path.parent / tool["source_file"]).is_file()
            assert tool["input_schema"]["additionalProperties"] is False
            assert tool["output_schema"]["type"] == "object"
            assert "timeout_hint_secs" in tool
            assert tool["annotations"]["open_world_hint"] is False

    assert names == {
        "add_primitive",
        "create_document",
        "export_document",
        "get_capabilities",
        "get_status",
        "import_geometry",
        "inspect_document",
        "remove_object",
        "render_document",
        "save_copy",
        "transform_object",
        "validate_document",
    }


def test_public_sources_do_not_expose_arbitrary_python():
    text = "\n".join(
        path.read_text(encoding="utf-8")
        for path in (ROOT / "src" / "meshy_dcc_c4d").rglob("*")
        if path.is_file() and path.suffix in {".md", ".py", ".pyp", ".yaml"}
    ).lower()
    assert "exec(" not in text
    assert "eval(" not in text


def test_the_cinema4d_marker_is_not_an_empty_promise():
    """The marker is declared and CI excludes it, so it must have a user.

    An unused marker is worse than no marker: it advertises real-host capability
    the repo does not have. Either a test carries it or the declaration goes.
    """
    pyproject = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    assert 'markers=["cinema4d:' in pyproject

    users = [
        path.name
        for path in (ROOT / "tests").glob("*.py")
        if "pytest.mark.cinema4d" in path.read_text(encoding="utf-8")
    ]

    assert users, "no test uses the cinema4d marker; delete the marker instead"



GUI_SKILLS = ROOT / "src" / "meshy_dcc_c4d" / "gui" / "skills"


def test_gui_skill_contracts_are_complete_and_bounded():
    names = set()
    for tools_path in GUI_SKILLS.glob("*/tools.yaml"):
        payload = yaml.safe_load(tools_path.read_text(encoding="utf-8"))
        for tool in payload["tools"]:
            names.add(tool["name"])
            assert (tools_path.parent / tool["source_file"]).is_file()
            assert tool["input_schema"]["additionalProperties"] is False
            assert tool["output_schema"]["type"] == "object"
            assert "timeout_hint_secs" in tool
            assert tool["annotations"]["open_world_hint"] is False

    assert names == {"get_scene", "get_status", "import_model"}


def test_gui_server_serves_only_the_scene_skill():
    from meshy_dcc_c4d.gui.server import Cinema4dGuiServer
    from meshy_dcc_c4d.gui.transport import BridgeConfig, PluginBridgeTransport

    transport = PluginBridgeTransport(BridgeConfig("127.0.0.1", 9, "t" * 64))
    server = Cinema4dGuiServer(transport, host_pid=4242, host_version="2027.1.0", port=0)
    server.register_builtin_actions()

    names = {skill["name"] for skill in server.list_skills()}

    assert "cinema4d-scene" in names
    assert not {"cinema4d-modeling", "cinema4d-session"} & names
    assert server.load_skill("cinema4d-scene") is True
