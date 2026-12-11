"""Kept for one release: import a GLB or FBX through unreal_assets__import_asset's standard request.

The arguments are the same as before; the model goes into /Game/Meshy/<name>
(a number added when that folder already holds assets) and is placed with its
base at ``location``. The result keeps the fields this tool returned before
(``folder``, ``imported_assets``, ``pbr``, ``meshes``, ``actor``, ``unsaved``)
next to the standard ones.
"""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any, Dict, List, Optional

from _meshy import MODEL_EXTENSIONS, MODEL_ROOT, actor_info, find_actor, mesh_info, unsaved_packages
from meshy_dcc_core.skill import skill_entry, skill_error

from meshy_dcc_unreal._model_files import remote
from meshy_dcc_unreal.scene_import import FORMATS, import_to_scene

TEXTURE_EXTENSIONS = (".png", ".jpg", ".jpeg", ".tga")
# A Meshy "FBX with textures" download: <stem>.fbx next to <stem>.png and <stem>_<map>.png.
MESHY_SUFFIXES = {"base_color": "", "normal": "_normal", "metallic": "_metallic", "roughness": "_roughness"}


def _file_name(path: Any) -> str:
    """The last name of *path*, quoted, for a message: never the folders it is in."""
    return repr(re.sub(r"[\x00-\x1f\x7f]", "", re.split(r"[\\/]", str(path))[-1])[:200])


def local_file(path: Any) -> bool:
    """Whether *path* is an existing local file given by an absolute path.

    Decided before anything opens it: on Windows, opening a network path (or a
    link to one) already authenticates to the remote host.
    """
    if not isinstance(path, str) or not path or "\x00" in path or not os.path.isabs(path):
        return False
    return not remote(Path(path)) and os.path.isfile(path)


def meshy_texture_set(source_path: str) -> Dict[str, str]:
    stem = os.path.splitext(source_path)[0]
    return {key: f"{stem}{suffix}.png" for key, suffix in MESHY_SUFFIXES.items() if local_file(f"{stem}{suffix}.png")}


@skill_entry
def import_model(
    source_path: str = "",
    name: str = "",
    textures: Optional[Dict[str, str]] = None,
    place: bool = True,
    location: Optional[List[float]] = None,
    **kwargs,
) -> dict:
    if not local_file(source_path):
        return skill_error(
            "source_path must be an existing local file given by an absolute path",
            f"Not a file: {_file_name(source_path)}",
        )
    extension = os.path.splitext(source_path)[1].lower()
    if extension not in MODEL_EXTENSIONS:
        return skill_error(f"Unsupported model format {extension!r}", "Import a .glb, .gltf or .fbx file")
    texture_files = dict(textures or {})
    unknown = sorted(set(texture_files) - set(MESHY_SUFFIXES))
    if unknown:
        return skill_error(f"Unknown texture roles {unknown}", f"Use {', '.join(MESHY_SUFFIXES)}")
    for role, path in texture_files.items():
        if not local_file(path) or not path.lower().endswith(TEXTURE_EXTENSIONS):
            return skill_error(f"textures.{role} must be an existing absolute image", f"Not usable: {_file_name(path)}")
    if not texture_files and extension == ".fbx":
        texture_files = meshy_texture_set(source_path)
    label = name or os.path.splitext(os.path.basename(source_path))[0]
    request: Dict[str, Any] = {
        "descriptor": {
            "asset_id": label,
            "variants": [{"local_path": source_path, "format": FORMATS[extension], "preferred": True}],
            "extra": {"display_name": label, "textures": texture_files},
        },
        "material_mode": "as_authored",
        "extra": {"content_root": MODEL_ROOT, "place": bool(place)},
    }
    if location is not None:
        request["placement"] = {"translate": list(location)}
    return _with_older_fields(import_to_scene(request), texture_files)


def _with_older_fields(result: Dict[str, Any], textures: Dict[str, str]) -> Dict[str, Any]:
    """Add the fields this tool returned before, read back from the editor; a failed read adds none."""
    context = result.get("context")
    if not result.get("success") or not isinstance(context, dict):
        return result
    extra = context.get("extra") or {}
    try:
        import unreal  # noqa: PLC0415 - only inside the editor

        library = unreal.EditorAssetLibrary
        meshes = [mesh for mesh in map(library.load_asset, extra.get("meshes") or []) if mesh is not None]
        older: Dict[str, Any] = {
            "folder": extra.get("folder"),
            "imported_assets": list(extra.get("assets") or []),
            "pbr": {"material": extra["material"], "textures": textures} if extra.get("material") else None,
            "meshes": [mesh_info(unreal, mesh) for mesh in meshes],
            "unsaved": unsaved_packages(unreal),
        }
        actors = extra.get("actors") or []
        actor = find_actor(unreal, actors[0]["label"]) if actors else None
        if actor is not None:
            older["actor"] = actor_info(unreal, actor)
    except Exception:  # noqa: BLE001 - the import itself succeeded
        return result
    context.update(older)
    return result
