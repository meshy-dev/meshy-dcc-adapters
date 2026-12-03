import hashlib
import json
import plistlib
import subprocess
import sys
from pathlib import Path

import pytest

from meshy_dcc_touchdesigner.__version__ import __version__ as ADAPTER_VERSION


def _published_schema_const():
    """The ``schema_version`` value the published Install SOP schema pins."""
    from meshy_dcc_core.deployment import load_install_sop_schema

    return load_install_sop_schema()["properties"]["schema_version"]["const"]


def _configure_preflight(tmp_path, monkeypatch, expected_python=None):
    host = tmp_path / "TouchDesigner.2025.30000" / "bin" / "TouchDesigner.exe"
    host.parent.mkdir(parents=True)
    host.write_bytes(b"")
    monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)

    expected_python = Path(expected_python or sys.executable)

    def fake_run(command, **_kwargs):
        assert Path(command[0]).samefile(expected_python)
        payload = {
            "python_version": "3.11.10",
            "meshy-dcc-core": "0.2.4",
            "meshy-dcc-touchdesigner": ADAPTER_VERSION,
            "site_packages": str(tmp_path / "venv" / "Lib" / "site-packages"),
        }
        return subprocess.CompletedProcess(command, 0, stdout=json.dumps(payload), stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)
    return host


def test_report_schema_version_matches_the_published_schema_const():
    from meshy_dcc_touchdesigner.install_contract import SCHEMA_VERSION

    assert SCHEMA_VERSION == _published_schema_const()


def test_lifecycle_reports_satisfy_the_published_schema(tmp_path, monkeypatch, capsys):
    from meshy_dcc_core.deployment import validate_install_sop_report

    from meshy_dcc_touchdesigner import cli

    # The validator runs through the native ABI, which a pure-Python core build
    # does not ship. The const assertion above stays unconditional; only this
    # whole-document check is allowed to stand down.
    native_core = pytest.importorskip("meshy_dcc_core._core")
    if not callable(getattr(native_core, "_validate_install_sop_report_json", None)):
        pytest.skip("resolved meshy-dcc-core has no Install SOP validator ABI")

    host = _configure_preflight(tmp_path, monkeypatch)
    dcc_path = ["--dcc-path", str(host), "--python", sys.executable]

    # Every verb, on both a planned and an applied path: a schema violation on
    # any of them is a defect, not a style issue.
    assert cli.main(["install", "--dry-run", "--json", *dcc_path]) == 0
    validate_install_sop_report(json.loads(capsys.readouterr().out))

    assert cli.main(["status", "--json"]) == 0
    validate_install_sop_report(json.loads(capsys.readouterr().out))

    assert cli.main(["verify", "--json"]) == 40
    validate_install_sop_report(json.loads(capsys.readouterr().out))

    assert cli.main(["uninstall", "--dry-run", "--json"]) == 0
    validate_install_sop_report(json.loads(capsys.readouterr().out))


def test_preflight_treats_symlinked_python_as_the_same_interpreter(tmp_path, monkeypatch, capsys):
    from meshy_dcc_touchdesigner import cli

    real_python = tmp_path / "python3.11"
    real_python.write_bytes(b"")
    python_alias = tmp_path / "python"
    try:
        python_alias.symlink_to(real_python)
    except OSError as exc:
        pytest.skip(f"file symlinks are unavailable: {exc}")
    host = _configure_preflight(tmp_path, monkeypatch, expected_python=python_alias)

    code = cli.main(
        [
            "install",
            "--dry-run",
            "--json",
            "--dcc-path",
            str(host),
            "--python",
            str(python_alias),
        ]
    )

    assert code == 0
    assert json.loads(capsys.readouterr().out)["status"] == "planned"


def test_install_dry_run_plans_existing_release_bootstrap_without_writes(tmp_path, monkeypatch, capsys):
    from meshy_dcc_touchdesigner import cli

    host = _configure_preflight(tmp_path, monkeypatch)
    code = cli.main(
        [
            "install",
            "--dry-run",
            "--json",
            "--dcc-path",
            str(host),
            "--python",
            sys.executable,
        ]
    )

    report = json.loads(capsys.readouterr().out)
    stage = next(step for step in report["steps"] if step["id"] == "stage-bootstrap")
    assert code == 0
    # The report field is not the schema *artifact* revision (that one is 2 and
    # moves with core); it is the value the published schema pins via
    # `properties.schema_version.const`. Assert against the artifact so a core
    # drift breaks here instead of shipping invalid reports.
    assert report["schema_version"] == _published_schema_const()
    assert report["status"] == "planned"
    assert report["dcc_type"] == "touchdesigner"
    assert report["touchdesigner_version"] == "2025.30000"
    assert report["python_version"] == "3.11.10"
    assert stage["status"] == "planned"
    assert stage["source"] == "release-bootstrap"
    assert stage["bootstrap_sha256"]
    assert Path(stage["execute_dat_file"]).exists() is False
    assert len(report["next_steps"]) == 1
    assert report["next_steps"][0]["file_edit"]["path"].startswith("touchdesigner://")
    assert "onStart" in report["next_steps"][0]["file_edit"]["content"]
    assert Path(report["receipt_path"]).exists() is False


def test_install_stages_bootstrap_and_receipt_idempotently(tmp_path, monkeypatch, capsys):
    from meshy_dcc_touchdesigner import cli

    host = _configure_preflight(tmp_path, monkeypatch)
    arguments = [
        "install",
        "--yes",
        "--json",
        "--dcc-path",
        str(host),
        "--python",
        sys.executable,
    ]

    assert cli.main(arguments) == 0
    first = json.loads(capsys.readouterr().out)
    assert cli.main(arguments) == 0
    second = json.loads(capsys.readouterr().out)

    stage = next(step for step in first["steps"] if step["id"] == "stage-bootstrap")
    bootstrap = Path(stage["bootstrap_file"])
    execute_dat = Path(stage["execute_dat_file"])
    receipt = Path(first["receipt_path"])
    receipt_payload = json.loads(receipt.read_text(encoding="utf-8"))
    assert first["status"] == "ok"
    assert second["status"] == "ok"
    assert bootstrap.is_file()
    assert execute_dat.is_file()
    assert "start_server" in bootstrap.read_text(encoding="utf-8")
    assert execute_dat.read_text(encoding="utf-8") == first["next_steps"][0]["file_edit"]["content"]
    assert receipt_payload["owner"] == "meshy-dcc-touchdesigner"
    assert receipt_payload["files"][0]["sha256"]
    assert receipt_payload["dcc_path"] == str(host.resolve())
    assert second["installation_state"] == "current"


def test_status_distinguishes_repair_from_stale_version(tmp_path, monkeypatch, capsys):
    from meshy_dcc_touchdesigner import cli

    host = _configure_preflight(tmp_path, monkeypatch)
    arguments = [
        "install",
        "--yes",
        "--json",
        "--dcc-path",
        str(host),
        "--python",
        sys.executable,
    ]
    assert cli.main(arguments) == 0
    installed = json.loads(capsys.readouterr().out)
    stage = next(step for step in installed["steps"] if step["id"] == "stage-bootstrap")
    bootstrap = Path(stage["bootstrap_file"])
    receipt = Path(installed["receipt_path"])

    bootstrap.write_text("tampered", encoding="utf-8")
    assert cli.main(["status", "--json"]) == 0
    repair = json.loads(capsys.readouterr().out)
    assert repair["installation_state"] == "repair"
    assert repair["checks"]["artifact_hashes_match"] is False

    assert cli.main(arguments) == 0
    capsys.readouterr()
    payload = json.loads(receipt.read_text(encoding="utf-8"))
    payload["adapter_version"] = "0.0.9"
    receipt.write_text(json.dumps(payload), encoding="utf-8")
    assert cli.main(["status", "--json"]) == 0
    upgrade = json.loads(capsys.readouterr().out)
    assert upgrade["installation_state"] == "upgrade"
    assert upgrade["checks"]["artifact_hashes_match"] is True
    assert upgrade["checks"]["version_stamp_current"] is False


def test_status_and_uninstall_are_receipt_driven(tmp_path, monkeypatch, capsys):
    from meshy_dcc_touchdesigner import cli

    host = _configure_preflight(tmp_path, monkeypatch)
    install_arguments = [
        "install",
        "--yes",
        "--json",
        "--dcc-path",
        str(host),
        "--python",
        sys.executable,
    ]
    assert cli.main(install_arguments) == 0
    installed = json.loads(capsys.readouterr().out)
    receipt = Path(installed["receipt_path"])
    stage = next(step for step in installed["steps"] if step["id"] == "stage-bootstrap")
    artifacts = [Path(stage["bootstrap_file"]), Path(stage["execute_dat_file"])]

    def unexpected_run(*_args, **_kwargs):
        raise AssertionError("status and uninstall must not launch host or Python")

    monkeypatch.setattr(subprocess, "run", unexpected_run)
    assert cli.main(["status", "--json"]) == 0
    status = json.loads(capsys.readouterr().out)
    assert status["status"] == "ok"
    assert status["installation_state"] == "current"
    assert status["checks"]["artifact_hashes_match"] is True

    assert cli.main(["uninstall", "--yes", "--json"]) == 0
    first = json.loads(capsys.readouterr().out)
    assert cli.main(["uninstall", "--yes", "--json"]) == 0
    second = json.loads(capsys.readouterr().out)
    assert first["status"] == "ok"
    assert first["installation_state"] == "fresh"
    assert second["status"] == "ok"
    assert receipt.exists() is False
    assert all(path.exists() is False for path in artifacts)


def test_verify_reaches_target_import_and_typed_readiness(tmp_path, monkeypatch, capsys):
    from meshy_dcc_touchdesigner import cli, install_lifecycle

    host = _configure_preflight(tmp_path, monkeypatch)
    assert (
        cli.main(
            [
                "install",
                "--yes",
                "--json",
                "--dcc-path",
                str(host),
                "--python",
                sys.executable,
            ]
        )
        == 0
    )
    capsys.readouterr()
    readiness_calls = []

    def import_check(command, **_kwargs):
        assert "import meshy_dcc_touchdesigner" in command[-1]
        return subprocess.CompletedProcess(
            command,
            0,
            stdout=json.dumps({"success": True, "version": ADAPTER_VERSION}),
            stderr="",
        )

    def ready(timeout):
        readiness_calls.append(timeout)
        return {"success": True, "ready": True, "status": "ready"}

    monkeypatch.setattr(subprocess, "run", import_check)
    monkeypatch.setattr(install_lifecycle, "wait_for_touchdesigner_ready", ready)

    assert cli.main(["verify", "--json", "--timeout", "0.25"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["verify"]["directly_usable"] is True
    assert report["verify"]["artifact"]["success"] is True
    assert report["verify"]["import"]["success"] is True
    assert report["verify"]["readiness"]["success"] is True
    assert readiness_calls == [0.25]


def test_target_preflight_rejects_missing_site_packages(monkeypatch):
    from meshy_dcc_touchdesigner.install_contract import InstallFailure
    from meshy_dcc_touchdesigner.install_host import target_info

    payload = {
        "python_version": "3.11.10",
        "meshy-dcc-core": "0.2.4",
        "meshy-dcc-touchdesigner": ADAPTER_VERSION,
        "site_packages": "",
    }
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda command, **_kwargs: subprocess.CompletedProcess(command, 0, stdout=json.dumps(payload), stderr=""),
    )

    with pytest.raises(InstallFailure, match="site-packages") as caught:
        target_info(Path(sys.executable))

    assert caught.value.stage == "python"
    assert caught.value.exit_code == 10


def test_target_preflight_reports_malformed_python_version(monkeypatch):
    from meshy_dcc_touchdesigner.install_contract import InstallFailure
    from meshy_dcc_touchdesigner.install_host import target_info

    payload = {
        "python_version": "unknown",
        "meshy-dcc-core": "0.2.4",
        "meshy-dcc-touchdesigner": ADAPTER_VERSION,
        "site_packages": "site-packages",
        "mode": "python",
        "adapter_path": "site-packages",
    }
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda command, **_kwargs: subprocess.CompletedProcess(command, 0, stdout=json.dumps(payload), stderr=""),
    )

    with pytest.raises(InstallFailure, match="Python 3.11") as caught:
        target_info(Path(sys.executable))

    assert caught.value.stage == "python"
    assert caught.value.exit_code == 10


def test_target_preflight_reports_malformed_core_version(monkeypatch):
    from meshy_dcc_touchdesigner.install_contract import InstallFailure
    from meshy_dcc_touchdesigner.install_host import target_info

    payload = {
        "python_version": "3.11.10",
        "meshy-dcc-core": "unknown",
        "meshy-dcc-touchdesigner": ADAPTER_VERSION,
        "site_packages": "site-packages",
        "mode": "python",
        "adapter_path": "site-packages",
    }
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda command, **_kwargs: subprocess.CompletedProcess(command, 0, stdout=json.dumps(payload), stderr=""),
    )

    with pytest.raises(InstallFailure, match="invalid version") as caught:
        target_info(Path(sys.executable))

    assert caught.value.stage == "core"
    assert caught.value.exit_code == 10


def test_macos_bundle_version_is_discovered_from_info_plist(tmp_path, monkeypatch):
    from meshy_dcc_touchdesigner.install_host import resolve_touchdesigner, touchdesigner_version

    application = tmp_path / "TouchDesigner.app"
    executable = application / "Contents" / "MacOS" / "TouchDesigner"
    executable.parent.mkdir(parents=True)
    executable.write_bytes(b"")
    with (application / "Contents" / "Info.plist").open("wb") as stream:
        plistlib.dump({"CFBundleShortVersionString": "2025.30000"}, stream)
    monkeypatch.delenv("MESHY_DCC_TOUCHDESIGNER_VERSION", raising=False)

    assert resolve_touchdesigner(application) == executable.resolve()
    assert touchdesigner_version(executable) == "2025.30000"


def _owned_file_entries(root, *names):
    """Receipt `files` entries naming artifacts this adapter wrote."""
    return [{"path": str(root / name), "sha256": hashlib.sha256(b"managed").hexdigest()} for name in names]


def test_corrupt_receipt_schema_version_is_judged_not_owned(tmp_path):
    # Every lifecycle verb reads the receipt, and cli.py only handles InstallFailure:
    # an odd schema_version must make the receipt "not ours", never raise.
    from meshy_dcc_touchdesigner.install_files import receipt_owns

    root = tmp_path / "integration"
    root.mkdir()

    for corrupt in ([], {}, [1], {"a": 1}, True, 2, "1", None):
        receipt = {
            "schema_version": corrupt,
            "dcc_type": "touchdesigner",
            "owner": "meshy-dcc-touchdesigner",
            "integration_root": str(root),
            "files": _owned_file_entries(root, "bootstrap.py", "execute_dat.py"),
        }
        assert receipt_owns(receipt, root) is False


def test_receipt_write_side_is_decoupled_from_the_report_field(tmp_path):
    # The receipt is its own format; its version does not follow the report field.
    from meshy_dcc_touchdesigner.install_contract import (
        RECEIPT_SCHEMA_VERSION,
        SCHEMA_VERSION,
    )
    from meshy_dcc_touchdesigner.install_files import install_artifacts

    root = tmp_path / "integration"
    receipt = tmp_path / "receipt.json"
    report = {
        "integration_root": str(root),
        "receipt_path": str(receipt),
        "adapter_version": ADAPTER_VERSION,
        "core_version": "0.2.4",
        "touchdesigner_version": "2025.30000",
        "dcc_path": "TouchDesigner.exe",
        "python": "python.exe",
        "site_packages": "site-packages",
        "mode": "python",
        "adapter_path": "site-packages",
    }

    install_artifacts(report, {"bootstrap.py": "managed", "execute_dat.py": "managed"})

    written = json.loads(receipt.read_text(encoding="utf-8"))
    assert written["schema_version"] == RECEIPT_SCHEMA_VERSION == 1
    assert SCHEMA_VERSION == 1


def test_install_refuses_unowned_artifacts(tmp_path):
    from meshy_dcc_touchdesigner.install_contract import InstallFailure
    from meshy_dcc_touchdesigner.install_files import install_artifacts

    root = tmp_path / "integration"
    root.mkdir()
    (root / "bootstrap.py").write_text("user owned", encoding="utf-8")
    receipt = tmp_path / "receipt.json"
    receipt.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "dcc_type": "touchdesigner",
                "owner": "meshy-dcc-touchdesigner",
                "integration_root": str(root),
                "files": [],
            }
        ),
        encoding="utf-8",
    )
    report = {
        "integration_root": str(root),
        "receipt_path": str(receipt),
        "adapter_version": ADAPTER_VERSION,
        "core_version": "0.2.4",
        "touchdesigner_version": "2025.30000",
        "dcc_path": "TouchDesigner.exe",
        "python": "python.exe",
        "site_packages": "site-packages",
        "mode": "python",
        "adapter_path": "site-packages",
    }

    with pytest.raises(InstallFailure, match="unowned") as caught:
        install_artifacts(report, {"bootstrap.py": "managed", "execute_dat.py": "managed"})

    assert caught.value.stage == "ownership"
    assert (root / "bootstrap.py").read_text(encoding="utf-8") == "user owned"
    assert not (root / "execute_dat.py").exists()


def test_failed_upgrade_restores_previous_artifacts_and_receipt(tmp_path, monkeypatch):
    from meshy_dcc_touchdesigner import install_files
    from meshy_dcc_touchdesigner.install_contract import InstallFailure

    root = tmp_path / "integration"
    receipt = tmp_path / "receipt.json"
    report = {
        "integration_root": str(root),
        "receipt_path": str(receipt),
        "adapter_version": ADAPTER_VERSION,
        "core_version": "0.2.4",
        "touchdesigner_version": "2025.30000",
        "dcc_path": "TouchDesigner.exe",
        "python": "python.exe",
        "site_packages": "site-packages",
        "mode": "python",
        "adapter_path": "site-packages",
    }
    previous = {"bootstrap.py": "old bootstrap", "execute_dat.py": "old execute"}
    install_files.install_artifacts(report, previous)
    receipt_before = receipt.read_bytes()
    real_atomic_write = install_files.atomic_write
    failed = False

    def fail_second_artifact(path, payload, mode=0o600):
        nonlocal failed
        if path.name == "execute_dat.py" and payload == b"new execute" and not failed:
            failed = True
            raise OSError("simulated staged replace failure")
        return real_atomic_write(path, payload, mode)

    monkeypatch.setattr(install_files, "atomic_write", fail_second_artifact)
    with pytest.raises(InstallFailure, match="simulated staged replace failure"):
        install_files.install_artifacts(
            report,
            {"bootstrap.py": "new bootstrap", "execute_dat.py": "new execute"},
        )

    assert (root / "bootstrap.py").read_text(encoding="utf-8") == "old bootstrap"
    assert (root / "execute_dat.py").read_text(encoding="utf-8") == "old execute"
    assert receipt.read_bytes() == receipt_before


def test_locked_install_returns_one_machine_executable_retry(tmp_path, monkeypatch, capsys):
    from meshy_dcc_touchdesigner import cli, install_lifecycle
    from meshy_dcc_touchdesigner.install_contract import EXIT_REQUIRES_RESTART, InstallFailure

    host = _configure_preflight(tmp_path, monkeypatch)

    def locked(*_args, **_kwargs):
        raise InstallFailure(EXIT_REQUIRES_RESTART, "artifact_locked", "bootstrap is locked")

    monkeypatch.setattr(install_lifecycle, "install_artifacts", locked)
    code = cli.main(
        [
            "install",
            "--yes",
            "--json",
            "--dcc-path",
            str(host),
            "--python",
            sys.executable,
        ]
    )

    report = json.loads(capsys.readouterr().out)
    assert code == 50
    assert report["status"] == "requires_restart"
    assert report["failure"]["stage"] == "artifact_locked"
    assert len(report["next_steps"]) == 1
    retry = report["next_steps"][0]
    assert retry["command"][0:2] == ["meshy-dcc-touchdesigner", "install"]
    assert "--yes" in retry["command"]


def test_rendered_bootstrap_records_startup_failure(tmp_path, monkeypatch):
    from meshy_dcc_touchdesigner.bootstrap import bootstrap_error_summary, render_bootstrap

    log = tmp_path / "bootstrap.jsonl"
    monkeypatch.setenv("MESHY_DCC_TOUCHDESIGNER_BOOTSTRAP_ERROR_LOG", str(log))
    bootstrap = render_bootstrap(repr(str(tmp_path / "missing-adapter")))

    with pytest.raises(RuntimeError, match="no longer installed"):
        exec(compile(bootstrap, "bootstrap.py", "exec"), {})

    summary = bootstrap_error_summary()
    assert summary["records_read"] == 1
    assert summary["last"]["success"] is False
    assert summary["last"]["stage"] == "initialize"
    assert summary["last"]["exception_type"] == "RuntimeError"


def test_development_site_packages_is_the_pure_library_folder():
    import subprocess as real_subprocess

    from meshy_dcc_touchdesigner import install_host

    seen = {}

    def run(command, **_kwargs):
        seen["code"] = command[-1]
        payload = {
            "python_version": "3.11.9",
            "meshy-dcc-core": "0.2.4",
            "meshy-dcc-touchdesigner": ADAPTER_VERSION,
            "site_packages": "/venv/lib/python3.11/site-packages",
        }
        return real_subprocess.CompletedProcess(command, 0, stdout=json.dumps(payload), stderr="")

    original = install_host.subprocess.run
    install_host.subprocess.run = run
    try:
        install_host.target_info(Path(sys.executable))
    finally:
        install_host.subprocess.run = original
    assert "sysconfig.get_paths()['purelib']" in seen["code"]
    assert "getsitepackages" not in seen["code"]


def test_uninstall_keeps_a_bootstrap_log_moved_outside_its_folder(tmp_path, monkeypatch, capsys):
    from meshy_dcc_touchdesigner import cli

    host = _configure_preflight(tmp_path, monkeypatch)
    assert cli.main(["install", "--yes", "--json", "--dcc-path", str(host), "--python", sys.executable]) == 0
    capsys.readouterr()
    default_log = tmp_path / ".meshy-dcc" / "logs" / "touchdesigner-bootstrap.jsonl"
    default_log.parent.mkdir(parents=True)
    default_log.write_text('{"success": true}\n', encoding="utf-8")
    shared_log = tmp_path / "shared" / "host.log"
    shared_log.parent.mkdir()
    shared_log.write_text("lines another tool wrote\n", encoding="utf-8")
    monkeypatch.setenv("MESHY_DCC_TOUCHDESIGNER_BOOTSTRAP_ERROR_LOG", str(shared_log))

    assert cli.main(["uninstall", "--dry-run", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["steps"][0]["kept"][0]["path"] == str(shared_log)
    assert cli.main(["uninstall", "--yes", "--json"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert shared_log.read_text(encoding="utf-8") == "lines another tool wrote\n"
    assert default_log.exists() is False
    assert report["steps"][0]["kept"][0]["path"] == str(shared_log)


def test_status_and_verify_follow_the_root_the_receipt_recorded(tmp_path, monkeypatch, capsys):
    from meshy_dcc_touchdesigner import cli, install_lifecycle

    host = _configure_preflight(tmp_path, monkeypatch)
    custom_root = tmp_path / "custom-integration"
    monkeypatch.setenv("MESHY_DCC_TOUCHDESIGNER_INTEGRATION_ROOT", str(custom_root))
    assert cli.main(["install", "--yes", "--json", "--dcc-path", str(host), "--python", sys.executable]) == 0
    capsys.readouterr()
    monkeypatch.delenv("MESHY_DCC_TOUCHDESIGNER_INTEGRATION_ROOT")

    assert cli.main(["status", "--json"]) == 0
    status = json.loads(capsys.readouterr().out)
    assert status["installation_state"] == "current"

    monkeypatch.setattr(install_lifecycle, "python_import_check", lambda python: {"success": True})
    monkeypatch.setattr(install_lifecycle, "wait_for_touchdesigner_ready", lambda timeout: {"success": True})
    assert cli.main(["verify", "--json", "--timeout", "0"]) == 0
    verify = json.loads(capsys.readouterr().out)
    assert verify["verify"]["artifact"]["success"] is True
    assert verify["verify"]["directly_usable"] is True


@pytest.mark.skipif(sys.platform == "win32", reason="a Windows venv copies python.exe instead of linking it")
def test_a_development_install_stays_inside_a_symlinked_virtual_environment(tmp_path, monkeypatch, capsys):
    from meshy_dcc_touchdesigner import cli, install_lifecycle

    venv = tmp_path / "dev venv"
    subprocess.run([sys.executable, "-m", "venv", "--without-pip", "--symlinks", str(venv)], check=True)
    python = venv / "bin" / "python"
    assert python.is_symlink()
    site_packages = subprocess.run(
        [str(python), "-c", "import sysconfig; print(sysconfig.get_paths()['purelib'])"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    for name, version in (("meshy_dcc_core", "0.2.4"), ("meshy_dcc_touchdesigner", ADAPTER_VERSION)):
        dist = Path(site_packages) / f"{name}-{version}.dist-info"
        dist.mkdir(parents=True)
        (dist / "METADATA").write_text(
            f"Metadata-Version: 2.1\nName: {name.replace('_', '-')}\nVersion: {version}\n", encoding="utf-8"
        )
    host = tmp_path / "TouchDesigner.2025.30000" / "bin" / "TouchDesigner.exe"
    host.parent.mkdir(parents=True)
    host.write_bytes(b"")
    monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)

    assert cli.main(["install", "--yes", "--json", "--dcc-path", str(host), "--python", str(python)]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["python"] == str(python)
    assert Path(report["site_packages"]).is_relative_to(venv.resolve())

    checked = []
    monkeypatch.setattr(
        install_lifecycle, "python_import_check", lambda path: checked.append(path) or {"success": False}
    )
    cli.main(["verify", "--json", "--timeout", "0"])
    capsys.readouterr()
    assert checked == [python]
