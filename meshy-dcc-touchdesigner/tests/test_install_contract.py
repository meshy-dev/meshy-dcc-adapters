"""The packaged installer: what ``bin/meshy-dcc-touchdesigner`` writes, reports and removes.

``meshy-dcc install --dcc-type touchdesigner`` extracts the package and runs
``bin/meshy-dcc-touchdesigner install --dcc-path <TouchDesigner> --yes --json``;
removal runs ``uninstall --yes --json``. These tests run the same CLI against a
fake package payload and a fake TouchDesigner app bundle.
"""

from __future__ import annotations

import io
import json
import os
import plistlib
import subprocess
import sys
from pathlib import Path

import pytest

from meshy_dcc_touchdesigner.__version__ import __version__ as ADAPTER_VERSION


@pytest.fixture
def home(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr("pathlib.Path.home", lambda: home)
    monkeypatch.setenv("HOME", str(home))
    for name in (
        "MESHY_DCC_TOUCHDESIGNER_INTEGRATION_ROOT",
        "MESHY_DCC_TOUCHDESIGNER_BOOTSTRAP_ERROR_LOG",
        "MESHY_DCC_TOUCHDESIGNER_PATH",
        "MESHY_DCC_TOUCHDESIGNER_VERSION",
        "MESHY_DCC_INSTALL_PYTHON",
    ):
        monkeypatch.delenv(name, raising=False)
    return home


@pytest.fixture
def payload(tmp_path, monkeypatch):
    """A package's ``plugin/python`` folder holding both packages."""
    payload = tmp_path / "pkg" / "plugin" / "python"
    for name in ("meshy_dcc_core", "meshy_dcc_touchdesigner"):
        (payload / name).mkdir(parents=True)
        (payload / name / "__init__.py").write_text("", encoding="utf-8")
    monkeypatch.setattr("meshy_dcc_touchdesigner.install_host.payload_dir", lambda: payload)
    return payload


def _app(tmp_path, version="2025.30060.0", name="TouchDesigner.app"):
    app = tmp_path / "Applications" / name
    executable = app / "Contents" / "MacOS" / "TouchDesigner"
    executable.parent.mkdir(parents=True)
    executable.write_bytes(b"")
    with (app / "Contents" / "Info.plist").open("wb") as stream:
        plistlib.dump({"CFBundleShortVersionString": version}, stream)
    return executable


@pytest.fixture
def host(tmp_path):
    return _app(tmp_path)


def _run(capsys, *argv):
    from meshy_dcc_touchdesigner import cli

    code = cli.main(list(argv))
    out = capsys.readouterr().out
    return code, json.loads(out)


def _install(capsys, host, *extra):
    return _run(capsys, "install", "--dcc-path", str(host), "--yes", "--json", *extra)


def _files(root: Path) -> set[str]:
    return {str(path.relative_to(root)) for path in root.rglob("*")}


# ── install ───────────────────────────────────────────────────────────────────


def test_install_writes_the_bootstrap_and_execute_dat_and_exits_zero(home, payload, host, capsys):
    code, report = _install(capsys, host)

    assert code == 0
    assert report["status"] == "ok"
    assert report["installation_state"] == "current"
    assert report["adapter_version"] == ADAPTER_VERSION
    assert report["touchdesigner_version"] == "2025.30060.0"
    assert report["adapter_path"] == str(payload)
    root = home / ".meshy-dcc" / "touchdesigner"
    assert report["integration_root"] == str(root)
    bootstrap = (root / "bootstrap.py").read_text(encoding="utf-8")
    assert f"_ADAPTER_PATH = {str(payload)!r}" in bootstrap
    execute_dat = (root / "execute_dat.py").read_text(encoding="utf-8")
    assert repr(str(root / "bootstrap.py")) in execute_dat
    assert "def onStart():" in execute_dat and "def onExit():" in execute_dat

    receipt = json.loads((home / ".meshy-dcc" / "receipts" / "touchdesigner.json").read_text(encoding="utf-8"))
    assert receipt["owner"] == "meshy-dcc-touchdesigner"
    assert receipt["adapter_path"] == str(payload)
    assert receipt["mode"] == "package"
    assert {Path(item["path"]).name for item in receipt["files"]} == {"bootstrap.py", "execute_dat.py"}

    (step,) = report["next_steps"]
    assert step["id"] == "create-execute-dat"
    assert step["file_edit"] == {
        "path": "touchdesigner://current-project/execute-dat/meshy_dcc_startup",
        "action": "create",
        "content": execute_dat,
    }
    assert "Start" in step["description"] and "Exit" in step["description"]


def test_install_writes_only_its_three_files(home, payload, host, capsys, tmp_path):
    before = _files(tmp_path)

    assert _install(capsys, host)[0] == 0

    added = _files(tmp_path) - before
    assert added == {
        "home/.meshy-dcc",
        "home/.meshy-dcc/touchdesigner",
        "home/.meshy-dcc/touchdesigner/bootstrap.py",
        "home/.meshy-dcc/touchdesigner/execute_dat.py",
        "home/.meshy-dcc/receipts",
        "home/.meshy-dcc/receipts/touchdesigner.json",
    }


def test_install_twice_changes_nothing_the_second_time(home, payload, host, capsys):
    assert _install(capsys, host)[0] == 0
    code, report = _install(capsys, host)

    assert code == 0
    stage = next(step for step in report["steps"] if step["id"] == "stage-bootstrap")
    assert stage["changed"] is False


def test_install_follows_a_moved_package(home, payload, host, capsys, tmp_path, monkeypatch):
    assert _install(capsys, host)[0] == 0
    moved = tmp_path / "pkg2" / "plugin" / "python"
    payload.parent.parent.rename(tmp_path / "pkg2")
    monkeypatch.setattr("meshy_dcc_touchdesigner.install_host.payload_dir", lambda: moved)

    code, report = _install(capsys, host)

    assert code == 0
    bootstrap = (home / ".meshy-dcc" / "touchdesigner" / "bootstrap.py").read_text(encoding="utf-8")
    assert repr(str(moved)) in bootstrap
    assert report["installation_state"] == "current"


def test_dry_run_and_missing_yes_write_nothing(home, payload, host, capsys):
    code, report = _run(capsys, "install", "--dcc-path", str(host), "--dry-run", "--json")
    assert (code, report["status"]) == (0, "planned")
    code, report = _run(capsys, "install", "--dcc-path", str(host), "--json")
    assert (code, report["status"], report["failure"]["stage"]) == (30, "failed", "confirmation")
    assert not (home / ".meshy-dcc").exists()


def test_an_incomplete_package_is_refused(home, payload, host, capsys):
    (payload / "meshy_dcc_core" / "__init__.py").unlink()
    (payload / "meshy_dcc_core").rmdir()

    code, report = _install(capsys, host)

    assert code == 10
    assert report["failure"]["stage"] == "payload"
    assert not (home / ".meshy-dcc").exists()


def test_files_this_installer_did_not_write_are_never_replaced(home, payload, host, capsys):
    root = home / ".meshy-dcc" / "touchdesigner"
    root.mkdir(parents=True)
    (root / "bootstrap.py").write_text("print('mine')\n", encoding="utf-8")

    code, report = _install(capsys, host)

    assert code == 30
    assert report["failure"]["stage"] == "ownership"
    assert (root / "bootstrap.py").read_text(encoding="utf-8") == "print('mine')\n"
    assert not (root / "execute_dat.py").exists()


def test_the_integration_root_can_be_moved_for_isolated_runs(home, payload, host, capsys, tmp_path, monkeypatch):
    root = tmp_path / "isolated"
    monkeypatch.setenv("MESHY_DCC_TOUCHDESIGNER_INTEGRATION_ROOT", str(root))

    assert _install(capsys, host)[0] == 0
    assert (root / "bootstrap.py").is_file() and (root / "execute_dat.py").is_file()
    assert not (home / ".meshy-dcc" / "touchdesigner").exists()


# ── host discovery ────────────────────────────────────────────────────────────


@pytest.mark.parametrize(("version", "expected"), [("2025.30060", "2025.30060"), ("2025.30060.0", "2025.30060.0")])
def test_the_app_bundle_version_is_read_from_info_plist(home, payload, tmp_path, capsys, version, expected):
    host = _app(tmp_path, version)
    code, report = _install(capsys, host)
    assert (code, report["touchdesigner_version"]) == (0, expected)


def test_the_app_bundle_itself_is_accepted_as_dcc_path(home, payload, host, capsys):
    app = host.parents[2]
    code, report = _run(capsys, "install", "--dcc-path", str(app), "--yes", "--json")
    assert code == 0
    assert report["dcc_path"] == str(host.resolve())


def test_touchdesigner_older_than_2025_is_refused(home, payload, tmp_path, capsys):
    code, report = _install(capsys, _app(tmp_path, "2023.12370"))
    assert (code, report["failure"]["stage"]) == (10, "host_version")


def test_a_host_without_a_readable_version_still_installs(home, payload, tmp_path, capsys):
    executable = tmp_path / "Derivative" / "TouchDesigner" / "bin" / "TouchDesigner.exe"
    executable.parent.mkdir(parents=True)
    executable.write_bytes(b"")

    code, report = _install(capsys, executable)

    assert code == 0
    assert report["touchdesigner_version"] == "unknown"
    preflight = next(step for step in report["steps"] if step["id"] == "preflight")
    assert "version" in preflight["message"]


def test_a_missing_host_is_a_preflight_failure(home, payload, tmp_path, capsys):
    code, report = _install(capsys, tmp_path / "nowhere" / "TouchDesigner")
    assert (code, report["failure"]["stage"]) == (10, "host")


# ── the files TouchDesigner runs ─────────────────────────────────────────────


def _stub_adapter(payload: Path, body: str) -> None:
    (payload / "meshy_dcc_touchdesigner" / "__init__.py").write_text(body, encoding="utf-8")


def _run_bootstrap(home: Path, bootstrap: Path):
    env = {**os.environ, "HOME": str(home)}
    env.pop("MESHY_DCC_TOUCHDESIGNER_BOOTSTRAP_ERROR_LOG", None)
    return subprocess.run(
        [sys.executable, "-I", "-S", "-c", "import runpy, sys; runpy.run_path(sys.argv[1])", str(bootstrap)],
        capture_output=True,
        text=True,
        env=env,
        timeout=30,
        check=False,
    )


def test_the_bootstrap_starts_the_adapter_from_the_package(home, payload, host, capsys):
    _stub_adapter(
        payload,
        "import sys\n"
        "def start_server():\n"
        "    class S: mcp_url = 'http://127.0.0.1:1/mcp:' + __file__\n"
        "    return S()\n",
    )
    assert _install(capsys, host)[0] == 0

    completed = _run_bootstrap(home, home / ".meshy-dcc" / "touchdesigner" / "bootstrap.py")

    assert completed.returncode == 0, completed.stderr
    assert str(payload / "meshy_dcc_touchdesigner" / "__init__.py") in completed.stdout
    log = home / ".meshy-dcc" / "logs" / "touchdesigner-bootstrap.jsonl"
    assert json.loads(log.read_text(encoding="utf-8").splitlines()[-1])["success"] is True


def test_the_bootstrap_records_a_package_that_is_gone(home, payload, host, capsys, tmp_path):
    assert _install(capsys, host)[0] == 0
    (tmp_path / "pkg").rename(tmp_path / "deleted")

    completed = _run_bootstrap(home, home / ".meshy-dcc" / "touchdesigner" / "bootstrap.py")

    assert completed.returncode != 0
    record = json.loads((home / ".meshy-dcc" / "logs" / "touchdesigner-bootstrap.jsonl").read_text().splitlines()[-1])
    assert record["success"] is False
    assert "meshy-dcc install --dcc-type touchdesigner" in record["reason"]


def test_on_exit_does_not_import_an_adapter_that_never_started(home, payload, host, capsys, monkeypatch):
    assert _install(capsys, host)[0] == 0
    namespace: dict = {}
    source = (home / ".meshy-dcc" / "touchdesigner" / "execute_dat.py").read_text(encoding="utf-8")
    exec(compile(source, "execute_dat", "exec"), namespace)

    monkeypatch.delitem(sys.modules, "meshy_dcc_touchdesigner")
    namespace["onExit"]()

    assert "meshy_dcc_touchdesigner" not in sys.modules


# ── status and verify ─────────────────────────────────────────────────────────


def test_status_keeps_pointing_at_the_execute_dat_until_touchdesigner_ran_it(home, payload, host, capsys):
    assert _run(capsys, "status", "--json")[1]["installation_state"] == "fresh"
    assert _install(capsys, host)[0] == 0

    code, report = _run(capsys, "status", "--json")
    assert code == 0
    assert [step["id"] for step in report["next_steps"]] == ["create-execute-dat", "verify"]

    log = home / ".meshy-dcc" / "logs" / "touchdesigner-bootstrap.jsonl"
    log.parent.mkdir(parents=True)
    log.write_text(json.dumps({"stage": "initialize", "success": True}) + "\n", encoding="utf-8")
    report = _run(capsys, "status", "--json")[1]
    assert [step["id"] for step in report["next_steps"]] == ["verify"]


def test_verify_reaches_the_running_touchdesigner(home, payload, host, capsys, monkeypatch):
    assert _install(capsys, host)[0] == 0
    registry = Path(os.environ["MESHY_DCC_REGISTRY_DIR"])
    registry.mkdir(parents=True)
    (registry / "services.json").write_text(
        json.dumps(
            [
                {
                    "dcc_type": "touchdesigner",
                    "instance_id": "td-test",
                    "pid": os.getpid(),
                    "host": "127.0.0.1",
                    "port": 43210,
                }
            ]
        ),
        encoding="utf-8",
    )
    probes = []

    def probe(request, *, timeout):
        assert request.get_header("Accept") == "application/json, text/event-stream"
        payload = json.loads(request.data)
        assert payload["method"] == "tools/call"
        params = payload["params"]
        probes.append((request.full_url, params["name"], params["arguments"]))
        return io.BytesIO(b'{"jsonrpc":"2.0","id":"install-verify","result":{"isError":false}}')

    monkeypatch.setattr("urllib.request.urlopen", probe)
    code, report = _run(capsys, "verify", "--json", "--timeout", "1")

    assert code == 0
    assert report["verify"]["directly_usable"] is True
    assert report["verify"]["import"] == {"success": True, "adapter_path": str(payload)}
    assert probes == [
        ("http://127.0.0.1:43210/mcp", "load_skill", {"skill_name": "touchdesigner-scripting"}),
        ("http://127.0.0.1:43210/mcp", "touchdesigner_scripting__get_project_info", {}),
    ]


def test_verify_says_which_stage_failed(home, payload, host, capsys, tmp_path):
    code, report = _run(capsys, "verify", "--json")
    assert (code, report["verify"]["failure_stage"]) == (40, "artifact")

    assert _install(capsys, host)[0] == 0
    code, report = _run(capsys, "verify", "--json", "--timeout", "0")
    assert (code, report["verify"]["failure_stage"], report["verify"]["failure_reason"]) == (
        40,
        "readiness",
        "No TouchDesigner instance is registered.",
    )

    (tmp_path / "pkg").rename(tmp_path / "deleted")
    code, report = _run(capsys, "verify", "--json", "--timeout", "0")
    assert (code, report["verify"]["failure_stage"]) == (40, "import")


# ── uninstall ─────────────────────────────────────────────────────────────────


def test_uninstall_leaves_nothing_behind(home, payload, host, capsys):
    assert _install(capsys, host)[0] == 0
    log = home / ".meshy-dcc" / "logs" / "touchdesigner-bootstrap.jsonl"
    log.parent.mkdir(parents=True)
    log.write_text('{"success": true}\n', encoding="utf-8")

    code, report = _run(capsys, "uninstall", "--yes", "--json")

    assert (code, report["status"], report["installation_state"]) == (0, "ok", "fresh")
    assert not (home / ".meshy-dcc").exists()
    assert report["next_steps"][0]["id"] == "remove-execute-dat"


def test_uninstall_keeps_what_others_put_next_to_it(home, payload, host, capsys):
    assert _install(capsys, host)[0] == 0
    other = home / ".meshy-dcc" / "receipts" / "blender.json"
    other.write_text("{}", encoding="utf-8")
    note = home / ".meshy-dcc" / "touchdesigner" / "notes.txt"
    note.write_text("user file", encoding="utf-8")

    assert _run(capsys, "uninstall", "--yes", "--json")[0] == 0

    assert other.read_text(encoding="utf-8") == "{}"
    assert note.read_text(encoding="utf-8") == "user file"
    assert sorted(_files(home / ".meshy-dcc")) == [
        "receipts",
        "receipts/blender.json",
        "touchdesigner",
        "touchdesigner/notes.txt",
    ]


def test_uninstall_without_an_install_is_a_no_op(home, payload, capsys):
    code, report = _run(capsys, "uninstall", "--yes", "--json")
    assert (code, report["status"]) == (0, "ok")
    assert report["steps"][0]["changed"] is False
    assert not (home / ".meshy-dcc").exists()


def test_uninstall_refuses_files_it_cannot_prove_it_wrote(home, payload, capsys):
    root = home / ".meshy-dcc" / "touchdesigner"
    root.mkdir(parents=True)
    (root / "execute_dat.py").write_text("mine", encoding="utf-8")

    code, report = _run(capsys, "uninstall", "--yes", "--json")

    assert (code, report["failure"]["stage"]) == (30, "ownership")
    assert (root / "execute_dat.py").read_text(encoding="utf-8") == "mine"


def test_uninstall_needs_yes(home, payload, host, capsys):
    assert _install(capsys, host)[0] == 0
    code, report = _run(capsys, "uninstall", "--json")
    assert (code, report["failure"]["stage"]) == (30, "confirmation")
    assert (home / ".meshy-dcc" / "touchdesigner" / "bootstrap.py").is_file()


# ── the published report schema ───────────────────────────────────────────────


def test_every_report_satisfies_the_published_schema(home, payload, host, capsys, monkeypatch):
    from meshy_dcc_core.deployment import validate_install_sop_report

    native = pytest.importorskip("meshy_dcc_core._core")
    if not callable(getattr(native, "_validate_install_sop_report_json", None)):
        pytest.skip("this meshy-dcc-core build has no Install SOP validator")
    from meshy_dcc_touchdesigner import install_lifecycle

    monkeypatch.setattr(install_lifecycle, "wait_for_touchdesigner_ready", lambda _: {"success": True})
    for argv in (
        ("install", "--dcc-path", str(host), "--dry-run", "--json"),
        ("install", "--dcc-path", str(host), "--yes", "--json"),
        ("status", "--json"),
        ("verify", "--json"),
        ("uninstall", "--dry-run", "--json"),
        ("uninstall", "--yes", "--json"),
        ("install", "--dcc-path", str(host), "--json"),
    ):
        validate_install_sop_report(_run(capsys, *argv)[1])


def test_uninstall_follows_the_root_the_receipt_recorded(home, payload, host, capsys, tmp_path, monkeypatch):
    moved = tmp_path / "isolated"
    monkeypatch.setenv("MESHY_DCC_TOUCHDESIGNER_INTEGRATION_ROOT", str(moved))
    assert _install(capsys, host)[0] == 0
    monkeypatch.delenv("MESHY_DCC_TOUCHDESIGNER_INTEGRATION_ROOT")

    code, report = _run(capsys, "uninstall", "--yes", "--json")

    assert (code, report["status"]) == (0, "ok")
    assert not moved.exists()
    assert not (home / ".meshy-dcc").exists()


def test_install_to_another_root_waits_for_the_old_one_to_be_removed(
    home, payload, host, capsys, tmp_path, monkeypatch
):
    moved = tmp_path / "isolated"
    monkeypatch.setenv("MESHY_DCC_TOUCHDESIGNER_INTEGRATION_ROOT", str(moved))
    assert _install(capsys, host)[0] == 0
    monkeypatch.delenv("MESHY_DCC_TOUCHDESIGNER_INTEGRATION_ROOT")

    code, report = _install(capsys, host)

    assert (code, report["failure"]["stage"]) == (30, "ownership")
    assert str(moved) in report["failure"]["reason"]
    assert (moved / "bootstrap.py").is_file()
    assert not (home / ".meshy-dcc" / "touchdesigner").exists()


def test_uninstall_removes_the_default_bootstrap_log_and_keeps_a_moved_one(
    home, payload, host, capsys, tmp_path, monkeypatch
):
    monkeypatch.delenv("MESHY_DCC_TOUCHDESIGNER_BOOTSTRAP_ERROR_LOG", raising=False)
    assert _install(capsys, host)[0] == 0
    default_log = home / ".meshy-dcc" / "logs" / "touchdesigner-bootstrap.jsonl"
    default_log.parent.mkdir()
    default_log.write_text('{"success": true}\n', encoding="utf-8")
    moved_log = tmp_path / "logs" / "td-bootstrap.jsonl"
    moved_log.parent.mkdir()
    moved_log.write_text('{"success": true}\n', encoding="utf-8")
    monkeypatch.setenv("MESHY_DCC_TOUCHDESIGNER_BOOTSTRAP_ERROR_LOG", str(moved_log))

    code, report = _run(capsys, "uninstall", "--yes", "--json")
    assert code == 0

    assert not (home / ".meshy-dcc").exists()
    assert moved_log.read_text(encoding="utf-8") == '{"success": true}\n'
    assert report["steps"][0]["kept"] == [{"path": str(moved_log), "why": report["steps"][0]["kept"][0]["why"]}]


def test_the_bootstrap_also_reads_path_files_in_a_development_site_packages(home, tmp_path):
    from meshy_dcc_touchdesigner.bootstrap import render_bootstrap

    site = tmp_path / "site-packages"
    source = tmp_path / "checkout" / "src"
    (source / "meshy_dcc_touchdesigner").mkdir(parents=True)
    (source / "meshy_dcc_touchdesigner" / "__init__.py").write_text(
        "def start_server():\n    class S: mcp_url = 'from-editable-install'\n    return S()\n", encoding="utf-8"
    )
    site.mkdir()
    (site / "__editable__.meshy_dcc_touchdesigner-0.1.0.pth").write_text(str(source) + "\n", encoding="utf-8")
    bootstrap = tmp_path / "bootstrap.py"
    bootstrap.write_text(render_bootstrap(repr(str(site))), encoding="utf-8")

    completed = _run_bootstrap(home, bootstrap)

    assert completed.returncode == 0, completed.stderr
    assert "from-editable-install" in completed.stdout
