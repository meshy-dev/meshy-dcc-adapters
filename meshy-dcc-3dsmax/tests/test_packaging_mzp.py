"""Tests for the MZP package assembler."""

from __future__ import annotations

import ast
import base64
import hashlib
import importlib.util
import json
import os
import re
import textwrap
import zipfile
from email.parser import Parser
from pathlib import Path
from unittest import mock

import pytest

ROOT = Path(__file__).resolve().parents[1]
TEMPLATES_DIR = Path(__file__).resolve().parents[1] / "packaging" / "templates"


def _load_assembler():
    module_path = Path(__file__).resolve().parents[1] / "packaging" / "assemble_mzp.py"
    spec = importlib.util.spec_from_file_location("assemble_mzp", module_path)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _load_payload_checker():
    module_path = Path(__file__).resolve().parents[1] / "packaging" / "check_release_payload.py"
    spec = importlib.util.spec_from_file_location("check_release_payload", module_path)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _metadata(name: str, version: str, requirements=()) -> str:
    return f"Metadata-Version: 2.1\nName: {name}\nVersion: {version}\n" + "".join(
        f"Requires-Dist: {item}\n" for item in requirements
    )


def _record_hash(data: bytes) -> str:
    return base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b"=").decode("ascii")


def _generated_install_script(tmp_path: Path, version: str = "1.2.3") -> str:
    assembler = _load_assembler()
    assembler.write_install_script(tmp_path, version)
    return (tmp_path / "install.ms").read_text(encoding="utf-8")


def _embedded_python(maxscript: str) -> str:
    """Decode the literal Python fragments emitted by a MaxScript template."""
    chunks = []
    for line in maxscript.splitlines():
        if "py +=" not in line:
            continue
        for literal in re.findall(r'"(?:\\.|[^"\\])*"', line.split("py +=", 1)[1]):
            chunks.append(ast.literal_eval(literal))
    return "".join(chunks)


def test_mzp_scripts_are_maintained_as_templates():
    """Long MZP scripts live as source files instead of inline assembler strings."""
    startup = TEMPLATES_DIR / "meshy_dcc_3dsmax_startup.ms"
    install = TEMPLATES_DIR / "install.ms"

    assert startup.is_file()
    assert install.is_file()
    assert "meshy_dcc_3dsmax.main()" in startup.read_text(encoding="utf-8")
    assert "{{VERSION}}" in install.read_text(encoding="utf-8")


def test_mzp_run_is_control_file(tmp_path):
    """mzp.run must contain MZP commands, not the installer MaxScript body."""
    assembler = _load_assembler()

    assembler.write_mzp_run(tmp_path, "1.2.3")

    text = (tmp_path / "mzp.run").read_text(encoding="utf-8")
    assert 'name "meshy-dcc-3dsmax"' in text
    assert 'description "meshy-dcc-3dsmax 1.2.3 drag-and-drop installer"' in text
    assert 'run "install.ms"' in text
    assert 'drop "install.ms"' in text
    assert "clear temp on MAX exit" in text
    assert "python.Execute" not in text
    assert "messageBox" not in text


@pytest.mark.parametrize("version", ["..", "../escape", "1.2", "1.2.3\"\nrun \"evil.ms\""])
def test_assembler_rejects_malicious_release_versions_before_rendering(version):
    assembler = _load_assembler()
    with pytest.raises((ValueError, RuntimeError), match="version|X.Y.Z"):
        assembler._mzp_run_text(version)
    with pytest.raises((ValueError, RuntimeError), match="version|X.Y.Z"):
        assembler.write_install_script(Path("."), version)


def test_assembler_does_not_delete_outside_output_for_parent_version(tmp_path):
    assembler = _load_assembler()
    outside = tmp_path.parent / "meshy-dcc-3dsmax-escape-win64"
    outside.mkdir()
    marker = outside / "keep.txt"
    marker.write_text("keep", encoding="utf-8")
    with pytest.raises((ValueError, RuntimeError), match="version|X.Y.Z"):
        assembler.assemble(tmp_path / "project", "..", tmp_path / "out")
    assert marker.exists()


def test_assembler_creates_archive_root_before_binding_first_build(tmp_path, monkeypatch):
    assembler = _load_assembler()
    output = tmp_path / "out"
    monkeypatch.setattr(assembler, "resolve_core_version", lambda project: (_ for _ in ()).throw(RuntimeError("stop")))
    with pytest.raises(RuntimeError, match="stop"):
        assembler.assemble(tmp_path / "project", "1.2.3", output)
    assert (output / "meshy-dcc-3dsmax-1.2.3-win64").is_dir()


def test_remove_owned_path_rejects_nested_links_and_restores_quarantine(tmp_path):
    assembler = _load_assembler()
    target = tmp_path / "payload"
    target.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep.txt").write_text("keep", encoding="utf-8")
    try:
        (target / "nested-link").symlink_to(outside, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("symlink creation unavailable")
    identity = target.stat()
    with pytest.raises(RuntimeError, match="nested linked/reparse"):
        assembler._remove_owned_path(target, identity, directory=True)
    assert target.exists()
    assert (outside / "keep.txt").exists()
    assert not list(tmp_path.glob("payload.deleting-*"))


def test_remove_tree_detects_deterministic_nested_reparse_swap(tmp_path, monkeypatch):
    """A child replaced after enumeration is rejected before any foreign tree is touched."""
    assembler = _load_assembler()
    target = tmp_path / "payload"
    target.mkdir()
    child = target / "nested"
    child.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep.txt").write_text("keep", encoding="utf-8")
    original_scandir = assembler.os.scandir
    swapped = {"done": False}

    def adversarial_scandir(path):
        entries = list(original_scandir(path))
        if Path(path) == target and not swapped["done"]:
            swapped["done"] = True
            child.rmdir()
            child.symlink_to(outside, target_is_directory=True)
        return entries

    monkeypatch.setattr(assembler.os, "scandir", adversarial_scandir)
    identity = os.lstat(str(target))
    with pytest.raises(RuntimeError, match="linked/reparse|identity"):
        assembler._remove_tree_no_links(target, identity)
    assert (outside / "keep.txt").read_text(encoding="utf-8") == "keep"


def test_remove_owned_path_binds_parent_and_reports_orphan_quarantine(tmp_path, monkeypatch):
    """A parent replacement cannot redirect detach/recovery and leaves a diagnostic tombstone."""
    assembler = _load_assembler()
    parent = tmp_path / "versions"
    parent.mkdir()
    target = parent / "old"
    target.mkdir()
    (target / "owned.txt").write_text("owned", encoding="utf-8")
    foreign = tmp_path / "foreign"
    foreign.mkdir()
    (foreign / "keep.txt").write_text("keep", encoding="utf-8")
    original_rename = assembler.os.rename
    swapped = {"done": False}

    def adversarial_rename(src, dst):
        original_rename(src, dst)
        if Path(src) == target and not swapped["done"]:
            swapped["done"] = True
            parent.rename(tmp_path / "versions-replaced")
            parent.mkdir()
            (parent / "foreign.txt").write_text("must survive", encoding="utf-8")

    monkeypatch.setattr(assembler.os, "rename", adversarial_rename)
    identity = os.lstat(str(target))
    with pytest.raises(RuntimeError, match="quarantine retained") as error:
        assembler._remove_owned_path(target, identity, directory=True)
    assert "deleting-" in str(error.value)
    assert (parent / "foreign.txt").read_text(encoding="utf-8") == "must survive"
    assert (tmp_path / "versions-replaced").exists()
    assert list((tmp_path / "versions-replaced").glob("old.deleting-*"))


def test_remove_tree_final_rmdir_swap_cannot_delete_foreign_tree(tmp_path, monkeypatch):
    assembler = _load_assembler()
    target = tmp_path / "payload"
    target.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep.txt").write_text("keep", encoding="utf-8")
    original_rmdir = Path.rmdir

    def adversarial_rmdir(path):
        if path == target:
            target.rename(tmp_path / "payload-original")
            target.symlink_to(outside, target_is_directory=True)
        return original_rmdir(path)

    monkeypatch.setattr(Path, "rmdir", adversarial_rmdir)
    try:
        assembler._remove_tree_no_links(target, os.lstat(str(target)))
    except (NotADirectoryError, RuntimeError):
        pass
    assert (outside / "keep.txt").read_text(encoding="utf-8") == "keep"


def test_install_script_normalizes_paths_before_embedding_in_python(tmp_path):
    """Generated MaxScript avoids raw Python strings ending in backslashes."""
    text = _generated_install_script(tmp_path)
    assert "local sourceRoot = _meshyDccNormalizePath (getFilenamePath (getSourceFileName()))" in text
    assert "local userScripts = _meshyDccNormalizePath (getDir #userScripts)" in text
    assert "local userStartupScripts = _meshyDccNormalizePath (getDir #userStartupScripts)" in text
    assert "source = Path(r'''" in text
    assert "versions_dir = install_dir / 'versions'" in text
    assert "current_file = install_dir / 'current.txt'" in text
    assert "version_name = '1.2.3'" in text
    assert "{{VERSION}}" not in text
    assert "meshy_dcc_3dsmax.install_menu()" in text
    assert "meshy_dcc_3dsmax.install_shutdown_callback()" in text
    assert "meshy_dcc_3dsmax.main()" in text
    assert "capture_bootstrap_errors" in text
    assert "with capture_bootstrap_errors(" in text
    assert "def _cleanup_obsolete_payloads(active_key):" in text
    assert "_cleanup_obsolete_payloads(key)" in text
    assert 'button installBtn "Install"' in text
    assert 'button uninstallBtn "Uninstall"' in text
    assert "meshy_dcc_3dsmax.stop_sidecar_bridge()" in text
    assert "from meshy_dcc_core.install_lifecycle import safe_remove_tree" in text
    assert "sys.modules.pop(name, None)" in text
    assert "installed and runtime startup requested" in text
    assert "meshy-dcc-3dsmax install failed:" in text
    assert "Failed to stop meshy-dcc-3dsmax sidecar before uninstall" in text
    assert "uninstall requires a 3ds Max restart" in text
    assert "meshy-dcc-3dsmax uninstall failed:" in text
    assert "startup_script.unlink()" in text
    assert "uninstall_marker = Path(r'''" in text
    assert ") / 'meshy_dcc_3dsmax_uninstall_pending'" in text
    assert "_SAFE_NAME = re.compile" in text
    assert "st_file_attributes" in text
    assert "refusing" in text
    assert "startup_tmp" in text
    assert "os.replace(str(startup_tmp), str(startup_script))" in text


def test_generated_install_startup_copy_is_atomic_against_destination_symlink(tmp_path):
    """Execute the generated copy helper and inject a destination-link race."""
    template = (TEMPLATES_DIR / "install.ms").read_text(encoding="utf-8")
    install_source = _embedded_python(template.split("fn _meshyDccUninstall", 1)[0])
    paths = {
        "source": tmp_path / "source",
        "install_dir": tmp_path / "install",
        "versions_dir": tmp_path / "install" / "versions",
        "current_file": tmp_path / "install" / "current.txt",
        "uninstall_marker": tmp_path / "uninstall.pending",
        "legacy_uninstall_marker": tmp_path / "install" / "uninstall.pending",
        "startup_dir": tmp_path / "startup",
        "startup_script": tmp_path / "startup" / "meshy_dcc_3dsmax_startup.ms",
    }
    for name, value in paths.items():
        install_source = re.sub(
            rf"^{name} = Path\(r'''.*?\n",
            f"{name} = Path(r'''{value.as_posix()}''')\n",
            install_source,
            flags=re.MULTILINE,
        )
    prefix = install_source.split("_stop_existing('install')", 1)[0]
    namespace = {}
    compile(prefix, "generated-install-runtime", "exec")
    exec(prefix, namespace)
    version_dir = paths["versions_dir"] / "v1"
    (version_dir / "startup").mkdir(parents=True)
    payload = version_dir / "startup" / "meshy_dcc_3dsmax_startup.ms"
    payload.write_text("generated", encoding="utf-8")
    paths["startup_dir"].mkdir()
    outside = tmp_path / "outside.ms"
    outside.write_text("must survive", encoding="utf-8")
    original_replace = namespace["os"].replace

    def race_replace(source, destination):
        Path(destination).symlink_to(outside)
        return original_replace(source, destination)

    # ``namespace["os"]`` is the real ``os`` module; restoring it here prevents
    # the injected replace from leaking into unrelated tests.
    namespace["os"].replace = race_replace
    try:
        namespace["_copy_startup"](version_dir)
    finally:
        namespace["os"].replace = original_replace
    assert outside.read_text(encoding="utf-8") == "must survive"
    assert paths["startup_script"].read_text(encoding="utf-8") == "generated"


def test_generated_current_activation_rebinds_parent_after_atomic_replace(tmp_path, monkeypatch):
    """The generated current marker transaction detects a parent swap at readback."""
    template = (TEMPLATES_DIR / "install.ms").read_text(encoding="utf-8")
    source = _embedded_python(template.split("fn _meshyDccUninstall", 1)[0])
    paths = {
        "source": tmp_path / "source",
        "install_dir": tmp_path / "install",
        "versions_dir": tmp_path / "install" / "versions",
        "current_file": tmp_path / "install" / "current.txt",
        "uninstall_marker": tmp_path / "uninstall.pending",
        "legacy_uninstall_marker": tmp_path / "install" / "uninstall.pending",
        "startup_dir": tmp_path / "startup",
        "startup_script": tmp_path / "startup" / "startup.ms",
    }
    for name, value in paths.items():
        source = re.sub(
            rf"^{name} = Path\(r'''.*?\n",
            f"{name} = Path(r'''{value.as_posix()}''')\n",
            source,
            flags=re.MULTILINE,
        )
    prefix, activation = source.split("with os.scandir(str(install_dir)) as _install_handle:", 1)
    activation = "with os.scandir(str(install_dir)) as _install_handle:" + activation.split("_copy_startup(version_dir)", 1)[0]
    namespace = {}
    exec(prefix.split("_stop_existing('install')", 1)[0], namespace)
    paths["install_dir"].mkdir()
    paths["versions_dir"].mkdir()
    namespace["key"] = "v1"
    namespace["version_dir"] = paths["versions_dir"] / "v1"
    namespace["version_dir"].mkdir()
    original_replace = namespace["os"].replace

    def swap_after_replace(source_path, destination):
        result = original_replace(source_path, destination)
        paths["install_dir"].rename(tmp_path / "install-replaced")
        paths["install_dir"].mkdir()
        return result

    monkeypatch.setattr(namespace["os"], "replace", swap_after_replace)
    with pytest.raises(RuntimeError, match="identity changed"):
        exec(activation, namespace)
    assert (tmp_path / "install-replaced" / "current.txt").read_text(encoding="utf-8").strip() == "v1"
    assert not (paths["install_dir"] / "current.txt").exists()


def test_generated_startup_cleanup_rejects_replacement_tree(tmp_path, monkeypatch):
    """Execute startup cleanup with a helper seam that swaps in a symlink."""
    template = (TEMPLATES_DIR / "meshy_dcc_3dsmax_startup.ms").read_text(encoding="utf-8")
    startup_source = _embedded_python(template)
    paths = {
        "root": tmp_path / "install",
        "uninstall_marker": tmp_path / "pending",
        "legacy_uninstall_marker": tmp_path / "install" / "pending",
        "startup_script": tmp_path / "startup.ms",
    }
    for name, value in paths.items():
        startup_source = re.sub(
            rf"^{name} = Path\(r'''.*?\n",
            f"{name} = Path(r'''{value.as_posix()}''')\n",
            startup_source,
            flags=re.MULTILINE,
        )
    prefix = startup_source.split("if _uninstall_pending():", 1)[0]
    namespace = {}
    compile(prefix, "generated-startup-runtime", "exec")
    exec(prefix, namespace)
    root = paths["root"]
    root.mkdir()
    target = root / "obsolete"
    target.mkdir()
    outside = tmp_path / "foreign"
    outside.mkdir()
    (outside / "keep.txt").write_text("keep", encoding="utf-8")
    package = root / "python"
    package.mkdir()
    namespace["_installed_root"] = lambda: (root, None)
    namespace["_validated_pkg"] = lambda base, base_id=None: (package, None)
    original_scandir = namespace["os"].scandir
    swapped = {"done": False}

    def adversarial_scandir(path):
        entries = list(original_scandir(path))
        if Path(path) == target and not swapped["done"]:
            swapped["done"] = True
            target.rmdir()
            target.symlink_to(outside, target_is_directory=True)
        return entries

    monkeypatch.setattr(namespace["os"], "scandir", adversarial_scandir)
    with pytest.raises((RuntimeError, OSError), match="linked/reparse|identity|directory"):
        namespace["_safe_remove_tree"](target)
    assert (outside / "keep.txt").read_text(encoding="utf-8") == "keep"
    assert target.is_symlink()


def test_uninstall_script_escapes_pending_marker_newline_for_nested_python(tmp_path):
    """Uninstall marker Python must survive MaxScript string unescaping."""
    text = _generated_install_script(tmp_path)

    assert "uninstall_marker.write_text('pending\\\\n', encoding='utf-8')" in text
    assert "uninstall_marker.write_text('pending\\n', encoding='utf-8')" not in text


def test_startup_script_installs_menu_after_adding_package_path(tmp_path):
    """Restarting 3ds Max after MZP install should restore the Meshy DCC menu."""
    assembler = _load_assembler()

    assembler.write_startup_template(tmp_path)

    text = (tmp_path / "startup" / "meshy_dcc_3dsmax_startup.ms").read_text(encoding="utf-8")
    assert text == (TEMPLATES_DIR / "meshy_dcc_3dsmax_startup.ms").read_text(encoding="utf-8")
    assert "local installRoot = _meshyDccNormalizePath" in text
    assert "MESHY_DCC_3DSMAX_BOOTSTRAP_PATHS" in text
    assert "MESHY_DCC_3DSMAX_ROOT" in text
    assert "MESHY_DCC_CORE_ROOT" in text
    assert "MESHY_DCC_SERVER_ROOT" in text
    assert "current = current_file.read_text" in text
    assert "versions_dir / current" in text
    assert "def _is_python37_root(path):" in text
    assert "base.parent / 'python'" in text
    assert "def _compatible_python_path(path):" in text
    assert "sys.path.insert(0, str(pkg))" in text
    assert "meshy_dcc_3dsmax.install_menu()" in text
    assert "meshy_dcc_3dsmax.install_shutdown_callback()" in text
    assert "meshy_dcc_3dsmax.main()" in text
    assert "capture_bootstrap_errors" in text
    assert "phase='mzp_startup'" in text
    assert "MESHY_DCC_3DSMAX_PORT" not in text
    assert "MESHY_DCC_GATEWAY_PORT" not in text
    assert "def _cleanup_obsolete_payloads(active_root):" in text
    assert "_cleanup_obsolete_payloads(install_payload)" in text
    assert "from meshy_dcc_core.install_lifecycle import safe_remove_tree" in text
    assert "_SAFE_NAME = re.compile" in text
    assert "st_file_attributes" in text
    assert "refusing" in text


@pytest.mark.parametrize("current", ["..", ".", "../outside", "C:/outside", "foo\\\\bar", "CON"])
def test_generated_runtime_rejects_unsafe_current_names(tmp_path, current):
    """The embedded runtime must fail closed for traversal, absolute, and reserved names."""
    assembler = _load_assembler()
    install = _generated_install_script(tmp_path)
    startup_path = tmp_path / "startup"
    assembler.write_startup_template(tmp_path)
    startup = (startup_path / "meshy_dcc_3dsmax_startup.ms").read_text(encoding="utf-8")
    for text in (install, startup):
        assert "_SAFE_NAME.fullmatch(current or '')" in text
        assert "current.rstrip(' .') != current" in text
        assert "current.split('.')[0].upper() in _RESERVED_NAMES" in text
        assert current not in ("C:/outside",) or "os.path.realpath" in text


def test_generated_runtime_rebinds_identity_around_cleanup_and_import(tmp_path):
    assembler = _load_assembler()
    install = _generated_install_script(tmp_path)
    assembler.write_startup_template(tmp_path)
    startup = (tmp_path / "startup" / "meshy_dcc_3dsmax_startup.ms").read_text(encoding="utf-8")
    for text in (install, startup):
        assert "def _identity(path):" in text
        assert "identity changed" in text
        assert "st_file_attributes" in text
        assert "os.path.lexists(str(path))" in text
        assert "cleanup target reappeared" in text
        assert "runtime package" in text
    assert "os.replace(str(current_tmp), str(current_file))" in install
    assert "os.replace(str(startup_tmp), str(startup_script))" in install
    assert "if not os.path.lexists(str(path))" in install
    assert "if not os.path.lexists(str(path))" in startup


def test_release_payload_checker_uses_modern_python_root_on_py38_plus(tmp_path, monkeypatch):
    """Release smoke must not import cp37 native payloads on modern 3ds Max Python."""
    checker = _load_payload_checker()
    payload = tmp_path / "payload"
    (payload / "python").mkdir(parents=True)
    (payload / "python37").mkdir()

    monkeypatch.setattr(checker.sys, "version_info", (3, 10, 14))

    assert checker.python_root(payload) == payload / "python"


def test_extract_wheel_maps_data_scripts_next_to_packages(tmp_path):
    """Wheel .data/scripts entries must land where meshy_dcc_server can find them."""
    assembler = _load_assembler()
    wheel = tmp_path / "meshy_dcc_server-0.17.56-py3-none-win_amd64.whl"
    dest = tmp_path / "python"

    with zipfile.ZipFile(wheel, "w") as zf:
        zf.writestr("meshy_dcc_server/__init__.py", "__version__ = '0.17.56'\n")
        zf.writestr("meshy_dcc_server-0.17.56.data/scripts/meshy-dcc-server.exe", b"binary")
        zf.writestr(
            "meshy_dcc_server-0.17.56.dist-info/METADATA",
            "Metadata-Version: 2.1\nName: meshy-dcc-server\nVersion: 0.17.56\n",
        )

    assembler.extract_wheel(wheel, dest)

    assert (dest / "meshy_dcc_server" / "__init__.py").is_file()
    assert (dest / "scripts" / "meshy-dcc-server.exe").read_bytes() == b"binary"
    assert not (dest / "meshy_dcc_server-0.17.56.data").exists()
    assert (dest / "meshy_dcc_server-0.17.56.dist-info" / "METADATA").is_file()


def test_extract_extension_lane_preserves_selected_distribution_metadata(tmp_path):
    assembler = _load_assembler()
    wheel = tmp_path / "meshy_dcc_core-0.20.22-cp37-cp37m-win_amd64.whl"
    dest = tmp_path / "python37"
    with zipfile.ZipFile(wheel, "w") as zf:
        zf.writestr("meshy_dcc_core/_core.pyd", b"cp37")
        zf.writestr(
            "meshy_dcc_core-0.20.22.dist-info/METADATA",
            "Metadata-Version: 2.1\nName: meshy-dcc-core\nVersion: 0.20.22\n",
        )

    assembler.extract_wheel(wheel, dest, extensions_only=True)

    assert (dest / "meshy_dcc_core" / "_core.pyd").read_bytes() == b"cp37"
    assert (dest / "meshy_dcc_core-0.20.22.dist-info" / "METADATA").is_file()


def test_wheel_metadata_path_must_match_distribution_and_version(tmp_path):
    assembler = _load_assembler()
    wheel = tmp_path / "meshy_dcc_core-0.20.22-cp37-cp37m-win_amd64.whl"
    with zipfile.ZipFile(wheel, "w") as archive:
        archive.writestr("foreign_project-9.9.dist-info/METADATA", _metadata("meshy-dcc-core", "0.20.22"))

    with pytest.raises(RuntimeError, match="metadata|identity|canonical"):
        assembler._verified_wheel_metadata(wheel, "meshy-dcc-core", "0.20.22")


def test_wheel_extraction_rejects_parent_path_escape_before_write(tmp_path):
    assembler = _load_assembler()
    wheel = tmp_path / "payload.whl"
    destination = tmp_path / "runtime"
    escaped = tmp_path / "escaped.py"
    with zipfile.ZipFile(wheel, "w") as archive:
        archive.writestr("../escaped.py", b"foreign write")

    with pytest.raises(RuntimeError, match="path|archive|unsafe"):
        assembler.extract_wheel(wheel, destination)

    assert not escaped.exists()


def test_wheel_extraction_rejects_nested_link_destination(tmp_path):
    assembler = _load_assembler()
    wheel = tmp_path / "payload.whl"
    destination = tmp_path / "runtime"
    outside = tmp_path / "outside"
    outside.mkdir()
    try:
        destination.mkdir()
        (destination / "nested").symlink_to(outside, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("symlink creation unavailable")
    with zipfile.ZipFile(wheel, "w") as archive:
        archive.writestr("nested/escaped.py", b"foreign write")
    with pytest.raises(RuntimeError, match="unsafe|reparse|link"):
        assembler.extract_wheel(wheel, destination)
    assert not (outside / "escaped.py").exists()


def test_wheel_extraction_rejects_duplicate_members(tmp_path):
    assembler = _load_assembler()
    wheel = tmp_path / "payload.whl"
    with zipfile.ZipFile(wheel, "w") as archive:
        archive.writestr("meshy_dcc_core/__init__.py", b"first")
        archive.writestr("meshy_dcc_core/__init__.py", b"replacement")

    with pytest.raises(RuntimeError, match="duplicate|archive"):
        assembler.extract_wheel(wheel, tmp_path / "runtime")


def test_runtime_contract_rejects_tampered_record_payload(tmp_path):
    assembler = _load_assembler()
    requirements = ("meshy-dcc-server>=0.20.22,<1.0.0",)
    metadata_path = "meshy_dcc_core-0.20.22.dist-info/METADATA"
    core_metadata = _metadata("meshy-dcc-core", "0.20.22", requirements)
    trusted_digest = _record_hash(b"trusted bytes")
    bad_record = "meshy_dcc_core/__init__.py,sha256=" + trusted_digest + ",13\n"
    wheels = []
    for filename, payload in (
        ("meshy_dcc_core-0.20.22-cp37-cp37m-win_amd64.whl", b"tampered bytes"),
        ("meshy_dcc_core-0.20.22-cp38-abi3-win_amd64.whl", b"trusted bytes"),
    ):
        wheel = tmp_path / filename
        with zipfile.ZipFile(wheel, "w") as archive:
            archive.writestr(metadata_path, core_metadata)
            archive.writestr("meshy_dcc_core/__init__.py", payload)
            archive.writestr("meshy_dcc_core-0.20.22.dist-info/RECORD", bad_record)
        wheels.append(wheel)
    server = tmp_path / "meshy_dcc_server-0.20.22-py3-none-win_amd64.whl"
    with zipfile.ZipFile(server, "w") as archive:
        server_metadata_path = "meshy_dcc_server-0.20.22.dist-info/METADATA"
        server_metadata = _metadata("meshy-dcc-server", "0.20.22")
        archive.writestr(server_metadata_path, server_metadata)
        archive.writestr(
            "meshy_dcc_server-0.20.22.dist-info/RECORD",
            f"{server_metadata_path},sha256={_record_hash(server_metadata.encode())},{len(server_metadata.encode())}\n"
            "meshy_dcc_server-0.20.22.dist-info/RECORD,,\n",
        )

    with pytest.raises(RuntimeError, match="RECORD|hash|tamper|integrity"):
        assembler.verify_python37_runtime_contract(
            wheels,
            server,
            expected_core_version="0.20.22",
            expected_server_version="0.20.22",
        )


def test_release_payload_rejects_duplicate_archive_members_before_extract(tmp_path):
    checker = _load_payload_checker()
    mzp = tmp_path / "meshy-dcc-3dsmax-0.2.2-win64.mzp"
    with zipfile.ZipFile(mzp, "w") as archive:
        archive.writestr("payload/python/action.py", b"first")
        archive.writestr("payload/python/action.py", b"replacement")

    with pytest.raises(RuntimeError, match="duplicate|archive"):
        checker.payload_root(mzp)


def _minimal_mzp(assembler, tmp_path: Path, version: str = "0.2.2") -> Path:
    root = tmp_path / (f"meshy-dcc-3dsmax-{version}-win64")
    payload = root / "payload"
    for lane in ("python", "python37"):
        lane_root = payload / lane / "meshy_dcc_3dsmax"
        lane_root.mkdir(parents=True)
        (lane_root / "__version__.py").write_text(f"__version__ = '{version}'\n", encoding="utf-8")
    assembler.write_runtime_manifests(payload)
    (payload / "README.txt").write_bytes((ROOT / "packaging" / "README.txt").read_bytes())
    assembler.write_startup_template(payload)
    assembler.write_mzp_run(root, version)
    assembler.write_install_script(root, version)
    archive = tmp_path / f"meshy-dcc-3dsmax-{version}-win64.mzp"
    zip_base = archive.with_suffix("")
    import shutil

    zip_path = shutil.make_archive(str(zip_base), "zip", root_dir=root)
    Path(zip_path).rename(archive)
    return archive


def test_mzp_control_plane_rejects_redirect_and_extra_executable_member(tmp_path):
    assembler = _load_assembler()
    source = _minimal_mzp(assembler, tmp_path)
    tampered = tmp_path / "tampered.mzp"
    with zipfile.ZipFile(source) as incoming, zipfile.ZipFile(tampered, "w") as outgoing:
        for info in incoming.infolist():
            data = incoming.read(info)
            if info.filename == "mzp.run":
                data = data.replace(b'run "install.ms"', b'run "review-tamper.ms"')
            outgoing.writestr(info, data)
        outgoing.writestr("review-tamper.ms", b'python.Execute "foreign"\n')

    with zipfile.ZipFile(tampered) as archive:
        with pytest.raises(RuntimeError, match="control|allowlist|mzp.run"):
            assembler._verify_mzp_archive_integrity(archive, tampered.name, expected_version="0.2.2")


def test_release_checker_rejects_runtime_bytes_before_extract(tmp_path):
    assembler = _load_assembler()
    checker = _load_payload_checker()
    source = _minimal_mzp(assembler, tmp_path)
    tampered = tmp_path / "runtime-tampered.mzp"
    with zipfile.ZipFile(source) as incoming, zipfile.ZipFile(tampered, "w") as outgoing:
        for info in incoming.infolist():
            data = incoming.read(info)
            if info.filename == "payload/python/meshy_dcc_3dsmax/__version__.py":
                data = b"__version__ = 'foreign'\n"
            outgoing.writestr(info, data)

    with pytest.raises(RuntimeError, match="manifest|integrity"):
        checker.payload_root(tampered, expected_version="0.2.2")


def test_runtime_manifest_rejects_post_assembly_payload_tamper(tmp_path):
    assembler = _load_assembler()
    checker = _load_payload_checker()
    payload = tmp_path / "payload"
    for lane in ("python", "python37"):
        root = payload / lane
        root.mkdir(parents=True)
        (root / "action.py").write_bytes(b"trusted")
    assembler.write_runtime_manifests(payload)
    (payload / "python" / "action.py").write_bytes(b"tampered")

    with pytest.raises(RuntimeError, match="manifest|integrity|hash"):
        checker.verify_runtime_manifests(payload)


def _write_distribution_metadata(root, distribution, version, *, suffix=""):
    normalized = distribution.replace("-", "_")
    metadata = root / f"{normalized}-{version}{suffix}.dist-info" / "METADATA"
    metadata.parent.mkdir(parents=True)
    metadata.write_text(
        f"Metadata-Version: 2.1\nName: {distribution}\nVersion: {version}\n",
        encoding="utf-8",
    )
    return metadata


def test_release_payload_checker_executes_strict_runtime_version_contract(tmp_path):
    checker = _load_payload_checker()
    _write_distribution_metadata(tmp_path, "meshy-dcc-core", "0.4.3")
    _write_distribution_metadata(tmp_path, "meshy-dcc-server", "0.2.0")

    checker.verify_runtime_dependency_versions(tmp_path)

    core_metadata = next(tmp_path.glob("meshy_dcc_core-*.dist-info/METADATA"))
    core_metadata.write_text(
        "Metadata-Version: 2.1\nName: meshy-dcc-core\nVersion: 0.4.3rc1\n",
        encoding="utf-8",
    )
    with pytest.raises(RuntimeError, match="invalid meshy-dcc-core version"):
        checker.verify_runtime_dependency_versions(tmp_path)


def test_release_payload_checker_rejects_missing_or_ambiguous_runtime_metadata(tmp_path):
    (tmp_path / "meshy_dcc_server").mkdir()
    checker = _load_payload_checker()
    _write_distribution_metadata(tmp_path, "meshy-dcc-core", "0.4.3")
    _write_distribution_metadata(tmp_path, "meshy-dcc-server", "0.3.0")
    _write_distribution_metadata(tmp_path, "meshy-dcc-core", "0.4.3", suffix=".duplicate")

    with pytest.raises(RuntimeError, match="ambiguous meshy-dcc-core metadata"):
        checker.verify_runtime_dependency_versions(tmp_path)

    for metadata in tmp_path.glob("meshy_dcc_core-*.duplicate.dist-info/METADATA"):
        metadata.unlink()
    for metadata in tmp_path.glob("meshy_dcc_server-*.dist-info/METADATA"):
        metadata.unlink()
    with pytest.raises(RuntimeError, match="ambiguous meshy-dcc-server metadata"):
        checker.verify_runtime_dependency_versions(tmp_path)


@pytest.mark.parametrize("template", ["install.ms", "meshy_dcc_3dsmax_startup.ms"])
def test_embedded_runtime_guard_checks_optional_server(tmp_path, template):
    source = _embedded_python((TEMPLATES_DIR / template).read_text(encoding="utf-8"))
    start = source.index("    min_core_version =")
    end = source.index("    with capture_bootstrap_errors(", start)
    namespace = {"re": re, "Parser": Parser, "pkg": tmp_path}
    exec(textwrap.dedent(source[start:end]), namespace)
    _write_distribution_metadata(tmp_path, "meshy-dcc-core", "0.4.3")
    namespace["_require_runtime_versions"]()
    _write_distribution_metadata(tmp_path, "meshy-dcc-server", "0.1.9")
    with pytest.raises(RuntimeError, match="unsupported meshy-dcc-server"):
        namespace["_require_runtime_versions"]()


def test_all_runtime_guards_read_canonical_distribution_metadata():
    from meshy_dcc_3dsmax import install_cli as cli

    rendered = cli.render_startup_script(ROOT / ".tmp-bootstrap-errors")
    guards = [
        (TEMPLATES_DIR / "install.ms").read_text(encoding="utf-8"),
        (TEMPLATES_DIR / "meshy_dcc_3dsmax_startup.ms").read_text(encoding="utf-8"),
        rendered,
    ]
    for guard in guards:
        assert "*.dist-info/METADATA" in guard
        assert "from email.parser import Parser" in guard
        assert "getattr(meshy_dcc_core, '__version__'" not in guard
        assert "re.fullmatch('[0-9]+(?:[.][0-9]+)*', value)" in guard


def _write_wheel(path, files):
    with zipfile.ZipFile(path, "w") as zf:
        for name, content in files.items():
            zf.writestr(name, content)


def _metadata_wheel(path, name, requirements=(), version="0.20.22", extra_files=None):
    metadata = f"Metadata-Version: 2.1\nName: {name}\n"
    if version is not None:
        metadata += f"Version: {version}\n"
    metadata += "".join(f"Requires-Dist: {requirement}\n" for requirement in requirements)
    dist_info_root = name.replace("-", "_") + f"-{version or 'unknown'}.dist-info"
    metadata_path = dist_info_root + "/METADATA"
    record_path = dist_info_root + "/RECORD"
    files = {metadata_path: metadata}
    files.update(extra_files or {})
    rows = []
    for member, value in files.items():
        data = value.encode("utf-8") if isinstance(value, str) else value
        rows.append(f"{member},sha256={_record_hash(data)},{len(data)}")
    files[record_path] = "\n".join(rows + [f"{record_path},,"]) + "\n"
    _write_wheel(path, files)


def test_core_04_mzp_uses_only_the_modern_wheel(tmp_path, monkeypatch):
    assembler = _load_assembler()
    checker = _load_payload_checker()
    wheel = tmp_path / "meshy_dcc_core-0.4.3-cp38-abi3-win_amd64.whl"
    _metadata_wheel(wheel, "meshy-dcc-core", version="0.4.3", extra_files={"meshy_dcc_core/_core.pyd": b"abi3"})
    assert assembler._core_wheel_tags("0.4.3") == [("cp38", "abi3", "win_amd64")]
    index = {
        "0.3.0": [
            {"filename": f"meshy_dcc_core-0.3.0-{tag}-win_amd64.whl", "packagetype": "bdist_wheel"}
            for tag in ("cp37-cp37m", "cp38-abi3")
        ],
        "0.4.3": [
            {
                "filename": wheel.name,
                "packagetype": "bdist_wheel",
                "url": wheel.as_uri(),
                "digests": {"sha256": hashlib.sha256(wheel.read_bytes()).hexdigest()},
            }
        ],
    }
    response = mock.MagicMock()
    response.__enter__.return_value.read.return_value = json.dumps({"releases": index}).encode()
    monkeypatch.setattr(assembler.urllib.request, "urlopen", mock.Mock(return_value=response))

    def download(url, dest):
        assert url == wheel.as_uri()
        Path(dest).write_bytes(wheel.read_bytes())

    monkeypatch.setattr(assembler.urllib.request, "urlretrieve", download)
    from meshy_dcc_3dsmax.__version__ import __version__

    archive = assembler.assemble(ROOT, __version__, tmp_path / "out")
    payload, temporary = checker.payload_root(archive)
    try:
        assert not (payload / "python37").exists()
        checker.verify_runtime_manifests(payload)
        checker.verify_runtime_dependency_versions(payload / "python")
        _write_distribution_metadata(payload / "python", "meshy-dcc-server", "0.1.9")
        with pytest.raises(RuntimeError, match="unsupported meshy-dcc-server"):
            checker.verify_runtime_dependency_versions(payload / "python")
    finally:
        temporary.cleanup()


def _runtime_wheels(tmp_path, *, core_requirements=None, abi3_requirements=None, server_requirements=()):
    core_requirements = core_requirements or (
        "meshy-dcc-server>=0.18.17,<1.0.0",
        "typing-extensions==4.7.1 ; python_full_version < '3.8' and extra == 'test'",
    )
    cp37 = tmp_path / "meshy_dcc_core-0.20.22-cp37-cp37m-win_amd64.whl"
    abi3 = tmp_path / "meshy_dcc_core-0.20.22-cp38-abi3-win_amd64.whl"
    server = tmp_path / "meshy_dcc_server-0.20.22-py3-none-win_amd64.whl"
    _metadata_wheel(cp37, "meshy-dcc-core", core_requirements, extra_files={"meshy_dcc_core/_core.pyd": b"cp37"})
    _metadata_wheel(
        abi3,
        "meshy-dcc-core",
        abi3_requirements or core_requirements,
        extra_files={"meshy_dcc_core/__init__.py": "__version__ = '0.20.22'\n", "meshy_dcc_core/_core.pyd": b"abi3"},
    )
    _metadata_wheel(
        server,
        "meshy-dcc-server",
        server_requirements,
        extra_files={"meshy_dcc_server/__init__.py": "__version__ = '0.20.22'\n"},
    )
    return [cp37, abi3], server


def test_python37_runtime_accepts_public_zero_dependency_core(tmp_path):
    assembler = _load_assembler()
    core_wheels, server_wheel = _runtime_wheels(tmp_path)

    assembler.verify_python37_runtime_contract(
        core_wheels,
        server_wheel,
        expected_core_version="0.20.22",
        expected_server_version="0.20.22",
    )


def test_runtime_contract_accepts_applicable_marker_on_required_server_dependency(tmp_path):
    assembler = _load_assembler()
    marked_requirement = "meshy-dcc-server>=0.20.22,<1.0.0 ; python_version >= '3.7'"
    core_wheels, server_wheel = _runtime_wheels(
        tmp_path,
        core_requirements=(marked_requirement,),
    )

    assembler.verify_python37_runtime_contract(
        core_wheels,
        server_wheel,
        expected_core_version="0.20.22",
        expected_server_version="0.20.22",
    )


def test_python37_marker_environment_cannot_inherit_the_build_interpreter_version(tmp_path):
    assembler = _load_assembler()
    core_wheels, server_wheel = _runtime_wheels(
        tmp_path,
        core_requirements=(
            "meshy-dcc-server>=0.20.22,<1.0.0",
            "typing-extensions==4.7.1 ; implementation_version < '3.8'",
        ),
    )

    with pytest.raises(RuntimeError, match="unclosed|typing"):
        assembler.verify_python37_runtime_contract(
            core_wheels,
            server_wheel,
            expected_core_version="0.20.22",
            expected_server_version="0.20.22",
        )


def test_runtime_contract_accepts_standards_valid_pep440_exclusions(tmp_path):
    assembler = _load_assembler()
    core_wheels, server_wheel = _runtime_wheels(
        tmp_path,
        core_requirements=("meshy-dcc-server>=0.20.22,!=0.20.23.post1,<1.0.0",),
    )

    assembler.verify_python37_runtime_contract(
        core_wheels,
        server_wheel,
        expected_core_version="0.20.22",
        expected_server_version="0.20.22",
    )


def test_python37_runtime_rejects_default_dependency_hidden_by_extra_or(tmp_path):
    """An extra marker must not hide a dependency that also applies to default Python 3.7."""
    assembler = _load_assembler()
    core_wheels, server_wheel = _runtime_wheels(
        tmp_path,
        core_requirements=(
            "meshy-dcc-server>=0.20.22,<1.0.0",
            "typing-extensions==4.7.1 ; python_full_version < '3.8' or extra == 'test'",
        ),
    )

    with pytest.raises(RuntimeError, match="unclosed|dependency drift"):
        assembler.verify_python37_runtime_contract(
            core_wheels,
            server_wheel,
            expected_core_version="0.20.22",
            expected_server_version="0.20.22",
        )


@pytest.mark.parametrize(
    "extra_requirement",
    [
        "typing-extensions==4.7.1 ; python_full_version < '3.8'",
        "another-runtime-dependency>=1",
    ],
)
def test_python37_runtime_rejects_adapter_backfill_and_unclosed_dependencies(tmp_path, extra_requirement):
    assembler = _load_assembler()
    core_wheels, server_wheel = _runtime_wheels(
        tmp_path,
        core_requirements=("meshy-dcc-server>=0.18.17,<1.0.0", extra_requirement),
    )

    with pytest.raises(RuntimeError, match="unclosed meshy-dcc-core"):
        assembler.verify_python37_runtime_contract(
            core_wheels,
            server_wheel,
            expected_core_version="0.20.22",
            expected_server_version="0.20.22",
        )


def test_python37_runtime_rejects_server_dependencies_and_wrong_identity(tmp_path):
    assembler = _load_assembler()
    core_wheels, server_wheel = _runtime_wheels(tmp_path, server_requirements=("unexpected>=1",))

    with pytest.raises(RuntimeError, match="unclosed meshy-dcc-server"):
        assembler.verify_python37_runtime_contract(
            core_wheels,
            server_wheel,
            expected_core_version="0.20.22",
            expected_server_version="0.20.22",
        )

    _metadata_wheel(server_wheel, "not-meshy-dcc-server")
    with pytest.raises(RuntimeError, match="identity"):
        assembler.verify_python37_runtime_contract(
            core_wheels,
            server_wheel,
            expected_core_version="0.20.22",
            expected_server_version="0.20.22",
        )


def test_python37_runtime_requires_exact_two_core_lanes_and_versions(tmp_path):
    assembler = _load_assembler()
    core_wheels, server_wheel = _runtime_wheels(tmp_path)

    with pytest.raises(RuntimeError, match="cp37"):
        assembler.verify_python37_runtime_contract(
            core_wheels[1:],
            server_wheel,
            expected_core_version="0.20.22",
            expected_server_version="0.20.22",
        )


def test_runtime_contract_rejects_default_dependency_drift_between_core_lanes(tmp_path):
    assembler = _load_assembler()
    core_wheels, server_wheel = _runtime_wheels(
        tmp_path,
        abi3_requirements=("meshy-dcc-server>=0.18.17,<1.0.0", "modern-only-default>=1"),
    )

    with pytest.raises(RuntimeError, match="Core wheel runtime dependency drift"):
        assembler.verify_python37_runtime_contract(
            core_wheels,
            server_wheel,
            expected_core_version="0.20.22",
            expected_server_version="0.20.22",
        )

    with pytest.raises(RuntimeError, match="version"):
        assembler.verify_python37_runtime_contract(
            core_wheels,
            server_wheel,
            expected_core_version="0.20.23",
            expected_server_version="0.20.22",
        )


@pytest.mark.parametrize(
    "path",
    [
        "typing_extensions.py",
        "Typing-Extensions/__init__.py",
        "typing.extensions-4.7.1.dist-info/METADATA",
        "nested/typing_extensions.pyc",
    ],
)
def test_payload_policy_rejects_typing_extensions_aliases(path):
    assembler = _load_assembler()

    with pytest.raises(RuntimeError, match="typing_extensions"):
        assembler.assert_no_typing_extensions([path], "test payload")


def test_adapter_has_no_runtime_backfill_lock_and_requires_fixed_public_core():
    assembler = _load_assembler()
    project = (ROOT / "pyproject.toml").read_text(encoding="utf-8")

    assert not (ROOT / "packaging" / "mzp-runtime.lock.json").exists()
    assert assembler.resolve_dependency_minimum(ROOT, "meshy-dcc-core") == "0.4.3"
    assert "typing-extensions" not in project.casefold()


def test_dependency_resolver_honors_the_complete_declared_range(tmp_path):
    assembler = _load_assembler()
    (tmp_path / "pyproject.toml").write_text(
        '[project]\ndependencies = ["meshy-dcc-core>=0.20.22,<1.0.0"]\n',
        encoding="utf-8",
    )
    response = mock.MagicMock()
    response.read.return_value = json.dumps(
        {
            "info": {"version": "1.0.0"},
            "releases": {
                "0.20.22": [
                    {
                        "filename": "meshy_dcc_core-0.20.22-cp37-cp37m-win_amd64.whl",
                        "packagetype": "bdist_wheel",
                    },
                    {
                        "filename": "meshy_dcc_core-0.20.22-cp38-abi3-win_amd64.whl",
                        "packagetype": "bdist_wheel",
                    },
                ],
                "1.0.0": [
                    {
                        "filename": "meshy_dcc_core-1.0.0-cp37-cp37m-win_amd64.whl",
                        "packagetype": "bdist_wheel",
                    },
                    {
                        "filename": "meshy_dcc_core-1.0.0-cp38-abi3-win_amd64.whl",
                        "packagetype": "bdist_wheel",
                    },
                ],
            },
        }
    ).encode("utf-8")
    response.__enter__.return_value = response

    with mock.patch.object(assembler.urllib.request, "urlopen", return_value=response):
        assert assembler.resolve_dependency_version(tmp_path, "meshy-dcc-core") == "0.20.22"


def test_selected_pep440_post_release_satisfies_server_specifier():
    assembler = _load_assembler()
    from packaging.specifiers import SpecifierSet

    assert assembler._satisfies_release_specifier("0.20.22.post1", SpecifierSet(">=0.20.22,<1.0.0"))


def test_dependency_resolver_selects_a_pep440_post_release(tmp_path):
    assembler = _load_assembler()
    (tmp_path / "pyproject.toml").write_text(
        '[project]\ndependencies = ["meshy-dcc-server>=0.20.22,<1.0.0"]\n', encoding="utf-8"
    )
    filename = "meshy_dcc_server-0.20.22.post1-py3-none-win_amd64.whl"
    response = mock.MagicMock()
    response.read.return_value = json.dumps(
        {
            "releases": {
                "0.20.22.post1": [
                    {
                        "filename": filename,
                        "packagetype": "bdist_wheel",
                        "yanked": False,
                    }
                ]
            }
        }
    ).encode("utf-8")
    response.__enter__.return_value = response
    with mock.patch.object(assembler.urllib.request, "urlopen", return_value=response):
        assert assembler.resolve_dependency_version(tmp_path, "meshy-dcc-server") == "0.20.22.post1"


def test_dependency_resolver_fails_closed_without_a_matching_release(tmp_path):
    assembler = _load_assembler()
    (tmp_path / "pyproject.toml").write_text(
        '[project]\ndependencies = ["meshy-dcc-server>=0.20.22,<1.0.0"]\n',
        encoding="utf-8",
    )
    response = mock.MagicMock()
    response.read.return_value = json.dumps(
        {"info": {"version": "1.0.0"}, "releases": {"1.0.0": [{"packagetype": "bdist_wheel"}]}}
    ).encode("utf-8")
    response.__enter__.return_value = response

    with mock.patch.object(assembler.urllib.request, "urlopen", return_value=response):
        with pytest.raises(RuntimeError, match="no published version.*declared range"):
            assembler.resolve_dependency_version(tmp_path, "meshy-dcc-server")


def test_dependency_resolver_rejects_a_release_with_yanked_required_windows_wheels(tmp_path):
    assembler = _load_assembler()
    (tmp_path / "pyproject.toml").write_text(
        '[project]\ndependencies = ["meshy-dcc-core>=0.20.22,<1.0.0"]\n',
        encoding="utf-8",
    )
    response = mock.MagicMock()
    response.read.return_value = json.dumps(
        {
            "releases": {
                "0.20.22": [
                    {
                        "filename": "meshy_dcc_core-0.20.22-cp312-cp312-manylinux_x86_64.whl",
                        "packagetype": "bdist_wheel",
                        "yanked": False,
                    },
                    {
                        "filename": "meshy_dcc_core-0.20.22-cp37-cp37m-win_amd64.whl",
                        "packagetype": "bdist_wheel",
                        "yanked": True,
                    },
                    {
                        "filename": "meshy_dcc_core-0.20.22-cp38-abi3-win_amd64.whl",
                        "packagetype": "bdist_wheel",
                        "yanked": True,
                    },
                ]
            }
        }
    ).encode("utf-8")
    response.__enter__.return_value = response

    with mock.patch.object(assembler.urllib.request, "urlopen", return_value=response):
        with pytest.raises(RuntimeError, match="no published version.*declared range"):
            assembler.resolve_dependency_version(tmp_path, "meshy-dcc-core")


@pytest.mark.parametrize(
    ("distribution", "dependency", "required", "decoys"),
    [
        (
            "meshy-dcc-core",
            "meshy-dcc-core>=0.20.22,<1.0.0",
            [
                "meshy_dcc_core-0.20.22-cp37-cp37m-win_amd64.whl",
                "meshy_dcc_core-0.20.22-cp38-abi3-win_amd64.whl",
            ],
            [
                "attacker_core-0.20.22-cp37-cp37m-win_amd64.whl",
                "attacker_core-0.20.22-cp38-abi3-win_amd64.whl",
            ],
        ),
        (
            "meshy-dcc-server",
            "meshy-dcc-server>=0.20.22,<1.0.0",
            ["meshy_dcc_server-0.20.22-py3-none-win_amd64.whl"],
            ["attacker_server-0.20.22-py3-none-win_amd64.whl"],
        ),
    ],
)
def test_dependency_resolver_rejects_unrelated_wheels_with_required_tags(
    tmp_path, distribution, dependency, required, decoys
):
    assembler = _load_assembler()
    (tmp_path / "pyproject.toml").write_text(
        '[project]\ndependencies = ["%s"]\n' % dependency,
        encoding="utf-8",
    )
    files = [{"filename": filename, "packagetype": "bdist_wheel", "yanked": True} for filename in required] + [
        {"filename": filename, "packagetype": "bdist_wheel", "yanked": False} for filename in decoys
    ]
    response = mock.MagicMock()
    response.read.return_value = json.dumps({"releases": {"0.20.22": files}}).encode("utf-8")
    response.__enter__.return_value = response

    with mock.patch.object(assembler.urllib.request, "urlopen", return_value=response):
        with pytest.raises(RuntimeError, match="no published version.*declared range"):
            assembler.resolve_dependency_version(tmp_path, distribution)


@pytest.mark.parametrize(
    ("downloader", "filename"),
    [
        ("download_core_wheels", "meshy_dcc_core-0.20.22-cp37-cp37m-win_amd64.whl"),
        ("download_server_wheel", "meshy_dcc_server-0.20.22-py3-none-win_amd64.whl"),
    ],
)
def test_dependency_downloaders_never_consume_yanked_target_wheels(tmp_path, downloader, filename):
    assembler = _load_assembler()
    response = mock.MagicMock()
    response.read.return_value = json.dumps(
        {
            "urls": [
                {
                    "filename": filename,
                    "packagetype": "bdist_wheel",
                    "url": "https://example.invalid/yanked.whl",
                    "yanked": True,
                }
            ]
        }
    ).encode("utf-8")
    response.__enter__.return_value = response

    with mock.patch.object(assembler.urllib.request, "urlopen", return_value=response):
        with mock.patch.object(assembler.urllib.request, "urlretrieve") as retrieve:
            with pytest.raises(RuntimeError, match="Expected one"):
                getattr(assembler, downloader)("0.20.22", tmp_path)
    retrieve.assert_not_called()


@pytest.mark.parametrize(
    ("downloader", "filenames"),
    [
        (
            "download_core_wheels",
            [
                "attacker_core-0.20.22-cp37-cp37m-win_amd64.whl",
                "attacker_core-0.20.22-cp38-abi3-win_amd64.whl",
            ],
        ),
        ("download_server_wheel", ["attacker_server-0.20.22-py3-none-win_amd64.whl"]),
    ],
)
def test_dependency_downloaders_reject_unrelated_wheels_with_required_tags(tmp_path, downloader, filenames):
    assembler = _load_assembler()
    response = mock.MagicMock()
    response.read.return_value = json.dumps(
        {
            "urls": [
                {
                    "filename": filename,
                    "packagetype": "bdist_wheel",
                    "url": "https://example.invalid/%s" % filename,
                    "yanked": False,
                }
                for filename in filenames
            ]
        }
    ).encode("utf-8")
    response.__enter__.return_value = response

    with mock.patch.object(assembler.urllib.request, "urlopen", return_value=response):
        with mock.patch.object(assembler.urllib.request, "urlretrieve") as retrieve:
            with pytest.raises(RuntimeError, match="Expected one"):
                getattr(assembler, downloader)("0.20.22", tmp_path)
    retrieve.assert_not_called()


def test_dependency_downloader_binds_downloaded_bytes_to_pypi_sha256(tmp_path):
    assembler = _load_assembler()
    filename = "meshy_dcc_server-0.20.22-py3-none-win_amd64.whl"
    response = mock.MagicMock()
    response.read.return_value = json.dumps(
        {
            "urls": [
                {
                    "filename": filename,
                    "packagetype": "bdist_wheel",
                    "url": "https://example.invalid/server.whl",
                    "yanked": False,
                    "digests": {"sha256": hashlib.sha256(b"trusted wheel").hexdigest()},
                }
            ]
        }
    ).encode("utf-8")
    response.__enter__.return_value = response

    with mock.patch.object(assembler.urllib.request, "urlopen", return_value=response):
        with mock.patch.object(
            assembler.urllib.request,
            "urlretrieve",
            side_effect=lambda _url, target: Path(target).write_bytes(b"tampered wheel"),
        ):
            with pytest.raises(RuntimeError, match="digest|sha256|integrity"):
                assembler.download_server_wheel("0.20.22", tmp_path)


def test_release_payload_rejects_archive_install_and_adapter_version_drift(tmp_path):
    checker = _load_payload_checker()
    package_root = tmp_path / "meshy-dcc-3dsmax-0.2.2-win64"
    payload = package_root / "payload"
    for lane in ("python", "python37"):
        package = payload / lane / "meshy_dcc_3dsmax"
        package.mkdir(parents=True)
        (package / "__version__.py").write_text('__version__ = "0.2.2"\n', encoding="utf-8")
    (package_root / "install.ms").write_text("py += \"version_name = '0.1.0'\\n\"\n", encoding="utf-8")

    with pytest.raises(RuntimeError, match="release version mismatch"):
        checker.verify_release_versions(payload, package_root, "0.2.2")


def test_runtime_and_legacy_bootstrap_dependency_ranges():
    from meshy_dcc_3dsmax import install_cli as cli

    install_template = (TEMPLATES_DIR / "install.ms").read_text(encoding="utf-8")
    startup_template = (TEMPLATES_DIR / "meshy_dcc_3dsmax_startup.ms").read_text(encoding="utf-8")

    assert cli.MIN_CORE_VERSION == "0.4.3"
    assert cli.MIN_SERVER_VERSION == "0.2.0"
    assert cli.MAX_CORE_VERSION == "0.5.0"
    assert cli.MAX_SERVER_VERSION == "0.4.0"
    for template in (install_template, startup_template):
        assert "min_core_version='0.4.3'" in template
        assert "min_server_version = '0.2.0'" in template
        assert "max_core_version = '0.5.0'" in template
        assert "max_server_version = '0.4.0'" in template


@pytest.mark.parametrize("core_version", ["0.4.3", "0.4.10"])
def test_lifecycle_accepts_supported_core_with_server_0_3(core_version):
    from meshy_dcc_3dsmax import install_cli as cli

    cli._validate_compatibility(
        {"python_version": "3.11.9", "host_version": "2025", "core_version": core_version, "server_version": "0.3.0"}
    )


@pytest.mark.parametrize(
    ("compatibility", "reason"),
    [
        (
            {
                "python_version": "3.7.9",
                "host_version": "2022",
                "core_version": "0.4.2",
                "server_version": "0.2.0",
            },
            "core_version_too_old",
        ),
        (
            {
                "python_version": "3.11.9",
                "host_version": "2025",
                "core_version": "0.5.0",
                "server_version": "0.3.0",
            },
            "core_version_unsupported",
        ),
        (
            {
                "python_version": "3.7.9",
                "host_version": "2022",
                "core_version": "0.4.3",
                "server_version": "0.1.9",
            },
            "server_version_too_old",
        ),
        (
            {
                "python_version": "3.7.9",
                "host_version": "2022",
                "core_version": "0.4.3",
                "server_version": "0.4.0",
            },
            "server_version_unsupported",
        ),
    ],
)
def test_lifecycle_rejects_core_and_server_versions_outside_the_release_range(compatibility, reason):
    from meshy_dcc_3dsmax import install_cli as cli

    with pytest.raises(cli.LifecycleError, match=reason) as captured:
        cli._validate_compatibility(compatibility)
    assert captured.value.reason == reason


def test_release_payload_rejects_adapter_local_typing_extensions(tmp_path):
    checker = _load_payload_checker()
    payload = tmp_path / "payload"
    (payload / "python" / "typing_extensions").mkdir(parents=True)
    (payload / "python" / "typing_extensions" / "__init__.py").write_text("", encoding="utf-8")

    with pytest.raises(RuntimeError, match="typing_extensions"):
        checker.reject_adapter_runtime_backfills(payload)


