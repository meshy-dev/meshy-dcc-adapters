"""Project setup for `meshy-dcc start-instance` and the consent-gated safe stop."""

import json
from pathlib import Path

import pytest

from meshy_dcc_godot import install as install_module
from meshy_dcc_godot._safe_stop import handle_stop_request
from meshy_dcc_godot.install import (
    INSTALL_EXIT_OK,
    INSTALL_EXIT_PREFLIGHT,
    LAUNCH_PLAN_RELATIVE_PATH,
    SIDECAR_CONFIG_RELATIVE_PATH,
    main,
)


def executable(path: Path) -> Path:
    path.write_text("#!/bin/sh\n", encoding="utf-8")
    path.chmod(0o755)
    return path


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "project"
    root.mkdir()
    (root / "project.godot").write_text("[application]\n", encoding="utf-8")
    godot = executable(tmp_path / "Godot")
    monkeypatch.setattr(
        install_module,
        "_probe_godot",
        lambda _path: {"path": str(godot), "version": "4.7.2.stable", "version_tuple": (4, 7, 2)},
    )
    monkeypatch.setenv("MESHY_DCC_GODOT_EXECUTABLE", str(godot))
    return root


def run(capsys, *argv: str) -> tuple[int, dict]:
    code = main(list(argv))
    return code, json.loads(capsys.readouterr().out)


def test_files_only_install_records_launch_plan_then_uninstall_removes_it(
    project: Path, tmp_path: Path, capsys, monkeypatch
):
    sidecar = executable(tmp_path / "meshy-dcc-godot-sidecar")
    install = [
        "install", str(project), "--yes", "--json", "--files-only", "--sidecar", str(sidecar)
    ]

    code, report = run(capsys, *install)
    assert code == INSTALL_EXIT_OK, report
    assert report["status"] == "ok"
    assert report["verify"]["readiness"] == {"success": False, "skipped": True}
    plan = json.loads((project / LAUNCH_PLAN_RELATIVE_PATH).read_text(encoding="utf-8"))
    assert plan == {
        "schema_version": 1,
        "dcc_type": "godot",
        "executable": str(tmp_path / "Godot"),
        "argv": ["{executable}", "--editor", "--path", "{project}"],
        "version": "4.7.2.stable",
        "project_markers": ["project.godot"],
    }
    config = json.loads((project / SIDECAR_CONFIG_RELATIVE_PATH).read_text(encoding="utf-8"))
    assert config["owner"] == "meshy-dcc-godot"
    assert config["sidecar"] == str(sidecar)
    assert (project / ".meshy-dcc" / ".gitignore").read_text(encoding="utf-8") == "*\n"

    # The same version again leaves the addon alone instead of parking a backup.
    code, report = run(capsys, *install)
    assert code == INSTALL_EXIT_OK, report
    assert report["install_mode"] == "current"
    assert not list((project / "addons").glob(".meshy_dcc_godot.*"))

    # A newer adapter over this one replaces the addon and removes the old copy.
    major_minor, patch = install_module.__version__.rsplit(".", 1)
    monkeypatch.setattr(install_module, "__version__", f"{major_minor}.{int(patch) + 1}")
    code, report = run(capsys, *install)
    assert code == INSTALL_EXIT_OK, report
    assert report["install_mode"] == "repair"
    assert not list((project / "addons").glob(".meshy_dcc_godot.*"))

    code, _ = run(capsys, "uninstall", str(project), "--yes", "--json")
    assert code == INSTALL_EXIT_OK
    assert not (project / LAUNCH_PLAN_RELATIVE_PATH).exists()
    assert not (project / SIDECAR_CONFIG_RELATIVE_PATH).exists()


def test_windows_config_names_the_python_the_plugin_starts(tmp_path: Path):
    project = tmp_path / "project"
    project.mkdir()
    godot = {"path": str(tmp_path / "Godot.exe"), "version": "4.7.2.stable"}
    sidecar = tmp_path / "bin" / "meshy-dcc-godot-sidecar.cmd"
    python = tmp_path / "python" / "python.exe"

    install_module._write_launch_files(project, godot, sidecar)
    config = json.loads((project / SIDECAR_CONFIG_RELATIVE_PATH).read_text(encoding="utf-8"))
    assert "python" not in config, "macOS keeps starting the sidecar script"

    install_module._write_launch_files(project, godot, sidecar, python)
    config = json.loads((project / SIDECAR_CONFIG_RELATIVE_PATH).read_text(encoding="utf-8"))
    assert config["python"] == str(python)
    assert config["sidecar"] == str(sidecar)


def test_missing_sidecar_fails_preflight_without_writing(project: Path, tmp_path: Path, capsys):
    code, report = run(
        capsys, "install", str(project), "--yes", "--json", "--sidecar", str(tmp_path / "absent")
    )
    assert code == INSTALL_EXIT_PREFLIGHT, report
    assert not (project / "addons").exists()
    assert not (project / ".meshy-dcc").exists()


class FakeEditor:
    def __init__(self, dirty, fail: bool = False):
        self.dirty, self.fail, self.calls = dirty, fail, []

    def __call__(self, method, params=None):
        self.calls.append((method, params))
        if self.fail:
            raise RuntimeError("Refusing to quit a different Godot project")
        if method == "meshy.session":
            return {"host_pid": 42, "workspace": "/p", "dirty": self.dirty}
        return {"quit_requested": True}


@pytest.mark.parametrize(
    ("body", "editor", "status", "reason", "quit_params"),
    [
        ({"instance_id": "other"}, FakeEditor(False), 409, "instance_mismatch", None),
        ({"instance_id": "i"}, FakeEditor(True), 409, "unsaved_changes", None),
        # An editor that cannot report unsaved state counts as unsaved.
        ({"instance_id": "i"}, FakeEditor(None), 409, "unsaved_changes", None),
        ({"instance_id": "i"}, FakeEditor(False, fail=True), 409, "host_refused", None),
        (
            {"instance_id": "i"},
            FakeEditor(False),
            202,
            None,
            {"expected_pid": 42, "workspace": "/p", "discard_unsaved": False},
        ),
        (
            {"instance_id": "i", "discard_unsaved": True},
            FakeEditor(None),
            202,
            None,
            {"expected_pid": 42, "workspace": "/p", "discard_unsaved": True},
        ),
    ],
)
def test_safe_stop_quits_only_saved_or_consented_editors(body, editor, status, reason, quit_params):
    code, reply = handle_stop_request(body, "i", editor)
    assert code == status
    assert reply.get("reason") == reason
    quits = [params for method, params in editor.calls if method == "meshy.quit"]
    assert quits == ([quit_params] if quit_params else [])


@pytest.mark.parametrize("existing", [False, True])
def test_runtime_cleanup_only_removes_generated_files(project, tmp_path, capsys, existing):
    settings = project / "project.godot"
    state = project / ".meshy-dcc"
    peer = 'MeshyDccRuntimePeer="*res://addons/meshy_dcc_godot/runtime_peer.gd"\r\n'
    other = '[autoload]\r\nPlayer="*res://player.gd"\r\n'
    original = other + (peer if existing else "") + "[application]\r\n" + peer
    settings.write_bytes(original.encode())
    if existing:
        state.mkdir()
        (state / ".gitignore").write_bytes(b"*\n")
        (state / "notes").write_text("keep")
    sidecar = executable(tmp_path / "sidecar")
    args = ["install", str(project), "--files-only", "--yes", "--json", "--sidecar", str(sidecar)]
    assert run(capsys, *args)[0] == 0
    addon = project / "addons" / "meshy_dcc_godot"
    uid = addon / "runtime_peer.gd.uid"
    uid.write_bytes(b"uid://cv0a8b4z2bqnt\n")
    if not existing:
        settings.write_bytes(settings.read_bytes().replace(other.encode(), (other + peer).encode()))
    else:
        (addon / "custom.gd.uid").write_bytes(b"uid://custom\n")
        (addon / "plugin.gd.uid").write_bytes(b"user content\n")
    assert run(capsys, *args)[0] == 0
    assert run(capsys, "uninstall", str(project), "--yes", "--json")[0] == 0
    assert settings.read_bytes() == original.encode()
    assert not uid.exists()
    if existing:
        assert (state / ".gitignore").read_bytes() == b"*\n"
        assert (state / "notes").read_text() == "keep"
        assert (addon / "custom.gd.uid").exists()
        assert (addon / "plugin.gd.uid").read_bytes() == b"user content\n"
    else:
        assert not addon.exists()
        assert not state.exists()


def test_runtime_cleanup_preserves_replaced_autoload_and_custom_plan(project, tmp_path, capsys):
    sidecar = executable(tmp_path / "sidecar")
    args = ["install", str(project), "--files-only", "--yes", "--json", "--sidecar", str(sidecar)]
    assert run(capsys, *args)[0] == 0
    settings = project / "project.godot"
    custom = '[autoload]\nMeshyDccRuntimePeer="*res://custom.gd"\n'
    settings.write_text(settings.read_text() + custom)
    plan = project / LAUNCH_PLAN_RELATIVE_PATH
    plan.write_text('{"dcc_type":"godot", "argv":["custom"]}')
    bootstrap = project / ".godot" / "meshy_dcc_godot_bootstrap.json"
    bootstrap.parent.mkdir(exist_ok=True)
    bootstrap.write_text('{"status":"stopped","message":"","engine_version":"4.7.2"}')
    assert run(capsys, "uninstall", str(project), "--yes", "--json")[0] == 0
    assert custom in settings.read_text()
    assert plan.is_file()
    assert not bootstrap.exists()


@pytest.mark.parametrize(
    "change", ["host", "adapter", "older_plan", "edited_config", "missing_plan", "missing_config"]
)
def test_runtime_cleanup_after_reinstall_without_sidecar(
    project, tmp_path, monkeypatch, capsys, change
):
    from meshy_dcc_godot import install_project

    sidecar = executable(tmp_path / "sidecar")
    args = [str(project), "--files-only", "--yes", "--json"]
    assert run(capsys, "install", *args, "--sidecar", str(sidecar))[0] == 0
    plan = project / LAUNCH_PLAN_RELATIVE_PATH
    config = project / SIDECAR_CONFIG_RELATIVE_PATH
    if change == "host":
        monkeypatch.setattr(
            install_module,
            "_probe_godot",
            lambda p: {"path": str(p), "version": "4.7.3.stable", "version_tuple": (4, 7, 3)},
        )
    elif change == "adapter":
        monkeypatch.setattr(install_project, "__version__", "1.2.3")
        monkeypatch.setattr(install_module, "__version__", "1.2.3")
    elif change == "older_plan":
        plan.write_text(json.dumps({**json.loads(plan.read_text()), "version": "4.7.1"}))
    elif change == "edited_config":
        config.write_text(json.dumps({**json.loads(config.read_text()), "sidecar": "custom"}))
    elif change == "missing_plan":
        plan.unlink()
    else:
        config.unlink()

    assert run(capsys, "install", *args)[0] == 0
    assert run(capsys, "uninstall", str(project), "--yes", "--json")[0] == 0
    assert not plan.exists()
    if change == "edited_config":
        assert json.loads(config.read_text())["sidecar"] == "custom"
    else:
        assert not (project / ".meshy-dcc").exists()


@pytest.mark.parametrize("upgrade", [False, True])
def test_runtime_cleanup_legacy_receipt_only_removes_exact_addon_peer(
    project, tmp_path, capsys, monkeypatch, upgrade
):
    from meshy_dcc_godot import install_project

    args = [str(project), "--files-only", "--yes", "--json"]
    sidecar = executable(tmp_path / "sidecar")
    assert run(capsys, "install", *args, "--sidecar", str(sidecar))[0] == 0
    receipt = install_project.receipt_path(project)
    data = json.loads(receipt.read_text())
    for key in ("runtime_peer_preexisting", "owns_ignore", "launch_hashes"):
        data.pop(key, None)
    receipt.write_text(json.dumps(data))
    settings = project / "project.godot"
    settings.write_text(
        settings.read_text() + '[autoload]\nPlayer="*res://player.gd"\n'
        'MeshyDccRuntimePeer="*res://addons/meshy_dcc_godot/runtime_peer.gd"\n'
    )
    if upgrade:
        monkeypatch.setattr(install_module, "__version__", "1.2.0")
        monkeypatch.setattr(install_project, "__version__", "1.2.0")
        assert run(capsys, "upgrade", *args)[0] == 0
        assert json.loads(receipt.read_text())["adapter_version"] == "1.2.0"
        assert "runtime_peer_preexisting" not in json.loads(receipt.read_text())
    assert run(capsys, "uninstall", str(project), "--yes", "--json")[0] == 0
    assert "MeshyDccRuntimePeer" not in settings.read_text()
    assert 'Player="*res://player.gd"' in settings.read_text()
    assert not (project / LAUNCH_PLAN_RELATIVE_PATH).exists()
    assert not (project / SIDECAR_CONFIG_RELATIVE_PATH).exists()
    assert (project / ".meshy-dcc" / ".gitignore").exists()


@pytest.mark.parametrize("upgrade", [False, True])
def test_runtime_cleanup_preserves_unverified_legacy_sidecar(
    project, tmp_path, capsys, monkeypatch, upgrade
):
    from meshy_dcc_godot import install_project

    args = [str(project), "--files-only", "--yes", "--json"]
    sidecar = executable(tmp_path / "sidecar")
    assert run(capsys, "install", *args, "--sidecar", str(sidecar))[0] == 0
    receipt = install_project.receipt_path(project)
    data = json.loads(receipt.read_text())
    del data["launch_hashes"]
    receipt.write_text(json.dumps(data))
    config = project / SIDECAR_CONFIG_RELATIVE_PATH
    custom = {**json.loads(config.read_text()), "sidecar": "custom", "adapter_version": "1.1.0"}
    config.write_text(json.dumps(custom))
    monkeypatch.setattr(install_module, "__version__", "1.2.0")
    monkeypatch.setattr(install_project, "__version__", "1.2.0")
    if upgrade:
        assert run(capsys, "upgrade", *args)[0] == 0
        assert "config" not in json.loads(receipt.read_text())["launch_hashes"]
    assert run(capsys, "uninstall", str(project), "--yes", "--json")[0] == 0
    assert json.loads(config.read_text()) == custom
