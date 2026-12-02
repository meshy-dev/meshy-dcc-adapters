"""Synchronize an HDA instance with a loaded definition and version handler."""

from __future__ import annotations

import os
from typing import Optional

from _hda_common import validate_hda_path  # noqa: E402
from meshy_dcc_core.skill import skill_entry, skill_error, skill_exception, skill_success


class _MissingLibraryDefinition(Exception):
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


def _library_definitions(hou, file_path: str, node_type_name: str) -> Optional[list]:
    """Return the definitions *file_path* has for *node_type_name*.

    Return ``None`` when the library cannot be read, so the caller skips the
    version check. Raise :class:`_MissingLibraryDefinition` when the library is
    readable but has no definition for *node_type_name*: the caller asked for
    this library, so that is an error, not something to skip.
    """
    try:
        definitions = [d for d in hou.hda.definitionsInFile(file_path) if d.nodeTypeName() == node_type_name]
    except Exception:  # noqa: BLE001 - an unreadable library must not mask the sync result
        return None
    if not definitions:
        raise _MissingLibraryDefinition(
            "library {!r} has no definition for node type {!r}".format(file_path, node_type_name)
        )
    return definitions


def _library_definition_version(hou, file_path: str, node_type_name: str, node_category) -> Optional[str]:
    """Return the version *file_path* provides for *node_type_name*.

    A library usually holds one definition per operator but may hold several
    versions. Prefer the definition Houdini currently resolves the operator to
    when it comes from this library (after the forced install, that is the one
    ``matchCurrentDefinition`` binds to), then the preferred definition, then the
    highest version. Returns ``None`` and raises like :func:`_library_definitions`.
    """
    definitions = _library_definitions(hou, file_path, node_type_name)
    if definitions is None:
        return None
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
            try:
                # Check before installing so a wrong library changes nothing.
                _library_definitions(hou, str(path), node_type_name)
                normalized = os.path.normcase(os.path.abspath(str(path)))
                if normalized in {os.path.normcase(os.path.abspath(item)) for item in hou.hda.loadedFiles()}:
                    # Pick up changes saved to the file outside this session.
                    hou.hda.reloadFile(str(path))
                # Houdini makes the most recently installed definition current,
                # not the highest version, so installing or reloading a library
                # that is already loaded can leave another definition current.
                # force_use_assets=True makes this library's definitions current
                # so matchCurrentDefinition() below binds to them.
                hou.hda.installFile(str(path), force_use_assets=True)
                target_version = _library_definition_version(hou, str(path), node_type_name, node_type.category())
            except _MissingLibraryDefinition as exc:
                return skill_error(
                    "HDA library does not define the node type",
                    str(exc),
                    node_path=node.path(),
                    node_type_name=node_type_name,
                    library_path=str(path),
                    from_version=from_version,
                )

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
                    "instance matches the current definition: {})".format(
                        target_version, version, context["matched_current_definition"]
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
