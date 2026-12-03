"""Install from the release package: ``--sidecar``, ``--files-only`` and host layouts.

``meshy-dcc install`` extracts the package and runs::

    bin/meshy-dcc-sketchup-sidecar install --dcc-path <SketchUp> \\
        --sidecar <package>/bin/meshy-dcc-sketchup-sidecar --files-only --yes --json

The package's own interpreter runs the installer, so there is no pip launcher
to hash: the installer checks the given launcher and the interpreter directly,
records how SketchUp starts the sidecar (``server_argv.json``) and exits 0 once
the files are in place. Readiness belongs to ``start-instance``.
"""

from __future__ import annotations

import json
import os
import platform
import shutil
import sys
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator
from meshy_dcc_core.deployment import load_install_sop_schema

from meshy_dcc_sketchup import install

INSTALL_SOP_VALIDATOR = Draft202012Validator(load_install_sop_schema())
PYTHON = str(Path(sys.executable).absolute())


@pytest.fixture
def plugins_dir(tmp_path):
    path = tmp_path / "Library" / "Application Support" / "SketchUp 2026" / "SketchUp" / "Plugins"
    path.parent.mkdir(parents=True)
    return path


@pytest.fixture
def launcher(tmp_path):
    """A package-style launcher: a script that runs this interpreter on the module."""
    path = tmp_path / "package" / "bin" / "meshy-dcc-sketchup-sidecar"
    path.parent.mkdir(parents=True)
    path.write_text(f'#!/bin/sh\nexec "{PYTHON}" -I -m meshy_dcc_sketchup "$@"\n', encoding="utf-8")
    path.chmod(0o755)
    return path


@pytest.fixture(autouse=True)
def no_live_gateway(monkeypatch):
    def not_ready(**_kwargs):
        return {"success": False, "message": "no live SketchUp sidecar"}

    monkeypatch.setattr(install, "_wait_for_sketchup_ready", not_ready)


def run(*argv):
    report, code, _ = install.run(list(argv))
    INSTALL_SOP_VALIDATOR.validate(report)
    return report, code


def owned(plugins_dir: Path) -> list[str]:
    return sorted(
        path.relative_to(plugins_dir).as_posix()
        for path in plugins_dir.rglob("*")
        if path.is_file()
    )


def test_files_only_package_install_exits_zero_and_records_a_direct_launch(plugins_dir, launcher):
    report, code = run(
        "install",
        "--plugins-dir",
        str(plugins_dir),
        "--sidecar",
        str(launcher),
        "--files-only",
        "--yes",
        "--json",
    )

    assert code == install.EXIT_OK, report
    assert report["status"] == "ok"
    assert report["install_mode"] == "package"
    assert report["verify"]["readiness"] == {"success": False, "skipped": True}
    assert report["verify"]["directly_usable"] is False
    assert report["verify"]["failure_stage"] is None
    target = plugins_dir / install.EXTENSION_DIRECTORY
    assert (target / "server_path.txt").read_text(encoding="utf-8") == str(launcher.absolute())
    argv = json.loads((target / install.SERVER_ARGV_FILENAME).read_text(encoding="utf-8"))
    assert argv == {
        "schema_version": 1,
        "argv": [PYTHON, "-I", "-m", "meshy_dcc_sketchup"],
    }
    receipt = json.loads((plugins_dir / install.RECEIPT_RELATIVE_PATH).read_text(encoding="utf-8"))
    assert receipt["install_mode"] == "package"
    assert receipt["server_argv"] == argv["argv"]
    assert receipt["server_path"] == str(launcher.absolute())
    assert (plugins_dir / install.REGISTRATION_FILENAME).is_file()
    assert install.RECEIPT_RELATIVE_PATH.as_posix() in owned(plugins_dir)
    assert not any(name.startswith(".meshy-dcc-sketchup-stage") for name in os.listdir(plugins_dir))


def test_without_files_only_a_missing_live_host_rolls_the_install_back(plugins_dir, launcher):
    report, code = run(
        "install", "--plugins-dir", str(plugins_dir), "--sidecar", str(launcher), "--yes", "--json"
    )

    assert code == install.EXIT_VERIFY
    assert report["verify"]["failure_stage"] == "readiness"
    assert owned(plugins_dir) == []
    # The rollback leaves no empty state folders behind either.
    assert sorted(os.listdir(plugins_dir)) == []


def test_files_only_still_rolls_back_when_the_installed_files_do_not_verify(
    plugins_dir, launcher, monkeypatch
):
    monkeypatch.setattr(
        install,
        "_packaged_import_check",
        lambda *_args: {"success": False, "reason": "adapter import failed"},
    )

    report, code = run(
        "install",
        "--plugins-dir",
        str(plugins_dir),
        "--sidecar",
        str(launcher),
        "--files-only",
        "--yes",
        "--json",
    )

    assert code == install.EXIT_VERIFY
    assert report["verify"]["failure_stage"] == "import"
    assert owned(plugins_dir) == []


def test_sidecar_must_be_this_version_of_the_adapter(plugins_dir, tmp_path):
    other = tmp_path / "other-sidecar"
    other.write_text("#!/bin/sh\necho 9.9.9\n", encoding="utf-8")
    other.chmod(0o755)
    folder = tmp_path / "folder-sidecar"
    folder.mkdir()
    for sidecar in (other, folder, tmp_path / "missing-sidecar"):
        report, code = run(
            "install",
            "--plugins-dir",
            str(plugins_dir),
            "--sidecar",
            str(sidecar),
            "--files-only",
            "--yes",
            "--json",
        )
        assert code == install.EXIT_PREFLIGHT, sidecar
        assert report["verify"]["failure_stage"] == "sidecar"
    assert not plugins_dir.exists() or owned(plugins_dir) == []


def test_repeat_status_and_verify_follow_the_package_receipt(plugins_dir, launcher):
    args = ("--plugins-dir", str(plugins_dir))
    run("install", *args, "--sidecar", str(launcher), "--files-only", "--yes", "--json")
    before = {name: (plugins_dir / name).read_bytes() for name in owned(plugins_dir)}

    report, code = run(
        "install", *args, "--sidecar", str(launcher), "--files-only", "--yes", "--json"
    )
    assert code == install.EXIT_OK
    install_step = next(step for step in report["steps"] if step["id"] == "install")
    assert install_step["previous_state"] == "current"
    assert {name: (plugins_dir / name).read_bytes() for name in owned(plugins_dir)} == before

    report, code = run("status", *args, "--json")
    assert (code, report["installation_state"]) == (install.EXIT_OK, "current")

    report, code = run("verify", *args, "--json")
    assert code == install.EXIT_VERIFY
    verification = report["verify"]
    assert verification["failure_stage"] == "readiness"
    for stage in ("server_path", "artifact", "import", "bootstrap"):
        assert verification[stage]["success"] is True, stage


def test_a_moved_package_shows_as_repair_and_reinstalls(plugins_dir, launcher, tmp_path):
    args = ("--plugins-dir", str(plugins_dir))
    run("install", *args, "--sidecar", str(launcher), "--files-only", "--yes", "--json")
    moved = tmp_path / "package-0.1.0" / "bin" / launcher.name
    moved.parent.mkdir(parents=True)
    launcher.rename(moved)

    report, code = run("status", *args, "--json")
    assert code == install.EXIT_VERIFY
    assert report["status"] == "partial"
    next_commands = [step["command"] for step in report["next_steps"]]
    assert any("--sidecar" in command for command in next_commands)

    report, code = run("install", *args, "--sidecar", str(moved), "--files-only", "--yes", "--json")
    assert code == install.EXIT_OK
    assert (plugins_dir / install.EXTENSION_DIRECTORY / "server_path.txt").read_text() == str(moved)


def startup_error(plugins_dir: Path, message: str, when: str) -> Path:
    """What the extension's startup hook appends when SketchUp fails to start it."""
    log = plugins_dir / install.BOOTSTRAP_ERRORS_RELATIVE_PATH
    log.parent.mkdir(parents=True, exist_ok=True)
    record = {
        "timestamp": when,
        "stage": "startup",
        "error_class": "RuntimeError",
        "message": message,
    }
    with log.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(record) + "\n")
    return log


# A files-only install never reads the startup log, whatever times it holds
# (the second case claims a time after the reinstall, as a skewed clock could).
@pytest.mark.parametrize("when", ["2026-12-01T08:00:00.000000Z", "2099-01-01T00:00:00.000000Z"])
def test_a_startup_error_from_the_replaced_install_does_not_block_a_reinstall(
    plugins_dir, launcher, tmp_path, when
):
    # The package moved, SketchUp failed to start the old binding and logged
    # it; reinstalling from the new place must not be rolled back for that.
    args = ("--plugins-dir", str(plugins_dir))
    run("install", *args, "--sidecar", str(launcher), "--files-only", "--yes", "--json")
    moved = tmp_path / "package-moved" / "bin" / launcher.name
    moved.parent.mkdir(parents=True)
    launcher.rename(moved)
    log = startup_error(plugins_dir, "sidecar interpreter is missing", when)

    report, code = run("install", *args, "--sidecar", str(moved), "--files-only", "--yes", "--json")

    assert code == install.EXIT_OK, report
    assert report["verify"]["bootstrap"]["skipped"] is True
    assert (plugins_dir / install.EXTENSION_DIRECTORY / "server_path.txt").read_text() == str(moved)
    assert log.is_file()  # the log is the extension's; the installer leaves it


def test_uninstall_needs_no_package_and_leaves_only_foreign_files(plugins_dir, launcher):
    args = ("--plugins-dir", str(plugins_dir))
    run("install", *args, "--sidecar", str(launcher), "--files-only", "--yes", "--json")
    (plugins_dir / "someone_else.rb").write_text("# another extension\n", encoding="utf-8")
    log = plugins_dir / install.BOOTSTRAP_ERRORS_RELATIVE_PATH
    log.parent.mkdir(parents=True)
    log.write_text('{"stage": "startup"}\n', encoding="utf-8")
    launcher.unlink()

    report, code = run("uninstall", *args, "--yes", "--json")

    assert code == install.EXIT_OK, report
    assert report["steps"][-1] == {"id": "uninstall", "status": "removed"}
    assert sorted(os.listdir(plugins_dir)) == ["someone_else.rb"]


def test_uninstall_keeps_foreign_files_inside_the_state_folder(plugins_dir, launcher):
    args = ("--plugins-dir", str(plugins_dir))
    run("install", *args, "--sidecar", str(launcher), "--files-only", "--yes", "--json")
    foreign = plugins_dir / ".meshy-dcc" / "receipts" / "other.json"
    foreign.write_text("{}", encoding="utf-8")

    _, code = run("uninstall", *args, "--yes", "--json")

    assert code == install.EXIT_OK
    assert owned(plugins_dir) == [".meshy-dcc/receipts/other.json"]


def test_upgrade_of_a_package_install_reuses_its_launcher(plugins_dir, launcher):
    args = ("--plugins-dir", str(plugins_dir))
    run("install", *args, "--sidecar", str(launcher), "--files-only", "--yes", "--json")
    (plugins_dir / install.EXTENSION_DIRECTORY / "main.rb").write_text("# tampered\n")

    report, code = run("upgrade", *args, "--files-only", "--yes", "--json")

    assert code == install.EXIT_OK, report
    assert report["install_mode"] == "package"
    upgrade_step = next(step for step in report["steps"] if step["id"] == "upgrade")
    assert upgrade_step["previous_state"] == "repair"
    assert run("status", *args, "--json")[1] == install.EXIT_OK


def test_upgrade_after_the_package_moved_names_the_launcher_to_pass(plugins_dir, launcher):
    args = ("--plugins-dir", str(plugins_dir))
    run("install", *args, "--sidecar", str(launcher), "--files-only", "--yes", "--json")
    launcher.unlink()

    report, code = run("upgrade", *args, "--yes", "--json")

    assert code == install.EXIT_PREFLIGHT
    assert report["verify"]["failure_stage"] == "sidecar"
    assert "--sidecar" in report["verify"]["failure_reason"]


def test_package_verify_failures_point_at_the_package_not_at_pip(plugins_dir, launcher):
    args = ("--plugins-dir", str(plugins_dir))
    run("install", *args, "--sidecar", str(launcher), "--files-only", "--yes", "--json")
    (plugins_dir / install.EXTENSION_DIRECTORY / "main.rb").write_text("# tampered\n")

    report, code = run("verify", *args, "--json")

    assert code == install.EXIT_VERIFY
    assert report["verify"]["failure_stage"] == "artifact"
    assert "adapter package" in report["verify"]["failure_reason"]
    assert "--python" not in report["verify"]["failure_reason"]


def test_files_only_is_an_install_and_upgrade_flag(plugins_dir):
    with pytest.raises(SystemExit):
        install.run(["verify", "--plugins-dir", str(plugins_dir), "--files-only", "--json"])


def test_uninstall_leaves_a_linked_state_folder_alone(plugins_dir, launcher, tmp_path):
    args = ("--plugins-dir", str(plugins_dir))
    run("install", *args, "--sidecar", str(launcher), "--files-only", "--yes", "--json")
    shared = tmp_path / "shared-logs"
    shared.mkdir()
    (shared / "sketchup-bootstrap-errors.jsonl").write_text("{}\n", encoding="utf-8")
    (plugins_dir / ".meshy-dcc" / "logs").symlink_to(shared, target_is_directory=True)

    _, code = run("uninstall", *args, "--yes", "--json")

    assert code == install.EXIT_OK
    assert (shared / "sketchup-bootstrap-errors.jsonl").is_file()


def test_dry_run_with_sidecar_writes_nothing(plugins_dir, launcher):
    report, code = run(
        "install",
        "--plugins-dir",
        str(plugins_dir),
        "--sidecar",
        str(launcher),
        "--dry-run",
        "--json",
    )

    assert code == install.EXIT_OK
    assert report["status"] == "planned"
    assert report["install_mode"] == "package"
    assert not plugins_dir.exists()


# --- interpreter and launch command -----------------------------------------


def test_a_venv_interpreter_link_is_kept_not_resolved(tmp_path):
    venv_python = tmp_path / "venv" / "bin" / "python"
    venv_python.parent.mkdir(parents=True)
    venv_python.symlink_to(Path(sys.executable).resolve())

    assert install._resolve_python(venv_python) == venv_python


def test_windows_launch_prefers_the_console_less_interpreter(tmp_path, monkeypatch):
    monkeypatch.setattr(install.sys, "platform", "win32")
    python = tmp_path / "python" / "python.exe"
    python.parent.mkdir()
    python.write_bytes(b"MZ")

    assert install._launch_argv(python)[0] == str(python)
    (python.parent / "pythonw.exe").write_bytes(b"MZ")
    assert install._launch_argv(python) == [
        str(python.parent / "pythonw.exe"),
        "-I",
        "-m",
        "meshy_dcc_sketchup",
    ]


def test_macos_launch_uses_the_interpreter_itself(tmp_path, monkeypatch):
    monkeypatch.setattr(install.sys, "platform", "darwin")
    python = tmp_path / "python" / "bin" / "python3.11"
    python.parent.mkdir(parents=True)
    python.write_bytes(b"\xcf\xfa\xed\xfe")

    assert install._launch_argv(python) == [str(python), "-I", "-m", "meshy_dcc_sketchup"]


# --- Windows host layouts ----------------------------------------------------


@pytest.mark.parametrize(
    "relative",
    [Path("SketchUp 2026") / "SketchUp" / "SketchUp.exe", Path("SketchUp 2026") / "SketchUp.exe"],
)
def test_windows_discovery_finds_both_install_layouts(tmp_path, monkeypatch, relative):
    program_files = tmp_path / "Program Files"
    host = program_files / "SketchUp" / relative
    host.parent.mkdir(parents=True)
    host.write_bytes(b"MZ" + b"\0" * 64)
    monkeypatch.setattr(install.sys, "platform", "win32")
    monkeypatch.setattr(platform, "system", lambda: "Windows")
    monkeypatch.setattr(platform, "machine", lambda: "AMD64")
    monkeypatch.setenv("ProgramFiles", str(program_files))
    monkeypatch.delenv("ProgramFiles(x86)", raising=False)
    monkeypatch.setattr(install, "_windows_file_version", lambda _host: "26.0.429.1")
    monkeypatch.setattr(install, "discover_plugin_dirs", lambda: [tmp_path / "SketchUp 2026"])

    discovered, = install.discover_host_installations()
    assert discovered["host_path"] == str(host.resolve())
    assert discovered["native_version"] == "26.0.429.1"
    assert discovered["platform"] == "windows-x64"


def test_an_install_folder_resolves_to_the_nested_windows_executable(tmp_path, monkeypatch):
    folder = tmp_path / "Program Files" / "SketchUp" / "SketchUp 2026"
    host = folder / "SketchUp" / "SketchUp.exe"
    host.parent.mkdir(parents=True)
    host.write_bytes(b"MZ" + b"\0" * 64)
    monkeypatch.setattr(install, "_probe_sketchup_host", lambda _host, _year: "26.0.429")

    assert install._resolve_explicit_host_path(folder) == host.resolve()


# --- links in the extension's place ------------------------------------------


def outside_checkout(tmp_path: Path) -> Path:
    outside = tmp_path / "outside-checkout"
    (outside / "sub").mkdir(parents=True)
    (outside / "precious.txt").write_text("DO NOT DELETE\n", encoding="utf-8")
    (outside / "sub" / "notes.md").write_text("mine\n", encoding="utf-8")
    return outside


def outside_files(outside: Path) -> list:
    return sorted(path.relative_to(outside).as_posix() for path in outside.rglob("*"))


@pytest.mark.parametrize("mode", ["package", "environment"])
def test_a_linked_extension_folder_is_refused_and_its_target_kept(
    plugins_dir, launcher, tmp_path, mode
):
    outside = outside_checkout(tmp_path)
    plugins_dir.mkdir()
    (plugins_dir / install.EXTENSION_DIRECTORY).symlink_to(outside, target_is_directory=True)
    sidecar = ["--sidecar", str(launcher)] if mode == "package" else []

    report, code = run(
        "install", "--plugins-dir", str(plugins_dir), *sidecar, "--files-only", "--yes", "--json"
    )

    assert code == install.EXIT_PREFLIGHT, report
    assert report["verify"]["failure_stage"] == "ownership"
    assert "link" in report["verify"]["failure_reason"]
    assert outside_files(outside) == ["precious.txt", "sub", "sub/notes.md"]
    assert sorted(os.listdir(plugins_dir)) == [install.EXTENSION_DIRECTORY]
    assert (plugins_dir / install.EXTENSION_DIRECTORY).is_symlink()

    report, code = run("uninstall", "--plugins-dir", str(plugins_dir), *sidecar, "--yes", "--json")

    assert code == install.EXIT_PREFLIGHT
    assert outside_files(outside) == ["precious.txt", "sub", "sub/notes.md"]


def test_a_linked_registration_file_is_refused(plugins_dir, launcher, tmp_path):
    other = tmp_path / "someone.rb"
    other.write_text("# keep\n", encoding="utf-8")
    plugins_dir.mkdir()
    (plugins_dir / install.REGISTRATION_FILENAME).symlink_to(other)

    report, code = run(
        "install",
        "--plugins-dir",
        str(plugins_dir),
        "--sidecar",
        str(launcher),
        "--files-only",
        "--yes",
        "--json",
    )

    assert (code, report["verify"]["failure_stage"]) == (install.EXIT_PREFLIGHT, "ownership")
    assert other.read_text(encoding="utf-8") == "# keep\n"


def test_an_installed_extension_swapped_for_a_link_is_not_uninstalled_through_it(
    plugins_dir, launcher, tmp_path
):
    args = ("--plugins-dir", str(plugins_dir))
    run("install", *args, "--sidecar", str(launcher), "--files-only", "--yes", "--json")
    outside = outside_checkout(tmp_path)
    target = plugins_dir / install.EXTENSION_DIRECTORY
    shutil.rmtree(target)
    target.symlink_to(outside, target_is_directory=True)

    for verb in ("uninstall", "upgrade"):
        report, code = run(verb, *args, "--yes", "--json")
        assert code == install.EXIT_PREFLIGHT, (verb, report)
        assert outside_files(outside) == ["precious.txt", "sub", "sub/notes.md"]


def test_a_transaction_never_follows_a_linked_backup(tmp_path):
    outside = outside_checkout(tmp_path)
    plugins = tmp_path / "Plugins"
    plugins.mkdir()
    backup = plugins / ".meshy_dcc_sketchup.backup-1"
    backup.symlink_to(outside, target_is_directory=True)
    failed = plugins / ".meshy_dcc_sketchup.failed-1"
    failed.symlink_to(outside, target_is_directory=True)
    transaction = install._CommittedInstall(
        target=plugins / install.EXTENSION_DIRECTORY,
        registration=plugins / install.REGISTRATION_FILENAME,
        receipt_path=None,
        backup_target=backup,
        backup_registration=plugins / ".reg.backup-1",
        backup_receipt=None,
        failed_target=failed,
        failed_registration=plugins / ".reg.failed-1",
        failed_receipt=None,
    )

    transaction.finalize()

    assert not os.path.lexists(backup) and not os.path.lexists(failed)
    assert outside_files(outside) == ["precious.txt", "sub", "sub/notes.md"]


@pytest.mark.parametrize("verb", ["install", "upgrade", "uninstall"])
def test_a_link_is_refused_already_when_planning(plugins_dir, launcher, tmp_path, verb):
    outside = outside_checkout(tmp_path)
    plugins_dir.mkdir()
    (plugins_dir / install.EXTENSION_DIRECTORY).symlink_to(outside, target_is_directory=True)
    args = ("--plugins-dir", str(plugins_dir), "--sidecar", str(launcher), "--json")

    # Without --yes, and with --dry-run, only the plan runs; it refuses too.
    for extra in ((), ("--dry-run", "--yes")):
        report, code = run(verb, *args, *extra)
        assert (code, report["verify"]["failure_stage"]) == (install.EXIT_PREFLIGHT, "ownership")
    assert outside_files(outside) == ["precious.txt", "sub", "sub/notes.md"]


# --- Windows junctions, without Windows --------------------------------------


class _JunctionStat:
    """What os.lstat returns on Windows for a directory junction (`mklink /J`)."""

    st_reparse_tag = install.JUNCTION_REPARSE_TAG

    def __init__(self, real):
        self._real = real

    def __getattr__(self, name):
        return getattr(self._real, name)


def pretend_junctions(monkeypatch, *junctions: Path) -> None:
    """Report these real folders as junctions, the way Windows does.

    On the package's CPython 3.11 there is no Path.is_junction() and
    is_symlink() is false for a junction; only the reparse tag tells. Calling
    is_junction() fails the test, so the check cannot lean on Python 3.12.
    """
    real_lstat = os.lstat
    marked = {os.path.abspath(path) for path in junctions}

    def lstat(path, *args, **kwargs):
        result = real_lstat(path, *args, **kwargs)
        return _JunctionStat(result) if os.path.abspath(path) in marked else result

    def no_is_junction(self):
        raise AssertionError("Path.is_junction() is not available on the package's Python 3.11")

    monkeypatch.setattr(install.os, "lstat", lstat)
    monkeypatch.setattr(Path, "is_junction", no_is_junction, raising=False)


def kept_folder(path: Path) -> Path:
    (path / "sub").mkdir(parents=True)
    (path / "precious.txt").write_text("DO NOT DELETE\n", encoding="utf-8")
    (path / "sub" / "notes.md").write_text("mine\n", encoding="utf-8")
    return path


def test_a_junction_is_recognised_from_its_reparse_tag(tmp_path, monkeypatch):
    junction = kept_folder(tmp_path / "junction")
    plain = kept_folder(tmp_path / "plain")
    pretend_junctions(monkeypatch, junction)

    # IO_REPARSE_TAG_MOUNT_POINT from the Windows SDK; Python's stat module
    # defines it only on Windows.
    assert install.JUNCTION_REPARSE_TAG == 0xA0000003
    assert install._is_link_or_junction(junction) is True
    assert install._is_link_or_junction(plain) is False
    assert install._is_link_or_junction(tmp_path / "missing") is False


@pytest.mark.parametrize("mode", ["package", "environment"])
def test_an_extension_folder_that_is_a_junction_is_refused_and_kept(
    plugins_dir, launcher, monkeypatch, mode
):
    plugins_dir.mkdir()
    junction = kept_folder(plugins_dir / install.EXTENSION_DIRECTORY)
    pretend_junctions(monkeypatch, junction)
    sidecar = ["--sidecar", str(launcher)] if mode == "package" else []
    args = ("--plugins-dir", str(plugins_dir), *sidecar, "--json")

    for verb, extra in (
        ("install", ("--files-only", "--yes")),
        ("uninstall", ("--yes",)),
        ("install", ()),
    ):
        report, code = run(verb, *args, *extra)
        assert (code, report["verify"]["failure_stage"]) == (install.EXIT_PREFLIGHT, "ownership")
        assert "junction" in report["verify"]["failure_reason"]
    assert outside_files(junction) == ["precious.txt", "sub", "sub/notes.md"]
    assert sorted(os.listdir(plugins_dir)) == [install.EXTENSION_DIRECTORY]


def test_an_installed_extension_swapped_for_a_junction_is_not_removed_through_it(
    plugins_dir, launcher, monkeypatch
):
    args = ("--plugins-dir", str(plugins_dir))
    run("install", *args, "--sidecar", str(launcher), "--files-only", "--yes", "--json")
    target = plugins_dir / install.EXTENSION_DIRECTORY
    shutil.rmtree(target)
    kept_folder(target)
    pretend_junctions(monkeypatch, target)

    for verb in ("uninstall", "upgrade"):
        report, code = run(verb, *args, "--yes", "--json")
        assert code == install.EXIT_PREFLIGHT, (verb, report)
    assert outside_files(target) == ["precious.txt", "sub", "sub/notes.md"]


def test_a_transaction_removes_a_junction_backup_as_a_link(tmp_path, monkeypatch):
    plugins = tmp_path / "Plugins"
    backup = kept_folder(plugins / ".meshy_dcc_sketchup.backup-1")
    pretend_junctions(monkeypatch, backup)
    removed_links = []
    monkeypatch.setattr(install, "_remove_link", removed_links.append)

    def no_tree_removal(path):
        raise AssertionError(f"safe_remove_tree would follow the junction: {path}")

    monkeypatch.setattr(install, "safe_remove_tree", no_tree_removal)
    transaction = install._CommittedInstall(
        target=plugins / install.EXTENSION_DIRECTORY,
        registration=plugins / install.REGISTRATION_FILENAME,
        receipt_path=None,
        backup_target=backup,
        backup_registration=plugins / ".reg.backup-1",
        backup_receipt=None,
        failed_target=plugins / ".meshy_dcc_sketchup.failed-1",
        failed_registration=plugins / ".reg.failed-1",
        failed_receipt=None,
    )

    transaction.finalize()

    assert removed_links == [backup]
    assert outside_files(backup) == ["precious.txt", "sub", "sub/notes.md"]


# --- the package launcher knows its own sidecar ------------------------------


def package_layout(root: Path, windows: bool) -> tuple:
    package = root / "meshy-dcc-sketchup-pkg"
    if windows:
        python = package / "python" / "python.exe"
        module = package / "python" / "Lib" / "site-packages" / "meshy_dcc_sketchup" / "install.py"
        launcher = package / "bin" / "meshy-dcc-sketchup-sidecar.cmd"
    else:
        python = package / "python" / "bin" / "python3.11"
        module = (
            package
            / "python"
            / "lib"
            / "python3.11"
            / "site-packages"
            / "meshy_dcc_sketchup"
            / "install.py"
        )
        launcher = package / "bin" / "meshy-dcc-sketchup-sidecar"
    for path in (python, module, launcher):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("x", encoding="utf-8")
    return python, module, launcher


@pytest.mark.parametrize("platform", ["darwin", "win32"])
def test_the_package_interpreter_finds_its_launcher(tmp_path, monkeypatch, platform):
    monkeypatch.setattr(install.sys, "platform", platform)
    python, module, launcher = package_layout(tmp_path, windows=platform == "win32")

    assert install._package_launcher(python, module) == launcher
    # A development interpreter outside the package is not mistaken for one.
    venv_python = tmp_path / "venv" / "bin" / "python"
    venv_python.parent.mkdir(parents=True)
    venv_python.write_text("x", encoding="utf-8")
    assert install._package_launcher(venv_python, module) is None
    assert (
        install._package_launcher(python, tmp_path / "src" / "meshy_dcc_sketchup" / "install.py")
        is None
    )


def test_status_and_repeated_uninstall_from_the_package_need_no_receipt_or_sidecar(
    plugins_dir, launcher, monkeypatch
):
    monkeypatch.setattr(install, "_package_launcher", lambda *_args: launcher)
    args = ("--plugins-dir", str(plugins_dir))

    report, code = run("status", *args, "--json")
    assert (code, report["install_mode"], report["installation_state"]) == (
        install.EXIT_OK,
        "package",
        "fresh",
    )
    report, code = run("uninstall", *args, "--yes", "--json")
    assert (code, report["steps"][-1]["status"]) == (install.EXIT_OK, "already-absent")

    report, code = run("install", *args, "--files-only", "--yes", "--json")
    assert (code, report["install_mode"]) == (install.EXIT_OK, "package")
    for _ in range(2):
        report, code = run("uninstall", *args, "--yes", "--json")
        assert code == install.EXIT_OK, report
    assert report["steps"][-1]["status"] == "already-absent"


def test_a_macos_sketchup_in_the_user_applications_folder_is_found(tmp_path, monkeypatch):
    monkeypatch.setattr(install.sys, "platform", "darwin")
    monkeypatch.setattr(install.Path, "home", classmethod(lambda cls: tmp_path))
    host = (
        tmp_path
        / "Applications"
        / "SketchUp 2026"
        / "SketchUp.app"
        / "Contents"
        / "MacOS"
        / "SketchUp"
    )
    host.parent.mkdir(parents=True)
    host.write_bytes(b"\xcf\xfa\xed\xfe")
    monkeypatch.setattr(install, "_probe_sketchup_host", lambda _host, _year: "26.0.575")

    assert install._discover_host_for_version(2026) == host.resolve()
