"""Mock-HOM tests for the reusable HDA lifecycle tools."""

from __future__ import annotations

import hashlib
import importlib.util
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from skill_error_assertions import skill_error_detail
from skill_loader import skill_script_import_context

_SCRIPTS = Path(__file__).parents[1] / "src" / "meshy_dcc_houdini" / "skills" / "houdini-hda" / "scripts"


def _load_script(name: str) -> ModuleType:
    path = _SCRIPTS / name
    spec = importlib.util.spec_from_file_location("hda_lifecycle_{}".format(path.stem), path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    with skill_script_import_context(spec):
        spec.loader.exec_module(module)
    return module


def test_validate_hda_path_accepts_sidefx_expanded_library(tmp_path: Path) -> None:
    mod = _load_script("_hda_common.py")
    library = tmp_path / "normals_from_gsplats.1.0.hda"
    library.mkdir()
    (library / "Sections.list").write_text("INDEX__SECTION\n", encoding="utf-8")

    assert mod.validate_hda_path(str(library)) == library


def test_validate_hda_path_rejects_empty_hda_directory(tmp_path: Path) -> None:
    mod = _load_script("_hda_common.py")
    library = tmp_path / "not_a_library.hda"
    library.mkdir()

    with pytest.raises(FileNotFoundError, match="HDA library not found"):
        mod.validate_hda_path(str(library))


def test_install_hda_file_reports_expanded_library(tmp_path: Path) -> None:
    mod = _load_script("install_hda_file.py")
    library = tmp_path / "delight_gsplats.1.0.hda"
    library.mkdir()
    (library / "Sections.list").write_text("INDEX__SECTION\n", encoding="utf-8")
    definition = MagicMock()
    definition.nodeTypeName.return_value = "labs::delight_gsplats::1.0"
    definition.nodeType.return_value.category.return_value.name.return_value = "Sop"
    mock_hou = MagicMock()
    mock_hou.hda.definitionsInFile.return_value = [definition]

    with patch.dict(sys.modules, {"hou": mock_hou}):
        result = mod.install_hda_file(str(library))

    assert result["success"] is True
    assert result["context"]["library_format"] == "expanded"
    mock_hou.hda.installFile.assert_called_once_with(str(library))


def test_promote_hda_parameters_clones_interface_and_links_internal_tuple() -> None:
    mod = _load_script("promote_hda_parameters.py")
    template = MagicMock()
    cloned = MagicMock()
    template.clone.return_value = cloned
    source_tuple = MagicMock()
    source_tuple.parmTemplate.return_value = template
    source_tuple.eval.return_value = (1.25,)
    target_tuple = MagicMock()
    group = MagicMock()
    group.find.return_value = None

    node_type = MagicMock()
    node_type.definition.return_value = None
    parent = MagicMock()
    parent.path.return_value = "/obj/solar_asset"
    parent.type.return_value = node_type
    parent.parmTemplateGroup.return_value = group
    parent.parmTuple.return_value = target_tuple
    source = MagicMock()
    source.path.return_value = "/obj/solar_asset/bloom"
    source.parmTuple.return_value = source_tuple
    mock_hou = MagicMock()
    mock_hou.node.side_effect = lambda path: {
        "/obj/solar_asset": parent,
        "/obj/solar_asset/bloom": source,
    }.get(path)

    with patch.dict(sys.modules, {"hou": mock_hou}):
        result = mod.promote_hda_parameters(
            "/obj/solar_asset",
            [
                {
                    "source_node_path": "/obj/solar_asset/bloom",
                    "source_parm": "gain",
                    "name": "bloom_gain",
                    "label": "Bloom Gain",
                }
            ],
        )

    assert result["success"] is True
    assert result["context"]["promoted"] == [
        {
            "name": "bloom_gain",
            "label": "Bloom Gain",
            "source": "/obj/solar_asset/bloom/gain",
            "component_count": 1,
        }
    ]
    cloned.setName.assert_called_once_with("bloom_gain")
    cloned.setLabel.assert_called_once_with("Bloom Gain")
    group.append.assert_called_once_with(cloned)
    parent.setParmTemplateGroup.assert_called_once_with(group)
    target_tuple.set.assert_called_once_with((1.25,))
    source_tuple.set.assert_called_once_with(target_tuple, language=mock_hou.exprLanguage.Hscript)


def test_promote_hda_parameters_reacquires_tuple_after_definition_interface_change() -> None:
    mod = _load_script("promote_hda_parameters.py")
    template = MagicMock()
    template.clone.return_value = MagicMock()
    stale_source_tuple = MagicMock()
    stale_source_tuple.parmTemplate.return_value = template
    fresh_source_tuple = MagicMock()
    fresh_source_tuple.eval.return_value = (2.5,)
    target_tuple = MagicMock()
    group = MagicMock()
    group.find.return_value = None

    definition = MagicMock()
    definition.parmTemplateGroup.return_value = group
    node_type = MagicMock()
    node_type.definition.return_value = definition
    parent = MagicMock()
    parent.path.return_value = "/obj/solar_asset"
    parent.type.return_value = node_type
    parent.matchesCurrentDefinition.return_value = False
    parent.parmTuple.return_value = target_tuple
    source = MagicMock()
    source.path.return_value = "/obj/solar_asset/bloom"
    source.parmTuple.side_effect = [stale_source_tuple, fresh_source_tuple]
    mock_hou = MagicMock()
    mock_hou.node.side_effect = lambda path: {
        "/obj/solar_asset": parent,
        "/obj/solar_asset/bloom": source,
    }.get(path)

    with patch.dict(sys.modules, {"hou": mock_hou}):
        result = mod.promote_hda_parameters(
            "/obj/solar_asset",
            [{"source_node_path": "/obj/solar_asset/bloom", "source_parm": "gain"}],
        )

    assert result["success"] is True
    definition.setParmTemplateGroup.assert_called_once_with(group)
    fresh_source_tuple.eval.assert_called_once_with()
    fresh_source_tuple.set.assert_called_once_with(target_tuple, language=mock_hou.exprLanguage.Hscript)
    stale_source_tuple.set.assert_not_called()


def test_save_node_as_hda_persists_promoted_subnet_interface() -> None:
    mod = _load_script("save_node_as_hda.py")

    class _FolderSetParmTemplate:
        def __init__(self) -> None:
            self.clone = MagicMock()

    promoted_group = MagicMock()
    promoted_template = MagicMock()
    promoted_clone = MagicMock()
    promoted_template.clone.return_value = promoted_clone
    promoted_parm = MagicMock()
    promoted_parm.isSpare.return_value = True
    promoted_tuple = MagicMock()
    promoted_tuple.__iter__.return_value = iter([promoted_parm])
    promoted_tuple.parmTemplate.return_value = promoted_template
    built_in_parm = MagicMock()
    built_in_parm.isSpare.return_value = False
    built_in_tuple = MagicMock()
    built_in_tuple.__iter__.return_value = iter([built_in_parm])
    folder_template = _FolderSetParmTemplate()
    folder_parm = MagicMock()
    folder_parm.isSpare.return_value = True
    folder_tuple = MagicMock()
    folder_tuple.__iter__.return_value = iter([folder_parm])
    folder_tuple.parmTemplate.return_value = folder_template
    definition = MagicMock()
    hda_type = MagicMock()
    hda_type.definition.return_value = definition
    hda_node = MagicMock()
    hda_node.type.return_value = hda_type
    hda_node.path.return_value = "/obj/solar_asset"
    hda_node.name.return_value = "solar_asset"
    node = MagicMock()
    node.parmTuples.return_value = [built_in_tuple, folder_tuple, promoted_tuple]
    node.createDigitalAsset.return_value = hda_node
    mock_hou = MagicMock()
    mock_hou.FolderSetParmTemplate = _FolderSetParmTemplate
    mock_hou.node.return_value = node
    mock_hou.ParmTemplateGroup.return_value = promoted_group

    with patch.dict(sys.modules, {"hou": mock_hou}):
        with patch.object(mod, "validate_hda_path", return_value=Path("/assets/solar.hda")):
            result = mod.save_node_as_hda(
                "/obj/solar_asset",
                "/assets/solar.hda",
                "studio::solar",
                version="1.0.0",
            )

    assert result["success"] is True
    promoted_group.append.assert_called_once_with(promoted_clone)
    built_in_tuple.parmTemplate.assert_not_called()
    folder_template.clone.assert_not_called()
    definition.setParmTemplateGroup.assert_called_once_with(promoted_group)
    definition.save.assert_called_once_with(str(Path("/assets/solar.hda")))


def test_save_node_as_hda_refuses_existing_library_without_explicit_overwrite(tmp_path: Path) -> None:
    mod = _load_script("save_node_as_hda.py")
    hda_path = tmp_path / "solar.hda"
    hda_path.write_bytes(b"existing-library")
    before_sha256 = hashlib.sha256(hda_path.read_bytes()).hexdigest()
    node = MagicMock()
    mock_hou = MagicMock()
    mock_hou.node.return_value = node

    with patch.dict(sys.modules, {"hou": mock_hou}):
        result = mod.save_node_as_hda(
            "/obj/solar_asset",
            str(hda_path),
            "studio::solar",
        )

    assert result["success"] is False
    assert "already exists" in skill_error_detail(result).lower()
    assert hashlib.sha256(hda_path.read_bytes()).hexdigest() == before_sha256
    node.createDigitalAsset.assert_not_called()


def test_save_node_as_hda_allows_explicit_in_place_overwrite(tmp_path: Path) -> None:
    mod = _load_script("save_node_as_hda.py")
    hda_path = tmp_path / "solar.hda"
    hda_path.write_bytes(b"existing-library")
    definition = MagicMock()
    hda_node = MagicMock()
    hda_node.type.return_value.definition.return_value = definition
    node = MagicMock()
    node.parmTuples.return_value = []
    node.createDigitalAsset.return_value = hda_node
    mock_hou = MagicMock()
    mock_hou.node.return_value = node

    with patch.dict(sys.modules, {"hou": mock_hou}):
        result = mod.save_node_as_hda(
            "/obj/solar_asset",
            str(hda_path),
            "studio::solar",
            overwrite=True,
        )

    assert result["success"] is True
    assert result["context"]["overwritten"] is True
    node.createDigitalAsset.assert_called_once()


def test_update_hda_definition_saves_unlocked_contents_bumps_version_and_locks() -> None:
    mod = _load_script("update_hda_definition.py")
    definition = MagicMock()
    definition.version.return_value = "1.1.0"
    definition.libraryFilePath.return_value = "/assets/solar.hda"
    definition.nodeTypeName.return_value = "studio::solar"
    node_type = MagicMock()
    node_type.definition.return_value = definition
    node = MagicMock()
    node.path.return_value = "/obj/solar1"
    node.type.return_value = node_type
    node.matchesCurrentDefinition.side_effect = [False, True]
    mock_hou = MagicMock()
    mock_hou.node.return_value = node

    with patch.dict(sys.modules, {"hou": mock_hou}):
        result = mod.update_hda_definition("/obj/solar1", "1.2.0")

    assert result["success"] is True
    assert result["context"] == {
        "node_path": "/obj/solar1",
        "node_type_name": "studio::solar",
        "library_path": "/assets/solar.hda",
        "old_version": "1.1.0",
        "version": "1.2.0",
        "contents_updated": True,
        "matched_current_definition": True,
    }
    definition.updateFromNode.assert_called_once_with(node)
    definition.setVersion.assert_called_once_with("1.2.0")
    node.matchCurrentDefinition.assert_called_once_with()


def test_sync_hda_instance_matches_definition_and_runs_version_handler() -> None:
    mod = _load_script("sync_hda_instance.py")
    definition = MagicMock()
    definition.version.return_value = "1.2.0"
    definition.libraryFilePath.return_value = "/assets/solar.hda"
    definition.nodeTypeName.return_value = "studio::solar"
    node_type = MagicMock()
    node_type.definition.return_value = definition
    node = MagicMock()
    node.path.return_value = "/obj/solar1"
    node.type.return_value = node_type
    node.isDelayedDefinition.return_value = True
    node.matchesCurrentDefinition.side_effect = [False, True]
    mock_hou = MagicMock()
    mock_hou.node.return_value = node

    with patch.dict(sys.modules, {"hou": mock_hou}):
        result = mod.sync_hda_instance("/obj/solar1", "1.1.0")

    assert result["success"] is True
    assert result["context"] == {
        "node_path": "/obj/solar1",
        "node_type_name": "studio::solar",
        "library_path": "/assets/solar.hda",
        "from_version": "1.1.0",
        "version": "1.2.0",
        "delayed_definition_synced": True,
        "matched_current_definition": True,
    }
    node.syncDelayedDefinition.assert_called_once_with()
    node.matchCurrentDefinition.assert_called_once_with()
    node.syncNodeVersionIfNeeded.assert_called_once_with("1.1.0")


class _OperationFailed(Exception):
    """Stands in for hou.OperationFailed."""


class _FakeCategory:
    def __init__(self, name: str) -> None:
        self._name = name

    def name(self) -> str:
        return self._name


class _FakeDefinition:
    """HDADefinition double that follows the SideFX documentation.

    ``nodeTypeName()`` raises hou.OperationFailed until the asset is installed;
    ``nodeTypeCategory()`` and ``isInstalled()`` work either way.
    """

    def __init__(self, type_name, version, library, *, category="Sop", installed=True, preferred=False) -> None:
        self._type_name = type_name
        self._version = version
        self._library = library
        self._category = category
        self.installed = installed
        self._preferred = preferred

    def nodeTypeName(self) -> str:
        if not self.installed:
            raise _OperationFailed("the digital asset is not installed")
        return self._type_name

    def nodeTypeCategory(self) -> _FakeCategory:
        return _FakeCategory(self._category)

    def isInstalled(self) -> bool:
        return self.installed

    def version(self) -> str:
        return self._version

    def libraryFilePath(self) -> str:
        return self._library

    def isPreferred(self) -> bool:
        return self._preferred


class _FakeHdaSession:
    """A ``hou`` double with one HDA instance (/obj/solar1) and HDA libraries on disk."""

    def __init__(self, current: _FakeDefinition, *, matches_current: bool = True, category: str = "Sop") -> None:
        self.calls = []
        self.loaded = []
        self.libraries = {}
        self.unreadable = {}
        self.category = category
        self.type_name = current._type_name
        self.current = {(category, self.type_name): current}
        self.matches_current = matches_current
        self.ignore_force = False

    def add_library(self, path: str, *definitions: _FakeDefinition, loaded: bool = False) -> None:
        self.libraries[path] = list(definitions)
        if loaded:
            self.loaded.append(path)

    def changed_session(self) -> list:
        return [call for call in self.calls if call[0] in ("reloadFile", "installFile")]

    def hou(self) -> SimpleNamespace:
        session = self
        node_type = SimpleNamespace(
            name=lambda: session.type_name,
            category=lambda: _FakeCategory(session.category),
            definition=lambda: session.current.get((session.category, session.type_name)),
        )

        def match_current() -> None:
            session.calls.append(("matchCurrentDefinition",))
            session.matches_current = True

        node = SimpleNamespace(
            path=lambda: "/obj/solar1",
            type=lambda: node_type,
            isDelayedDefinition=lambda: False,
            syncDelayedDefinition=lambda: None,
            matchesCurrentDefinition=lambda: session.matches_current,
            matchCurrentDefinition=match_current,
            syncNodeVersionIfNeeded=lambda version: session.calls.append(("syncNodeVersionIfNeeded", version)),
        )

        def definitions_in_file(path):
            session.calls.append(("definitionsInFile", path))
            if path in session.unreadable:
                raise session.unreadable[path]
            return tuple(session.libraries.get(path, ()))

        def install_file(path, force_use_assets=False):
            session.calls.append(("installFile", path, force_use_assets))
            if path not in session.loaded:
                session.loaded.append(path)
            for definition in session.libraries.get(path, ()):
                definition.installed = True
                if force_use_assets and not session.ignore_force:
                    session.current[(definition._category, definition.nodeTypeName())] = definition

        def node_type_lookup(category, name):
            definition = session.current.get((category.name(), name))
            return SimpleNamespace(definition=lambda: definition) if definition is not None else None

        return SimpleNamespace(
            node=lambda path: node if path == "/obj/solar1" else None,
            nodeType=node_type_lookup,
            hda=SimpleNamespace(
                loadedFiles=lambda: tuple(session.loaded),
                definitionsInFile=definitions_in_file,
                reloadFile=lambda path: session.calls.append(("reloadFile", path)),
                installFile=install_file,
            ),
        )


def _hda_file(tmp_path: Path, name: str = "solar.hda") -> str:
    library = tmp_path / name
    library.write_text("dummy", encoding="utf-8")
    return str(library)


def _run_sync(session: _FakeHdaSession, library: str, **kwargs) -> dict:
    mod = _load_script("sync_hda_instance.py")
    with patch.dict(sys.modules, {"hou": session.hou()}):
        return mod.sync_hda_instance("/obj/solar1", "1.0", hda_file=library, **kwargs)


def test_sync_hda_instance_forces_an_already_loaded_library_current(tmp_path: Path) -> None:
    library = _hda_file(tmp_path)
    session = _FakeHdaSession(_FakeDefinition("studio::solar", "1.0", "/assets/old.hda"))
    session.add_library(
        library,
        _FakeDefinition("studio::solar", "2.0", library),
        _FakeDefinition("studio::helper", "3.0", library),
        loaded=True,
    )

    result = _run_sync(session, library)

    assert result["success"] is True, result
    assert result["context"]["version"] == "2.0"
    assert result["context"]["target_version"] == "2.0"
    # Reload picks up edits saved outside the session; the forced install then
    # makes the library current, every definition in it included.
    assert session.changed_session() == [("reloadFile", library), ("installFile", library, True)]
    assert session.current[("Sop", "studio::helper")].version() == "3.0"
    assert ("syncNodeVersionIfNeeded", "1.0") in session.calls


def test_sync_hda_instance_installs_a_library_that_is_not_loaded(tmp_path: Path) -> None:
    library = _hda_file(tmp_path)
    session = _FakeHdaSession(_FakeDefinition("studio::solar", "1.0", "/assets/old.hda"))
    session.add_library(library, _FakeDefinition("studio::solar", "2.0", library, installed=False))

    result = _run_sync(session, library)

    assert result["success"] is True, result
    assert result["context"]["target_version"] == "2.0"
    assert session.changed_session() == [("installFile", library, True)]


def test_sync_hda_instance_rejects_an_unreadable_library_without_installing(tmp_path: Path) -> None:
    library = _hda_file(tmp_path)
    session = _FakeHdaSession(_FakeDefinition("studio::solar", "1.0", "/assets/old.hda"))
    session.unreadable[library] = _OperationFailed("not a valid hda file")

    result = _run_sync(session, library)

    assert result["success"] is False
    detail = skill_error_detail(result)
    assert "not a valid hda file" in detail
    assert detail.endswith("Nothing was installed.")
    assert session.changed_session() == []
    assert ("syncNodeVersionIfNeeded", "1.0") not in session.calls


def test_sync_hda_instance_rejects_a_loaded_library_without_the_node_type_before_installing(tmp_path: Path) -> None:
    library = _hda_file(tmp_path)
    session = _FakeHdaSession(_FakeDefinition("studio::solar", "1.0", "/assets/old.hda"))
    session.add_library(library, _FakeDefinition("studio::other", "9.9", library), loaded=True)

    result = _run_sync(session, library)

    assert result["success"] is False
    detail = skill_error_detail(result)
    assert "studio::solar" in detail and "solar.hda" in detail
    assert "Nothing was installed, but the library was reloaded from disk." in detail
    # Reloaded first, so the check sees what is on disk, but never installed.
    assert session.changed_session() == [("reloadFile", library)]
    assert ("syncNodeVersionIfNeeded", "1.0") not in session.calls


def test_sync_hda_instance_checks_a_loaded_library_after_reloading_it(tmp_path: Path) -> None:
    library = _hda_file(tmp_path)
    session = _FakeHdaSession(_FakeDefinition("studio::solar", "1.0", "/assets/old.hda"))
    session.add_library(library, _FakeDefinition("studio::other", "1.0", library), loaded=True)
    hou = session.hou()
    reload_file = hou.hda.reloadFile

    def reload_with_new_definition(path):
        # Another session saved the node type into the file on disk.
        reload_file(path)
        session.libraries[path].append(_FakeDefinition("studio::solar", "2.0", path))

    hou.hda.reloadFile = reload_with_new_definition
    mod = _load_script("sync_hda_instance.py")
    with patch.dict(sys.modules, {"hou": hou}):
        result = mod.sync_hda_instance("/obj/solar1", "1.0", hda_file=library)

    assert result["success"] is True, result
    assert result["context"]["target_version"] == "2.0"
    assert session.changed_session() == [("reloadFile", library), ("installFile", library, True)]


def test_sync_hda_instance_ignores_definitions_the_install_left_uninstalled(tmp_path: Path) -> None:
    library = _hda_file(tmp_path)
    session = _FakeHdaSession(_FakeDefinition("studio::solar", "1.0", "/assets/old.hda"))
    leftover = _FakeDefinition("studio::other", "1.0", library, installed=False)
    session.add_library(library, _FakeDefinition("studio::solar", "2.0", library, installed=False), leftover)
    hou = session.hou()
    install_file = hou.hda.installFile

    def install_but_leave_one(path, force_use_assets=False):
        install_file(path, force_use_assets=force_use_assets)
        leftover.installed = False

    hou.hda.installFile = install_but_leave_one
    mod = _load_script("sync_hda_instance.py")
    with patch.dict(sys.modules, {"hou": hou}):
        result = mod.sync_hda_instance("/obj/solar1", "1.0", hda_file=library)

    assert result["success"] is True, result
    assert result["context"]["target_version"] == "2.0"


def test_sync_hda_instance_rejects_a_library_of_another_category_before_installing(tmp_path: Path) -> None:
    library = _hda_file(tmp_path)
    session = _FakeHdaSession(_FakeDefinition("studio::solar", "1.0", "/assets/old.hda"))
    # Same type name, but an Object asset; the instance is a SOP.
    session.add_library(library, _FakeDefinition("studio::solar", "9.0", library, category="Object", installed=False))

    result = _run_sync(session, library)

    assert result["success"] is False
    assert "Nothing was installed" in skill_error_detail(result)
    assert session.changed_session() == []
    assert ("Object", "studio::solar") not in session.current


def test_sync_hda_instance_reports_an_installed_wrong_library_it_cannot_undo(tmp_path: Path) -> None:
    library = _hda_file(tmp_path)
    session = _FakeHdaSession(_FakeDefinition("studio::solar", "1.0", "/assets/old.hda"))
    # Not installed, so its node type name is only readable after the install.
    session.add_library(library, _FakeDefinition("studio::other", "9.0", library, installed=False))

    result = _run_sync(session, library)

    assert result["success"] is False
    detail = skill_error_detail(result)
    assert "studio::solar" in detail
    assert "stays installed" in detail and "current" in detail
    assert session.changed_session() == [("installFile", library, True)]
    assert ("syncNodeVersionIfNeeded", "1.0") not in session.calls


def test_sync_hda_instance_does_not_claim_an_install_that_installed_nothing(tmp_path: Path) -> None:
    library = _hda_file(tmp_path)
    session = _FakeHdaSession(_FakeDefinition("studio::solar", "1.0", "/assets/old.hda"))
    session.add_library(library, _FakeDefinition("studio::solar", "2.0", library, installed=False))
    hou = session.hou()
    hou.hda.installFile = lambda path, force_use_assets=False: session.calls.append(
        ("installFile", path, force_use_assets)
    )
    mod = _load_script("sync_hda_instance.py")
    with patch.dict(sys.modules, {"hou": hou}):
        result = mod.sync_hda_instance("/obj/solar1", "1.0", hda_file=library)

    assert result["success"] is False
    detail = skill_error_detail(result)
    assert "stays installed" not in detail
    assert "No definition from the library was installed." in detail
    assert session.changed_session() == [("installFile", library, True)]


def test_sync_hda_instance_fails_when_the_target_version_is_not_reached(tmp_path: Path) -> None:
    library = _hda_file(tmp_path)
    session = _FakeHdaSession(_FakeDefinition("studio::solar", "1.0", "/assets/old.hda"), matches_current=True)
    session.add_library(library, _FakeDefinition("studio::solar", "2.0", library), loaded=True)
    # The install does not take effect, while the instance does match the
    # definition that stays current: only the version check can catch this.
    session.ignore_force = True

    result = _run_sync(session, library)

    assert result["success"] is False
    context = result["context"]
    assert context["target_version"] == "2.0"
    assert context["version"] == "1.0"
    assert context["matched_current_definition"] is True
    detail = skill_error_detail(result)
    assert "2.0" in detail and "1.0" in detail
    assert "stays installed" in detail


def test_sync_hda_instance_fails_when_the_instance_does_not_match_the_target(tmp_path: Path) -> None:
    library = _hda_file(tmp_path)
    # The node type resolves to the target version, but the instance is left on
    # another definition because matching was turned off.
    session = _FakeHdaSession(_FakeDefinition("studio::solar", "1.0", "/assets/old.hda"), matches_current=False)
    session.add_library(library, _FakeDefinition("studio::solar", "2.0", library), loaded=True)

    result = _run_sync(session, library, match_current=False)

    assert result["success"] is False
    assert result["context"]["version"] == "2.0"
    assert result["context"]["matched_current_definition"] is False
    assert "matches the current definition: False" in skill_error_detail(result)
    assert ("matchCurrentDefinition",) not in session.calls


def test_sync_hda_instance_without_a_library_skips_promotion_and_target() -> None:
    mod = _load_script("sync_hda_instance.py")
    definition = MagicMock()
    definition.version.return_value = "1.2.0"
    definition.libraryFilePath.return_value = "/assets/solar.hda"
    definition.nodeTypeName.return_value = "studio::solar"
    node = MagicMock()
    node.path.return_value = "/obj/solar1"
    node.type.return_value.name.return_value = "studio::solar"
    node.type.return_value.definition.return_value = definition
    node.isDelayedDefinition.return_value = False
    node.matchesCurrentDefinition.return_value = True
    mock_hou = MagicMock()
    mock_hou.node.return_value = node

    with patch.dict(sys.modules, {"hou": mock_hou}):
        result = mod.sync_hda_instance("/obj/solar1", "1.1.0")

    assert result["success"] is True
    assert "target_version" not in result["context"]
    mock_hou.hda.installFile.assert_not_called()
    mock_hou.hda.reloadFile.assert_not_called()


def test_sync_hda_instance_reports_the_version_read_after_the_sync() -> None:
    mod = _load_script("sync_hda_instance.py")
    before = MagicMock()
    before.version.return_value = "1.0"
    before.libraryFilePath.return_value = "/assets/solar.hda"
    before.nodeTypeName.return_value = "studio::solar"
    after = MagicMock()
    after.version.return_value = "2.0"
    after.libraryFilePath.return_value = "/assets/solar.hda"
    after.nodeTypeName.return_value = "studio::solar"
    node_type = MagicMock()
    node_type.name.return_value = "studio::solar"
    node_type.definition.side_effect = [before, after]
    node = MagicMock()
    node.path.return_value = "/obj/solar1"
    node.type.return_value = node_type
    node.isDelayedDefinition.return_value = False
    node.matchesCurrentDefinition.side_effect = [False, True]
    mock_hou = MagicMock()
    mock_hou.node.return_value = node

    with patch.dict(sys.modules, {"hou": mock_hou}):
        result = mod.sync_hda_instance("/obj/solar1", "1.0")

    assert result["success"] is True
    assert result["context"]["version"] == "2.0"


def test_library_definition_version_prefers_the_current_definition_from_that_library(tmp_path: Path) -> None:
    mod = _load_script("sync_hda_instance.py")
    library = _hda_file(tmp_path)
    session = _FakeHdaSession(_FakeDefinition("studio::solar", "1.0", library))
    session.add_library(
        library,
        _FakeDefinition("studio::solar", "1.0", library),
        _FakeDefinition("studio::solar", "2.0", library),
    )

    assert mod._library_definition_version(session.hou(), library, "studio::solar", _FakeCategory("Sop")) == "1.0"


def test_library_definition_version_falls_back_to_the_highest_version(tmp_path: Path) -> None:
    mod = _load_script("sync_hda_instance.py")
    library = _hda_file(tmp_path)
    session = _FakeHdaSession(_FakeDefinition("studio::solar", "1.0", "/assets/old.hda"))
    session.add_library(
        library,
        _FakeDefinition("studio::solar", "1.9", library),
        _FakeDefinition("studio::solar", "1.10", library),
    )

    assert mod._library_definition_version(session.hou(), library, "studio::solar", _FakeCategory("Sop")) == "1.10"


def test_library_definition_version_ignores_the_same_name_in_another_category(tmp_path: Path) -> None:
    mod = _load_script("sync_hda_instance.py")
    library = _hda_file(tmp_path)
    session = _FakeHdaSession(_FakeDefinition("studio::solar", "1.0", "/assets/old.hda"))
    session.add_library(
        library,
        _FakeDefinition("studio::solar", "9.0", library, category="Object", preferred=True),
        _FakeDefinition("studio::solar", "2.0", library),
    )

    assert mod._library_definition_version(session.hou(), library, "studio::solar", _FakeCategory("Sop")) == "2.0"


def test_library_definition_version_raises_when_the_node_type_is_absent(tmp_path: Path) -> None:
    mod = _load_script("sync_hda_instance.py")
    library = _hda_file(tmp_path)
    session = _FakeHdaSession(_FakeDefinition("studio::solar", "1.0", "/assets/old.hda"))
    session.add_library(library, _FakeDefinition("studio::other", "1.0", library))

    with pytest.raises(mod._MissingLibraryDefinition):
        mod._library_definition_version(session.hou(), library, "studio::solar", _FakeCategory("Sop"))


def test_library_definition_version_raises_when_the_library_cannot_be_read(tmp_path: Path) -> None:
    mod = _load_script("sync_hda_instance.py")
    library = _hda_file(tmp_path)
    session = _FakeHdaSession(_FakeDefinition("studio::solar", "1.0", "/assets/old.hda"))
    session.unreadable[library] = _OperationFailed("corrupt library")

    with pytest.raises(mod._UnreadableLibrary):
        mod._library_definition_version(session.hou(), library, "studio::solar", _FakeCategory("Sop"))


def test_version_key_orders_dotted_versions_numerically() -> None:
    mod = _load_script("sync_hda_instance.py")
    assert mod._version_key("1.10") > mod._version_key("1.9")
    assert mod._version_key("2.0") > mod._version_key("1.9.9")
    assert mod._version_key("1.0.0") > mod._version_key("1.0")
