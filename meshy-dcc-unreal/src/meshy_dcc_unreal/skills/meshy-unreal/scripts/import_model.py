"""Kept for one release: import a GLB or FBX through unreal_assets__import_asset's standard request.

The arguments are the same as before; the model goes into /Game/Meshy/<name>
(a number added when that folder already holds assets) and is placed with its
base at ``location``.
"""

from __future__ import annotations

import os
from typing import Any, Dict, List, Optional

from _meshy import MODEL_EXTENSIONS, MODEL_ROOT
from meshy_dcc_core.skill import skill_entry, skill_error

from meshy_dcc_unreal.scene_import import FORMATS, import_to_scene

TEXTURE_EXTENSIONS = (".png", ".jpg", ".jpeg", ".tga")
# A Meshy "FBX with textures" download: <stem>.fbx next to <stem>.png and <stem>_<map>.png.
MESHY_SUFFIXES = {"base_color": "", "normal": "_normal", "metallic": "_metallic", "roughness": "_roughness"}


def meshy_texture_set(source_path: str) -> Dict[str, str]:
    stem = os.path.splitext(source_path)[0]
    return {key: f"{stem}{suffix}.png" for key, suffix in MESHY_SUFFIXES.items() if os.path.isfile(f"{stem}{suffix}.png")}


@skill_entry
def import_model(
    source_path: str = "",
    name: str = "",
    textures: Optional[Dict[str, str]] = None,
    place: bool = True,
    location: Optional[List[float]] = None,
    **kwargs,
) -> dict:
    if not os.path.isabs(source_path) or not os.path.isfile(source_path):
        return skill_error("source_path must be an existing absolute file", f"Not a file: {source_path!r}")
    extension = os.path.splitext(source_path)[1].lower()
    if extension not in MODEL_EXTENSIONS:
        return skill_error(f"Unsupported model format {extension!r}", "Import a .glb, .gltf or .fbx file")
    texture_files = dict(textures or {})
    unknown = sorted(set(texture_files) - set(MESHY_SUFFIXES))
    if unknown:
        return skill_error(f"Unknown texture roles {unknown}", f"Use {', '.join(MESHY_SUFFIXES)}")
    for role, path in texture_files.items():
        if not os.path.isabs(path) or not os.path.isfile(path) or not path.lower().endswith(TEXTURE_EXTENSIONS):
            return skill_error(f"textures.{role} must be an existing absolute image", f"Not usable: {path!r}")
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
    return import_to_scene(request)
