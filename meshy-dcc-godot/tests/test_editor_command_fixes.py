"""Run the editor command fixes against a disposable headless project."""

import base64
import os
import shutil
import socket
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).parents[1]
GODOT = os.environ.get("GODOT_TEST_EXECUTABLE")
PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR4nGP4z8DwHwAFAAH/"
    "iZk9HQAAAABJRU5ErkJggg=="
)


@pytest.mark.skipif(not GODOT, reason="set GODOT_TEST_EXECUTABLE for the real editor regression")
def test_editor_commands_persist_validate_and_report_honestly(tmp_path: Path):
    project = tmp_path / "project"
    shutil.copytree(
        ROOT / "src/meshy_dcc_godot/godot_addon/addons/meshy_dcc_godot",
        project / "addons/meshy_dcc_godot",
    )
    driver = project / "addons/command_test"
    driver.mkdir()
    shutil.copy2(ROOT / "tests/godot_project/editor_command_smoke.gd", driver / "plugin.gd")
    (driver / "plugin.cfg").write_text(
        '[plugin]\nname="Command regression"\ndescription="Disposable test"\n'
        'author="Meshy"\nversion="1"\nscript="plugin.gd"\n',
        encoding="utf-8",
    )
    (project / "project.godot").write_text(
        'config_version=5\n[application]\nconfig/name="Command regression"\n'
        '[editor_plugins]\nenabled=PackedStringArray("res://addons/command_test/plugin.cfg")\n'
        '[rendering]\nrenderer/rendering_method="gl_compatibility"\n',
        encoding="utf-8",
    )
    (project / "main.tscn").write_text(
        '[gd_scene format=3]\n[node name="Main" type="Node3D"]\n', encoding="utf-8"
    )
    (project / "ok.gd").write_text("extends Node\n", encoding="utf-8")
    (project / "custom_node.gd").write_text(
        "extends Node3D\nclass_name ExampleNode\n"
        'func _init():\n\tEngine.set_meta("gameplay_node_initialized", true)\n',
        encoding="utf-8",
    )
    (project / "custom_object.gd").write_text(
        "extends Object\nclass_name ExampleObject\n", encoding="utf-8"
    )
    (project / "tool_node.gd").write_text(
        "@tool\nextends Node3D\nclass_name ExampleToolNode\n"
        'func _init(_value: String = ""):\n\tEngine.set_meta("tool_node_initialized", true)\n',
        encoding="utf-8",
    )
    (project / "required_tool.gd").write_text(
        "@tool\nextends Node3D\nclass_name RequiredToolNode\n"
        "var label: String\nfunc _init(value: String):\n\tlabel = value\n",
        encoding="utf-8",
    )
    (project / "required_gameplay.gd").write_text(
        "extends Node3D\nfunc _init(_value: String):\n\tpass\n",
        encoding="utf-8",
    )
    (project / "required_child.gd").write_text(
        'extends "res://required_gameplay.gd"\nclass_name RequiredGameplayNode\n',
        encoding="utf-8",
    )
    (project / "broken_node.gd").write_text(
        "extends Node\nclass_name SyntaxErrorNode\nfunc broken():\n\tvar value =\n",
        encoding="utf-8",
    )
    for name, dependency in (
        ("cycle_a", 'path="cycle_b.tscn"'),
        ("cycle_b", 'uid="uid://cbrpsnypxm0aa" path="cycle_a.tscn"'),
    ):
        (project / f"{name}.tscn").write_text(
            f'[gd_scene format=3]\n[ext_resource type="PackedScene" {dependency} id="1"]\n'
            f'[node name="{name}" type="Node"]\n'
            '[node name="Child" parent="." instance=ExtResource("1")]\n',
            encoding="utf-8",
        )
    (project / "order_base.tscn").write_text(
        '[gd_scene format=3]\n[node name="Base" type="Node"]\n'
        '[node name="A" type="Node" parent="."]\n'
        '[node name="B" type="Node" parent="."]\n',
        encoding="utf-8",
    )
    (project / "order_middle.tscn").write_text(
        '[gd_scene format=3]\n'
        '[ext_resource type="PackedScene" path="res://order_base.tscn" id="1"]\n'
        '[node name="Middle" instance=ExtResource("1")]\n'
        '[node name="X" type="Node" parent="." index="0"]\n',
        encoding="utf-8",
    )
    (project / "order_final.tscn").write_text(
        '[gd_scene format=3]\n'
        '[ext_resource type="PackedScene" path="res://order_middle.tscn" id="1"]\n'
        '[node name="Final" instance=ExtResource("1")]\n'
        '[node name="Y" type="Node" parent="." index="0"]\n'
        '[node name="X" parent="." index="1"]\n'
        'process_mode = 4\n',
        encoding="utf-8",
    )
    (project / "branch.tscn").write_text(
        '[gd_scene format=3]\n[node name="Branch" type="Node3D"]\n'
        '[node name="Child" type="Node" parent="." groups=["saved"]]\n',
        encoding="utf-8",
    )
    (project / "collision_base.tscn").write_text(
        '[gd_scene format=3]\n[node name="Base" type="Node3D"]\n'
        '[node name="Marker" type="Node3D" parent="." groups=["base"]]\n',
        encoding="utf-8",
    )
    (project / "collision_derived.tscn").write_text(
        '[gd_scene format=3]\n'
        '[ext_resource type="PackedScene" path="res://collision_base.tscn" id="1"]\n'
        '[node name="Derived" instance=ExtResource("1")]\n'
        '[node name="Marker" type="Marker3D" parent="." groups=["derived"]]\n',
        encoding="utf-8",
    )
    (project / "collision_instance.tscn").write_text(
        '[gd_scene format=3]\n'
        '[ext_resource type="PackedScene" path="res://collision_base.tscn" id="1"]\n'
        '[ext_resource type="PackedScene" path="res://branch.tscn" id="2"]\n'
        '[node name="Derived" instance=ExtResource("1")]\n'
        '[node name="Marker" parent="." instance=ExtResource("2")]\n',
        encoding="utf-8",
    )
    (project / "other.tscn").write_text(
        '[gd_scene format=3]\n'
        '[ext_resource type="PackedScene" path="res://branch.tscn" id="1"]\n'
        '[ext_resource type="Script" path="res://tool_node.gd" id="2"]\n'
        '[node name="Other" instance=ExtResource("1")]\n'
        'script = ExtResource("2")\n'
        '[node name="Nested" parent="." instance=ExtResource("1")]\n',
        encoding="utf-8",
    )
    (project / "icon.png").write_bytes(PNG)
    env = dict(os.environ)
    env.update(
        HOME=str(tmp_path / "home"),
        CFFIXED_USER_HOME=str(tmp_path / "home"),
        XDG_DATA_HOME=str(tmp_path / "data"),
        XDG_CONFIG_HOME=str(tmp_path / "config"),
        XDG_CACHE_HOME=str(tmp_path / "cache"),
        MESHY_DCC_TELEMETRY="0",
        MESHY_DCC_DISABLE_UPDATE_CHECK="1",
    )
    with socket.socket() as reserved:
        reserved.bind(("127.0.0.1", 0))
        env["MESHY_DCC_GODOT_BRIDGE_URL"] = f"ws://127.0.0.1:{reserved.getsockname()[1]}"
        result = subprocess.run(
            [GODOT, "--headless", "--disable-crash-handler", "--editor", "--path", str(project)],
            env=env,
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
    output = result.stdout + result.stderr
    assert result.returncode == 0, output
    assert "EDITOR_COMMAND_SMOKE_OK" in output, output
    assert "Cannot get class ''" not in result.stderr, output


def test_toolbar_creation_is_after_export_guard():
    source = (
        ROOT / "src/meshy_dcc_godot/godot_addon/addons/meshy_dcc_godot/plugin.gd"
    ).read_text(encoding="utf-8")
    enter_tree = source.split("func _enter_tree() -> void:", 1)[1].split("\nfunc ", 1)[0]
    exit_tree = source.split("func _exit_tree() -> void:", 1)[1].split("\nfunc ", 1)[0]
    export_guard = "if _inert:\n\t\tset_process(false)\n\t\treturn"
    assert enter_tree.index(export_guard) < enter_tree.index("_setup_menu()")
    assert "remove_control_from_container(CONTAINER_TOOLBAR, _menu_button)" in exit_tree
