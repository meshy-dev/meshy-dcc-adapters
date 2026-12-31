"""Import animation curves from a file and optionally apply them to an object."""

# Import future modules
from __future__ import annotations

# Import built-in modules
from typing import Optional

# Import local modules
from meshy_dcc_core.skill import skill_entry, skill_error, skill_exception, skill_success

from meshy_dcc_maya._long_path import LongPathError, is_file, refusal, short_fbx


def import_animation_curves(
    file_path: str,
    target_object: Optional[str] = None,
    merge: bool = True,
) -> dict:
    """Import animation curves from a file and optionally apply them to an object.

    Args:
        file_path: Path to the ``.ma`` / ``.mb`` / ``.anim`` file to import.
        target_object: Name of the object to re-target the curves onto.
            If ``None``, curves are imported as-is without re-targeting.
        merge: When ``True``, existing keys on the target are merged rather
            than replaced (``cmds.file(i=True, mergeNamespacesOnClash=True)``).

    Returns:
        ToolResult dict with ``context.file_path`` and
        ``context.target_object``.
    """
    try:
        import os  # noqa: PLC0415

        import maya.cmds as cmds  # noqa: PLC0415

        file_type = os.path.splitext(file_path)[1][1:].upper()
        too_long = refusal(file_path, file_type, file_path=file_path)
        if too_long:
            return too_long
        if not is_file(file_path, file_type):
            return skill_error(
                "File not found: {}".format(file_path),
                "Cannot import animation curves: path does not exist",
            )

        import_kwargs = {
            "i": True,
            "ignoreVersion": True,
            "mergeNamespacesOnClash": merge,
            "force": True,
            "prompt": False,
        }  # type: Dict

        try:
            with short_fbx(cmds, file_path, file_type) as source:
                cmds.file(source.path, **import_kwargs)
                problems = source.keep_textures()
        except LongPathError as exc:
            return skill_error(str(exc), "import_failed", file_path=file_path)

        if target_object and cmds.objExists(target_object):
            # Copy newly imported animCurves to target by name-matching
            # (best-effort; full re-targeting requires Maya's retarget API)
            imported_curves = cmds.ls(type="animCurve") or []
            for curve in imported_curves:
                connections = cmds.listConnections(curve, destination=True, plugs=True) or []
                for conn in connections:
                    attr = conn.split(".")[-1] if "." in conn else None
                    if attr and cmds.objExists("{}.{}".format(target_object, attr)):
                        try:
                            cmds.connectAttr(
                                "{}.output".format(curve),
                                "{}.{}".format(target_object, attr),
                                force=True,
                            )
                        except Exception:
                            pass

        return skill_success(
            "Imported animation curves from '{}'".format(file_path),
            file_path=file_path,
            target_object=target_object,
            merge=merge,
            **({"warnings": problems} if problems else {}),
            prompt="Use list_animation_curves to verify the imported curves.",
        )
    except ImportError:
        return skill_error("Maya not available", "maya.cmds could not be imported")
    except Exception as exc:
        return skill_exception(exc, message="Failed to import animation curves from '{}'".format(file_path))


@skill_entry
def main(**kwargs) -> dict:
    """Entry point; delegates to :func:`import_animation_curves`."""
    return import_animation_curves(**kwargs)


if __name__ == "__main__":
    from meshy_dcc_core.skill import run_main

    run_main(main)
