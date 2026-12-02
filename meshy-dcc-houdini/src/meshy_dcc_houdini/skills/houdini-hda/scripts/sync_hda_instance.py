"""Synchronize an HDA instance with a loaded definition and version handler."""

from __future__ import annotations

import os
from typing import Optional

from _hda_common import validate_hda_path  # noqa: E402
from meshy_dcc_core.skill import skill_entry, skill_error, skill_exception, skill_success

_LEFT_CURRENT = "The library stays installed and its definitions stay current; this call does not undo that."


class _LibraryProblem(Exception):
    """The requested library cannot be used for the node type."""


class _UnreadableLibrary(_LibraryProblem):
    """The library or one of its definitions could not be read."""


class _MissingLibraryDefinition(_LibraryProblem):
    """The requested library has no definition for the node type."""


def _same_library(a: str, b: str) -> bool:
    """Compare two HDA library paths ignoring case and separators where the OS does."""
    return os.path.normcase(os.path.abspath(a)) == os.path.normcase(os.path.abspath(b))


def _version_key(version: str) -> list:
    """Return a sort key for a dotted HDA version string."""
    key = []
    for token in str(version).split("."):
        try:
            key.append((1, int(token), ""))
        except ValueError:
            key.append((0, 0, token))
    return key


def _read_library(hou, file_path: str) -> tuple:
    try:
        return tuple(hou.hda.definitionsInFile(file_path))
    except Exception as exc:  # noqa: BLE001 - reported to the caller, never skipped
        raise _UnreadableLibrary("could not read HDA library {!r}: {}".format(file_path, exc)) from exc


def _missing(file_path: str, category_name: str, node_type_name: str) -> _MissingLibraryDefinition:
    return _MissingLibraryDefinition(
        "library {!r} has no {} definition for node type {!r}".format(file_path, category_name, node_type_name)
    )


def _check_library_before_install(hou, file_path: str, node_type_name: str, category_name: str) -> None:
    """Reject a library that cannot provide the node type without installing it.

    SideFX documents ``HDADefinition.nodeTypeCategory()`` as safe on a definition
    that is not installed, while ``nodeTypeName()`` raises hou.OperationFailed
    for one. The category is always checked; the name only when every candidate
    is already installed. Anything else is checked after the install.
    """
    try:
        candidates = [d for d in _read_library(hou, file_path) if d.nodeTypeCategory().name() == category_name]
        if candidates and all(d.isInstalled() for d in candidates):
            candidates = [d for d in candidates if d.nodeTypeName() == node_type_name]
    except _LibraryProblem:
        raise
    except Exception as exc:  # noqa: BLE001 - reported to the caller, never skipped
        raise _UnreadableLibrary("could not read HDA library {!r}: {}".format(file_path, exc)) from exc
    if not candidates:
        raise _missing(file_path, category_name, node_type_name)


def _library_definitions(hou, file_path: str, node_type_name: str, category_name: str) -> list:
    """Return the installed definitions *file_path* has for the node type.

    ``nodeTypeName()`` is only called on installed definitions; one the install
    left uninstalled cannot be the definition the instance binds to.
    """
    try:
        definitions = [
            d
            for d in _read_library(hou, file_path)
            if d.nodeTypeCategory().name() == category_name and d.isInstalled() and d.nodeTypeName() == node_type_name
        ]
    except _LibraryProblem:
        raise
    except Exception as exc:  # noqa: BLE001 - reported to the caller, never skipped
        raise _UnreadableLibrary("could not read HDA library {!r}: {}".format(file_path, exc)) from exc
    if not definitions:
        raise _missing(file_path, category_name, node_type_name)
    return definitions


def _library_definition_version(hou, file_path: str, node_type_name: str, node_category) -> str:
    """Return the version an installed *file_path* provides for the node type.

    A library usually holds one definition per operator but may hold several
    versions. Prefer the definition Houdini currently resolves the operator to
    when it comes from this library (after the forced install, that is the one
    ``matchCurrentDefinition`` binds to), then the preferred definition, then the
    highest version. Raises :class:`_LibraryProblem` subclasses.
    """
    definitions = _library_definitions(hou, file_path, node_type_name, node_category.name())
    if len(definitions) == 1:
        return definitions[0].version()

    try:
        current_type = hou.nodeType(node_category, node_type_name)
        current_definition = current_type.definition() if current_type is not None else None
    except Exception:  # noqa: BLE001
        current_definition = None
    if current_definition is not None:
        try:
            if _same_library(str(current_definition.libraryFilePath()), file_path):
                return current_definition.version()
        except Exception:  # noqa: BLE001
            pass
    for definition in definitions:
        try:
            if definition.isPreferred():
                return definition.version()
        except Exception:  # noqa: BLE001
            continue
    return max(definitions, key=lambda d: _version_key(d.version())).version()


def _installed_definition_count(hou, file_path: str) -> Optional[int]:
    """Return how many of the library's definitions are installed, or None if unknown."""
    try:
        return sum(1 for d in hou.hda.definitionsInFile(file_path) if d.isInstalled())
    except Exception:  # noqa: BLE001 - only used to word the error
        return None


def _library_error(exc: _LibraryProblem, note: str, **context) -> dict:
    message = (
        "Could not read the HDA library"
        if isinstance(exc, _UnreadableLibrary)
        else "HDA library does not define the node type"
    )
    detail = str(exc).rstrip(".") + "."
    if note:
        detail += " " + note
    return skill_error(message, detail, **context)


def sync_hda_instance(
    node_path: str,
    from_version: str,
    hda_file: Optional[str] = None,
    match_current: bool = True,
    sync_delayed: bool = True,
) -> dict:
    """Make an optional library current and run the HDA version synchronization hook."""
    try:
        import hou  # noqa: PLC0415
    except ImportError:
        return skill_error("Houdini not available", "hou could not be imported")

    try:
        if not isinstance(from_version, str) or not from_version.strip():
            raise ValueError("from_version must be a non-empty string")
        from_version = from_version.strip()
        path = validate_hda_path(hda_file, must_exist=True) if hda_file else None

        node = hou.node(node_path)
        if node is None:
            raise ValueError("Houdini node not found: {}".format(node_path))
        node_type = node.type()
        if node_type is None:
            raise ValueError("Houdini node has no node type: {}".format(node_path))
        node_type_name = node_type.name()

        target_version = None
        if path is not None:
            library_context = {
                "node_path": node.path(),
                "node_type_name": node_type_name,
                "library_path": str(path),
                "from_version": from_version,
            }
            normalized = os.path.normcase(os.path.abspath(str(path)))
            reloaded = normalized in {os.path.normcase(os.path.abspath(item)) for item in hou.hda.loadedFiles()}
            if reloaded:
                # Pick up changes saved to the file outside this session before
                # checking what it defines.
                hou.hda.reloadFile(str(path))
            try:
                # Check what can be checked before installing, so an unreadable
                # or wrong library is not installed.
                _check_library_before_install(hou, str(path), node_type_name, node_type.category().name())
            except _LibraryProblem as exc:
                note = (
                    "Nothing was installed, but the library was reloaded from disk."
                    if reloaded
                    else "Nothing was installed."
                )
                return _library_error(exc, note, **library_context)
            # Houdini makes the most recently installed definition current, not
            # the highest version, so installing or reloading a library that is
            # already loaded can leave another definition current.
            # force_use_assets=True makes every definition in this library current
            # so matchCurrentDefinition() below binds to them.
            hou.hda.installFile(str(path), force_use_assets=True)
            try:
                target_version = _library_definition_version(hou, str(path), node_type_name, node_type.category())
            except _LibraryProblem as exc:
                installed = _installed_definition_count(hou, str(path))
                if installed:
                    note = _LEFT_CURRENT
                elif installed == 0:
                    note = "No definition from the library was installed."
                else:
                    note = ""
                return _library_error(exc, note, **library_context)

        if node_type.definition() is None:
            raise ValueError("Node is not a Houdini Digital Asset: {}".format(node_path))

        delayed = bool(node.isDelayedDefinition())
        if sync_delayed and delayed:
            node.syncDelayedDefinition()
        if match_current and not node.matchesCurrentDefinition():
            node.matchCurrentDefinition()
        node.syncNodeVersionIfNeeded(from_version)

        definition = node.type().definition()
        version = definition.version() if definition is not None else None
        context = {
            "node_path": node.path(),
            "node_type_name": definition.nodeTypeName() if definition is not None else node_type_name,
            "library_path": definition.libraryFilePath() if definition is not None else "",
            "from_version": from_version,
            "version": version,
            "delayed_definition_synced": bool(sync_delayed and delayed),
            "matched_current_definition": node.matchesCurrentDefinition(),
        }
        if target_version is not None:
            context["target_version"] = target_version
            # Read the version back: an install that did not take effect, or an
            # instance left on another definition, is not a successful upgrade.
            if version != target_version or not context["matched_current_definition"]:
                return skill_error(
                    "HDA instance was not upgraded to the target version",
                    "target version {!r} was not reached (the node type resolves to version {!r}; "
                    "instance matches the current definition: {}). {}".format(
                        target_version, version, context["matched_current_definition"], _LEFT_CURRENT
                    ),
                    **context,
                )
        return skill_success("Synchronized HDA instance", **context)
    except Exception as exc:
        return skill_exception(exc, message="Failed to synchronize HDA instance")


@skill_entry
def main(**kwargs) -> dict:
    return sync_hda_instance(**kwargs)


if __name__ == "__main__":
    from meshy_dcc_core.skill import run_main

    run_main(main)
