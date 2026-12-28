"""Import a model file into the open Unreal project and place it in the open level.

``unreal_assets__import_asset`` takes either the older flat arguments
(``source_path`` ...) or a standard scene import request (``descriptor`` with
file variants, ``material_mode``, ``placement``, ``extra`` ...). This module
handles the standard request:

- The model (GLB, glTF or FBX) and the files it reads beside it (a glTF's
  buffers and images, the images an FBX names and its ``.fbm`` folder) are
  copied into a private work folder first, and Unreal imports from there. Only
  local files are copied, never a file on a network share or behind a link
  that leaves the model's folder (see :mod:`meshy_dcc_unreal._model_files`).
  A glTF that refers outside its folder and an FBX that names a texture on a
  network share or another host are refused, as Unreal would open those paths;
  a model that cannot be read whole is refused as ``model_unreadable``.
- The assets go into a new Content Browser folder ``/Game/Imports/<name>``
  (with a number added when the folder already holds assets) and are saved, so
  the project keeps them after the original and the work folder are deleted.
- ``descriptor.extra.textures`` becomes one material on every slot: sRGB base
  colour and emission, a normal map with its green channel flipped (the maps
  are OpenGL style), linear metallic and roughness, or a packed
  metallic-roughness map read by channel (G roughness, B metallic).
- Each imported mesh is placed in the open level as one actor, named after the
  asset, through one undo transaction; the level is left unsaved.

Unreal never changes the project's frame rate or other settings on import.
"""

from __future__ import annotations

import dataclasses
import json
import logging
import os
import re
import shutil
import struct
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple
from urllib.parse import unquote

from meshy_dcc_core.asset_import import (
    AssetDescriptor,
    AssetFileVariant,
    AssetImportValidationError,
    ImportToSceneResult,
    ImportWarning,
    ImportWarningCode,
    MaterialMode,
    check_imported_animations,
)
from meshy_dcc_core.skill import skill_error, skill_success

from meshy_dcc_unreal._model_files import (
    TEXTURE_SUFFIXES,
    CopyPlan,
    ModelFileError,
    check_fbx,
    fbx_companions,
    fbx_damage,
    file_name,
    leads_out,
    listed_textures,
    missing_warnings,
    network_path,
    reason,
    reference,
    remote,
)

_log = logging.getLogger(__name__)

STANDARD_KEYS = ("descriptor", "material_mode", "placement", "target_collection", "skip_existing", "extra")
FORMATS = {".glb": "glb", ".gltf": "gltf", ".fbx": "fbx"}
CONTENT_ROOT = "/Game/Imports"
# The roles one material can wire; height is reported as unsupported.
MATERIAL_ROLES = ("base_color", "normal", "metallic", "roughness", "metallic_roughness", "emission")
_MAX_NAME = 64
_MAX_LABEL = 120
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")
_CONTROL_RUN = re.compile(r"[\x00-\x1f\x7f]+")
# Characters a Content Browser path or asset name cannot hold, and anything else that is not a word character.
_NOT_CONTENT = re.compile(r"[^\w]+", re.UNICODE)
_CONTENT_PATH = re.compile(r"/Game(?:/\w+)+", re.UNICODE)
_GLB_MAGIC = b"glTF"
_GLB_JSON = 0x4E4F534A
_MAX_GLTF_JSON_BYTES = 64 * 1024 * 1024
_MAX_GLB_CHUNKS = 1000
_MESH_CLASSES = ("StaticMesh", "SkeletalMesh")
# What Unreal replaces with an underscore in an asset name.
_NOT_ASSET = re.compile(r"""[\s"',/.:|&!~@#(){}\[\]=;^%$`\\*?<>]""")


class SceneImportError(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


# ── names ─────────────────────────────────────────────────────────────────────


def printable(value: Any) -> str:
    """Text without control characters, trimmed."""
    return _CONTROL.sub("", str(value or "")).strip()


def readable(text: str) -> str:
    """A message with each run of control characters as one space: a file name it quotes may hold any."""
    return _CONTROL_RUN.sub(" ", text).strip()


def content_name(text: str, fallback: str = "Model") -> str:
    """A Content Browser folder or asset name: word characters and underscores, starting with a letter."""
    name = _NOT_CONTENT.sub("_", printable(text)).strip("_")[:_MAX_NAME].strip("_")
    if not name:
        return fallback
    return name if name[0].isalpha() else f"M_{name}"


def actor_label(text: str) -> str:
    """An Outliner label: a slash would split the actor's Outliner folder."""
    return re.sub(r"[/\\]", "_", printable(text))[:_MAX_LABEL].strip() or "Model"


def unique(name: str, taken: Any, separator: str = "_") -> str:
    """*name*, or *name* with the first free number (from 2) when *taken* says it is used."""
    if not taken(name):
        return name
    number = 2
    while taken(f"{name}{separator}{number}"):
        number += 1
    return f"{name}{separator}{number}"


# ── the request ───────────────────────────────────────────────────────────────


def _warning(code: str, message: str) -> ImportWarning:
    return ImportWarning(code=code, message=message)


def readable_warnings(warnings: Sequence[ImportWarning]) -> List[ImportWarning]:
    """*warnings* without control characters (see :func:`readable`)."""
    return [dataclasses.replace(warning, message=readable(warning.message)) for warning in warnings]


def _exception_name(exc: BaseException) -> str:
    """The class name of *exc*; a lower-case one gets its module: struct.error is StructError."""
    kind = type(exc)
    if kind.__module__ in ("struct", "zlib", "socket") and kind.__name__.islower():
        return kind.__module__.capitalize() + kind.__name__.capitalize()
    return kind.__name__


def failed(
    message: str,
    code: str,
    warnings: Optional[List[ImportWarning]] = None,
    *,
    exc: Optional[Exception] = None,
    **context: Any,
) -> Dict[str, Any]:
    message = readable(message)
    result = ImportToSceneResult(success=False, warnings=readable_warnings(warnings or []), error_message=message)
    name = _exception_name(exc) if exc is not None else ""
    meta = {"dcc.error": {"type": name}} if re.fullmatch(r"[A-Z][A-Za-z0-9_]{1,47}", name) else None
    return skill_error(message, code, _meta=meta, **context, **result.to_dict())


def _importable(variant: AssetFileVariant) -> bool:
    suffix = Path(variant.local_path).suffix.lower()
    return suffix in FORMATS and variant.format.lower() in ("unknown", FORMATS[suffix])


def pick_variant(variants: Sequence[AssetFileVariant]) -> Optional[AssetFileVariant]:
    """The preferred importable variant, else the first importable one."""
    for variant in variants:
        if variant.preferred and _importable(variant):
            return variant
    return next((variant for variant in variants if _importable(variant)), None)


def model_file(variant: AssetFileVariant) -> Path:
    """The local model file a variant names; refuses anything else.

    A link is followed only to check where it leads: the files beside the model
    are looked for next to the path given.
    """
    text = variant.local_path
    given = Path(text)
    name = printable(given.name)
    if "\x00" in text or not given.is_absolute():
        raise SceneImportError("file_not_found", f"The model file does not exist: {name}")
    # Before any file system access: opening a network path authenticates to the remote host.
    if remote(given):
        raise SceneImportError("file_not_found", f"{name} is on a network share; copy it first")
    if not given.is_file():
        raise SceneImportError("file_not_found", f"The model file does not exist: {name}")
    real = Path(os.path.realpath(given))
    if network_path(str(real)):
        raise SceneImportError("file_not_found", f"{name} is on a network share; copy it first")
    if real.suffix.lower() != given.suffix.lower():
        raise SceneImportError(
            "unsupported_format", f"{name} leads to {printable(real.name)}, not a glb, gltf or fbx model"
        )
    return given


def _same_file(path: Any) -> str:
    """*path* as compared with a file name Unreal keeps: links followed, case folded where the OS folds it."""
    return os.path.normcase(os.path.realpath(path))


def copied_from(copies: Dict[Path, str]) -> Dict[str, str]:
    """{work copy -> the file it copies} keyed for :meth:`UnrealEditor.name_sources`."""
    return {_same_file(work): original for work, original in copies.items()}


def _single_keys(pairs: List[Tuple[str, Any]]) -> Dict[str, Any]:
    """A JSON object, refused when it gives a key twice: readers differ on which one counts."""
    document: Dict[str, Any] = {}
    for key, value in pairs:
        if key in document:
            raise ValueError(f"the key {key[:100]!r} is given twice")
        document[key] = value
    return document


def _glb_json(stream: Any) -> bytes:
    """The JSON chunk of a GLB; raises ValueError when the file is not a whole GLB."""
    header = stream.read(20)
    if len(header) < 20:
        raise ValueError("is too short for a GLB file")
    magic, version, length, size, kind = struct.unpack("<4sIIII", header)
    if magic != _GLB_MAGIC or version != 2 or kind != _GLB_JSON:
        raise ValueError("has no glTF 2.0 header")
    # The header gives the whole file's length: a shorter file was cut, and its binary chunk is not all there.
    if length < 20 + size or os.fstat(stream.fileno()).st_size < length:
        raise ValueError("is cut short")
    if size > _MAX_GLTF_JSON_BYTES:
        raise ValueError("has a JSON chunk larger than this connector reads")
    text = stream.read(size)
    if len(text) != size:
        raise ValueError("is cut short")
    # Each chunk after the JSON one ends inside that length too.
    at, chunks = 20 + size, 1
    while at + 8 <= length:
        chunks += 1
        stream.seek(at)
        head = stream.read(8)
        if len(head) < 8 or chunks > _MAX_GLB_CHUNKS:
            raise ValueError("is cut short")
        at += 8 + struct.unpack("<I", head[:4])[0]
        if at > length:
            raise ValueError("is cut short")
    # Fewer than 8 bytes left inside that length are a chunk header cut short.
    if at != length:
        raise ValueError("is cut short")
    return text


def _gltf_document(model: Path) -> Dict[str, Any]:
    """The JSON document of a GLB (its JSON chunk) or a glTF file; one that cannot be read whole is refused."""
    try:
        with model.open("rb") as stream:
            if model.suffix.lower() == ".gltf":
                text = stream.read(_MAX_GLTF_JSON_BYTES + 1)
                if len(text) > _MAX_GLTF_JSON_BYTES:
                    raise ValueError("is larger than this connector reads")
            else:
                text = _glb_json(stream)
    except OSError as exc:
        raise SceneImportError("model_unreadable", f"{model.name} could not be read ({reason(exc)})") from None
    except ValueError as exc:
        raise SceneImportError("model_unreadable", f"{model.name} {exc}") from None
    try:
        document = json.loads(text.decode("utf-8"), object_pairs_hook=_single_keys)
    except (UnicodeDecodeError, ValueError, RecursionError) as exc:
        raise SceneImportError("model_unreadable", f"{model.name} has no readable glTF JSON: {exc}") from None
    if not isinstance(document, dict):
        raise SceneImportError("model_unreadable", f"{model.name} has no glTF JSON document")
    return document


def gltf_companions(model: Path, plan: CopyPlan) -> Tuple[List[str], bool]:
    """Plan the buffers and images a GLB or glTF refers to beside it.

    Returns (the images left out, whether the file has images). Unreal reads
    them relative to the copy, so a reference that could lead out of the copy
    folder (or to a network share) refuses the whole import, and a buffer that
    cannot be copied too: the mesh would be broken.
    """
    document = _gltf_document(model)
    missing: List[str] = []
    for section, suffixes in (("buffers", None), ("images", TEXTURE_SUFFIXES)):
        items = document.get(section) or []
        if not isinstance(items, list):
            raise SceneImportError("model_unreadable", f"{model.name}: {section} is not a list")
        for item in items:
            uri = item.get("uri") if isinstance(item, dict) else None
            if uri is None:
                continue
            if not isinstance(uri, str):
                raise SceneImportError("model_unreadable", f"{model.name}: a {section} uri is not text")
            if uri.startswith("data:"):
                continue
            written = None if "\\" in uri else reference(unquote(uri))
            if written is None:
                raise SceneImportError(
                    "external_reference",
                    f"{model.name} refers to {uri[:200]!r}, outside its folder; "
                    "import a GLB that embeds its buffers and images",
                )
            if plan.add(model.parent / written, suffixes) is not None:
                continue
            if section == "buffers" and leads_out(model.parent, model.parent / written):
                raise SceneImportError(
                    "external_reference",
                    f"{model.name} reads {uri[:200]!r}, which leads outside its folder or to a network share; "
                    "import a GLB that embeds its buffers and images",
                )
            if section == "buffers":
                raise SceneImportError(
                    "file_not_found", f"{model.name} reads {uri[:200]!r}, which is not a local file beside it"
                )
            missing.append(written.name)
    return list(dict.fromkeys(missing)), bool(document.get("images"))


def check_fbx_paths(model: Path) -> None:
    """Refuse an FBX that gives a path on a network share or another host: Unreal would open it."""
    try:
        check_fbx(model)
    except ModelFileError as exc:
        reason = (
            "Unreal would open it, so nothing was imported"
            if exc.code == "external_reference"
            else "nothing was imported"
        )
        raise SceneImportError(exc.code, f"{exc}; {reason}") from None


def unapplied(arguments: Dict[str, Any], material_mode: str, placement: Dict[str, Any]) -> List[ImportWarning]:
    hints = {
        f"material_mode {material_mode}": (
            material_mode != MaterialMode.AS_AUTHORED,
            "Unreal keeps the materials the model file defines and applies no listed textures",
        ),
        "placement.parent_name": (
            bool(placement.get("parent_name")),
            "imported actors are placed at the level's root",
        ),
        "skip_existing": (
            bool(arguments.get("skip_existing")),
            "Unreal cannot tell whether the asset is already in the level",
        ),
    }
    return [
        _warning(ImportWarningCode.UNSUPPORTED_FEATURE, f"{name} was ignored: {reason}")
        for name, (given, reason) in hints.items()
        if given
    ]


def _vector(value: Any, name: str) -> Optional[Tuple[float, float, float]]:
    if value is None:
        return None
    if not isinstance(value, (list, tuple)) or len(value) != 3:
        raise SceneImportError("invalid_arguments", f"placement.{name} must be three numbers")
    try:
        numbers = tuple(float(item) for item in value)
    except (TypeError, ValueError):
        raise SceneImportError("invalid_arguments", f"placement.{name} must be three numbers") from None
    if any(number != number or number in (float("inf"), float("-inf")) for number in numbers):
        raise SceneImportError("invalid_arguments", f"placement.{name} must be finite")
    return numbers  # type: ignore[return-value]


def content_root(extra: Dict[str, Any]) -> str:
    root = extra.get("content_root", CONTENT_ROOT)
    if not isinstance(root, str) or not _CONTENT_PATH.fullmatch(root.rstrip("/")):
        raise SceneImportError("invalid_arguments", "extra.content_root must be a folder below /Game")
    return root.rstrip("/")


# ── the editor ────────────────────────────────────────────────────────────────


class UnrealEditor:
    """The editor calls the import makes; every method runs on the editor thread."""

    def __init__(self, unreal: Any) -> None:
        self.unreal = unreal

    def level_path(self) -> Optional[str]:
        world = self.unreal.get_editor_subsystem(self.unreal.UnrealEditorSubsystem).get_editor_world()
        return str(world.get_outermost().get_name()) if world is not None else None

    def folder_has_assets(self, folder: str) -> bool:
        assets = self.unreal.EditorAssetLibrary
        return bool(assets.does_directory_exist(folder) and assets.list_assets(folder, recursive=True))

    def import_file(self, filename: str, folder: str, name: str, fbx: Optional[Dict[str, bool]] = None) -> List[str]:
        unreal = self.unreal
        task = unreal.AssetImportTask()
        task.set_editor_property("filename", filename)
        task.set_editor_property("destination_path", folder)
        task.set_editor_property("destination_name", name)
        task.set_editor_property("replace_existing", False)
        task.set_editor_property("automated", True)
        task.set_editor_property("save", True)
        if fbx is not None:
            skeletal = bool(fbx.get("skeletal"))
            options = unreal.FbxImportUI()
            options.set_editor_property("import_mesh", True)
            options.set_editor_property("import_as_skeletal", skeletal)
            options.set_editor_property(
                "mesh_type_to_import",
                unreal.FBXImportType.FBXIT_SKELETAL_MESH if skeletal else unreal.FBXImportType.FBXIT_STATIC_MESH,
            )
            options.set_editor_property("import_materials", True)
            options.set_editor_property("import_textures", True)
            options.set_editor_property("import_animations", bool(fbx.get("animation")))
            if not skeletal:
                options.get_editor_property("static_mesh_import_data").set_editor_property("combine_meshes", True)
            task.set_editor_property("options", options)
        unreal.AssetToolsHelpers.get_asset_tools().import_asset_tasks([task])
        return [str(path) for path in task.get_editor_property("imported_object_paths") or []]

    def assets(self, folder: str) -> List[Tuple[str, str]]:
        """(object path, class name) of every asset in *folder* and below."""
        library = self.unreal.EditorAssetLibrary
        found = []
        for path in library.list_assets(folder, recursive=True):
            asset = library.load_asset(path)
            if asset is not None:
                found.append((asset.get_path_name(), asset.get_class().get_name()))
        return sorted(found)

    def rename_assets(self, names: Dict[str, str]) -> bool:
        """Rename each asset (object path -> new name) within its folder; False when Unreal turns it down."""
        unreal = self.unreal
        load = unreal.EditorAssetLibrary.load_asset
        return unreal.AssetToolsHelpers.get_asset_tools().rename_assets(
            [unreal.AssetRenameData(load(path), path.rsplit("/", 1)[0], name) for path, name in names.items()]
        )

    def delete_assets(self, paths: Sequence[str]) -> None:
        for path in paths:
            self.unreal.EditorAssetLibrary.delete_asset(path)

    def delete_folder(self, folder: str) -> None:
        """Remove *folder* after a failed import; a failure here is logged, as the import error is the one to report."""
        library = self.unreal.EditorAssetLibrary
        try:
            if library.does_directory_exist(folder) and not library.delete_directory(folder):
                _log.warning("Could not remove %s from the project", folder)
        except Exception:  # noqa: BLE001
            _log.warning("Could not remove %s from the project", folder, exc_info=True)

    def build_material(self, folder: str, name: str, textures: Dict[str, str]) -> str:
        """One Material wired from *textures* (role -> file); returns its object path."""
        unreal = self.unreal
        layout = {
            "base_color": (True, "SAMPLERTYPE_COLOR", "TC_DEFAULT"),
            "normal": (False, "SAMPLERTYPE_NORMAL", "TC_NORMALMAP"),
            "metallic": (False, "SAMPLERTYPE_MASKS", "TC_MASKS"),
            "roughness": (False, "SAMPLERTYPE_MASKS", "TC_MASKS"),
            "metallic_roughness": (False, "SAMPLERTYPE_MASKS", "TC_MASKS"),
            "emission": (True, "SAMPLERTYPE_COLOR", "TC_DEFAULT"),
        }
        assets = unreal.EditorAssetLibrary

        def free(wanted: str) -> str:
            # The model's own import may already have made an asset with this name.
            return unique(wanted, lambda candidate: bool(assets.does_asset_exist(f"{folder}/{candidate}")))

        material_name = free(f"M_{name}")
        material = unreal.AssetToolsHelpers.get_asset_tools().create_asset(
            material_name, folder, unreal.Material, unreal.MaterialFactoryNew()
        )
        if material is None:
            raise RuntimeError(f"Could not create the material {material_name}")
        made = [str(material.get_path_name())]
        try:
            self._wire(material, folder, name, textures, layout, free, made)
        except BaseException:
            for path in made:
                try:
                    assets.delete_asset(path)
                except Exception:  # noqa: BLE001 - the build error is the one to report
                    _log.warning("Could not remove %s after the material failed", path)
            raise
        return made[0]

    def _wire(
        self,
        material: Any,
        folder: str,
        name: str,
        textures: Dict[str, str],
        layout: Dict[str, Tuple[bool, str, str]],
        free: Any,
        made: List[str],
    ) -> None:
        unreal = self.unreal
        library = unreal.MaterialEditingLibrary
        for row, (role, outputs) in enumerate(material_wiring(textures)):
            srgb, sampler, compression = layout[role]
            imported = self.import_file(textures[role], folder, free(f"T_{name}_{role}"))
            made.extend(imported)
            texture = next(
                (
                    asset
                    for asset in map(unreal.EditorAssetLibrary.load_asset, imported)
                    if isinstance(asset, unreal.Texture2D)
                ),
                None,
            )
            if texture is None:
                raise RuntimeError(f"{os.path.basename(textures[role])} did not import as a texture")
            texture.set_editor_property("srgb", srgb)
            texture.set_editor_property("compression_settings", getattr(unreal.TextureCompressionSettings, compression))
            if role == "normal":
                # The maps are OpenGL style (green up); Unreal expects green down.
                texture.set_editor_property("flip_green_channel", True)
            node = library.create_material_expression(material, unreal.MaterialExpressionTextureSample, -420, row * 280)
            node.set_editor_property("texture", texture)
            node.set_editor_property("sampler_type", getattr(unreal.MaterialSamplerType, sampler))
            for output, prop in outputs:
                library.connect_material_property(node, output, getattr(unreal.MaterialProperty, prop))
        library.recompile_material(material)

    def assign_material(self, mesh_path: str, material_path: str) -> None:
        unreal = self.unreal
        mesh = unreal.EditorAssetLibrary.load_asset(mesh_path)
        material = unreal.EditorAssetLibrary.load_asset(material_path)
        if isinstance(mesh, unreal.StaticMesh):
            for index in range(len(mesh.get_editor_property("static_materials"))):
                mesh.set_material(index, material)
        elif isinstance(mesh, unreal.SkeletalMesh):
            slots = list(mesh.get_editor_property("materials"))
            for slot in slots:
                slot.set_editor_property("material_interface", material)
            mesh.set_editor_property("materials", slots)

    def name_sources(self, folder: str, sources: Dict[str, str]) -> None:
        """Point each asset in *folder* that names a work copy as its source at the file it copies.

        Unreal's Reimport reads the file an asset names, and the work copies are
        deleted once the import returns. *sources* comes from :func:`copied_from`.
        An asset that cannot be changed keeps what it names.
        """
        library = self.unreal.EditorAssetLibrary
        for path in library.list_assets(folder, recursive=True):
            try:
                asset = library.load_asset(path)
                data = asset.get_editor_property("asset_import_data") if asset is not None else None
            except Exception:  # noqa: BLE001 - an asset without import data, such as a material
                continue
            if data is None:
                continue
            try:
                keys = [_same_file(name) for name in data.extract_filenames()]
                changes = [(index, sources[key]) for index, key in enumerate(keys) if key in sources]
                if not changes:
                    continue
                labels = list(data.extract_display_labels()) if hasattr(data, "extract_display_labels") else []
                asset.modify()
                for index, original in changes:
                    data.scripted_add_filename(original, index, labels[index] if index < len(labels) else "")
            except Exception:  # noqa: BLE001 - Reimport then asks for the file; the import stands
                _log.warning("Could not name the file %s was imported from", path, exc_info=True)

    def save_folder(self, folder: str) -> bool:
        return bool(self.unreal.EditorAssetLibrary.save_directory(folder, only_if_is_dirty=True, recursive=True))

    def level_labels(self) -> List[str]:
        actors = self.unreal.get_editor_subsystem(self.unreal.EditorActorSubsystem).get_all_level_actors()
        return [str(actor.get_actor_label()) for actor in actors]

    def spawn(self, name: str, placements: Sequence[Dict[str, Any]], base: Sequence[float]) -> List[str]:
        """Place each mesh in the open level in one undo transaction; the labels Unreal reads back.

        Once rotated and scaled, the actors move together so that the bottom
        centre of their combined bounds is at *base*. When a mesh cannot be
        placed, the actors placed so far are removed again.
        """
        unreal = self.unreal
        subsystem = unreal.get_editor_subsystem(unreal.EditorActorSubsystem)
        placed: List[Any] = []
        with unreal.ScopedEditorTransaction(f"Import {name}"):
            try:
                for item in placements:
                    mesh = unreal.EditorAssetLibrary.load_asset(item["mesh"])
                    actor = subsystem.spawn_actor_from_object(mesh, unreal.Vector(*base))
                    if actor is None:
                        raise RuntimeError(f"Unreal did not place {item['mesh']}")
                    placed.append(actor)
                    if item.get("rotation") is not None:
                        x, y, z = item["rotation"]
                        actor.set_actor_rotation(unreal.Rotator(roll=x, pitch=y, yaw=z), False)
                    if item.get("scale") is not None:
                        actor.set_actor_scale3d(unreal.Vector(*item["scale"]))
                    actor.set_actor_label(item["label"])
                    if item.get("folder"):
                        actor.set_folder_path(item["folder"])
                self._rest_on(placed, base)
            except BaseException:
                for actor in placed:
                    try:
                        subsystem.destroy_actor(actor)
                    except Exception:  # noqa: BLE001 - the placement error is the one to report
                        _log.warning("Could not remove a placed actor after the placement failed")
                raise
        return [str(actor.get_actor_label()) for actor in placed]

    def _rest_on(self, actors: Sequence[Any], base: Sequence[float]) -> None:
        """Move *actors* together so the bottom centre of their bounds is at *base*."""
        lows: List[Tuple[float, ...]] = []
        highs: List[Tuple[float, ...]] = []
        for actor in actors:
            try:
                origin, extent = actor.get_actor_bounds(False)
            except Exception:  # noqa: BLE001 - the actors stay at their own origin
                return
            centre = (float(origin.x), float(origin.y), float(origin.z))
            size = (float(extent.x), float(extent.y), float(extent.z))
            lows.append(tuple(c - e for c, e in zip(centre, size)))
            highs.append(tuple(c + e for c, e in zip(centre, size)))
        low = [min(axis) for axis in zip(*lows)]
        high = [max(axis) for axis in zip(*highs)]
        shift = self.unreal.Vector(base[0] - (low[0] + high[0]) / 2, base[1] - (low[1] + high[1]) / 2, base[2] - low[2])
        for actor in actors:
            actor.set_actor_location(actor.get_actor_location() + shift, False, False)


def material_wiring(textures: Dict[str, Any]) -> List[Tuple[str, List[Tuple[str, str]]]]:
    """(role, [(sampler output, material property)]) for each texture that feeds the material.

    A separate metallic or roughness map wins over the packed metallic-roughness map for its output.
    The packed map's red channel is not wired to ambient occlusion: glTF leaves it unspecified, and
    exporters fill it with anything from black to white, so wiring it could darken the whole model.
    """
    plan: List[Tuple[str, List[Tuple[str, str]]]] = []
    for role in ("base_color", "normal", "metallic", "roughness", "emission"):
        if role in textures:
            output, prop = {
                "base_color": ("RGB", "MP_BASE_COLOR"),
                "normal": ("RGB", "MP_NORMAL"),
                "metallic": ("R", "MP_METALLIC"),
                "roughness": ("R", "MP_ROUGHNESS"),
                "emission": ("RGB", "MP_EMISSIVE_COLOR"),
            }[role]
            plan.append((role, [(output, prop)]))
    if "metallic_roughness" in textures:
        packed = [("G", "MP_ROUGHNESS")] if "roughness" not in textures else []
        packed += [("B", "MP_METALLIC")] if "metallic" not in textures else []
        if packed:
            plan.append(("metallic_roughness", packed))
    return plan


def _editor() -> UnrealEditor:
    try:
        import unreal  # noqa: PLC0415
    except ImportError:
        raise SceneImportError("host_unavailable", "The Unreal Editor's Python API is not available") from None
    return UnrealEditor(unreal)


# ── the import ────────────────────────────────────────────────────────────────


def import_to_scene(arguments: Dict[str, Any], editor: Optional[UnrealEditor] = None) -> Dict[str, Any]:
    """Import the file an ImportToSceneRequest names and return an ImportToSceneResult."""
    try:
        return _import_to_scene(arguments, editor)
    except Exception as exc:  # noqa: BLE001 - host errors outside the known failure paths
        return failed("The model import failed unexpectedly", "import_failed", exc=exc)


def _import_to_scene(arguments: Dict[str, Any], editor: Optional[UnrealEditor] = None) -> Dict[str, Any]:
    if arguments.get("source_path"):
        return failed("Pass either descriptor or source_path, not both", "invalid_arguments")
    if arguments.get("descriptor") is None:
        return failed("descriptor is required", "invalid_descriptor")
    try:
        desc = AssetDescriptor.from_dict(arguments["descriptor"])
        desc.validate()
    except (AssetImportValidationError, AttributeError, KeyError, TypeError, ValueError) as exc:
        return failed(f"Invalid AssetDescriptor: {exc}", "invalid_descriptor", exc=exc)
    extra = {} if arguments.get("extra") is None else arguments["extra"]
    placement = {} if arguments.get("placement") is None else arguments["placement"]
    if not isinstance(extra, dict) or not isinstance(placement, dict):
        return failed("extra and placement must be objects", "invalid_arguments")
    names = extra.get("animation_names")
    if not isinstance(names, list) or not all(isinstance(name, str) for name in names):
        extra = {key: value for key, value in extra.items() if key != "animation_names"}
    material_mode = arguments.get("material_mode") or MaterialMode.AS_AUTHORED
    try:
        root = content_root(extra)
        location = _vector(placement.get("translate"), "translate") or (0.0, 0.0, 0.0)
        rotation = _vector(placement.get("rotate"), "rotate")
        scale = _vector(placement.get("scale"), "scale")
    except SceneImportError as exc:
        return failed(str(exc), exc.code, exc=exc)
    place = extra.get("place", True) is not False
    variant = pick_variant(list(desc.variants))
    if variant is None:
        formats = sorted({variant.format for variant in desc.variants})
        return failed(f"Unreal imports glb, gltf, fbx, not {', '.join(formats)}", "unsupported_format")
    try:
        model = model_file(variant)
    except SceneImportError as exc:
        return failed(str(exc), exc.code, exc=exc)
    model_format = FORMATS[model.suffix.lower()]
    warnings = unapplied(arguments, material_mode, placement)

    descriptor_extra = desc.extra if isinstance(desc.extra, dict) else {}
    label = (
        printable(descriptor_extra.get("display_name")) or printable(desc.asset_id) or printable(model.stem) or "Model"
    )
    copy_stem = file_name(model.stem, "model")[:_MAX_NAME] or "model"
    copy_name = f"{copy_stem}{model.suffix.lower()}"
    # The .fbm folder keeps its name: the FBX's relative texture paths run through it.
    plan = CopyPlan(model.parent, [copy_name])
    has_images = False
    try:
        skipped: List[str] = []
        if model_format == "fbx":
            check_fbx_paths(model)
            missing, skipped = fbx_companions(model, plan)
        else:
            missing, has_images = gltf_companions(model, plan)
        textures, refused = listed_textures(descriptor_extra.get("textures"), plan)
    except SceneImportError as exc:
        return failed(str(exc), exc.code, warnings, exc=exc)
    except OSError as exc:
        return failed(f"Could not read {model.name} ({reason(exc)})", "copy_failed", warnings, exc=exc)
    warnings.extend(missing_warnings(model.name, missing, refused, skipped))

    try:
        editor = editor or _editor()
    except SceneImportError as exc:
        return failed(str(exc), exc.code, warnings, exc=exc)
    name = content_name(label)
    folder = f"{root}/{unique(name, lambda candidate: editor.folder_has_assets(f'{root}/{candidate}'))}"

    work = Path(tempfile.mkdtemp(prefix="meshy-dcc-unreal-import-"))
    try:
        # What is being copied, so a copy error (shutil's errors quote both paths) names only the files.
        copying: List[Path] = []
        try:
            for source, relative in plan.entries():
                destination = work / relative
                copying = [source, source.parent, destination, destination.parent]
                destination.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(source, destination)
            copying = [work / copy_name]
            shutil.copyfile(model, work / copy_name)
        except OSError as exc:
            said = reason(exc, *copying, model, model.parent, work)
            return failed(f"Could not copy {model.name} for the import ({said})", "copy_failed", warnings, exc=exc)
        try:
            return _import(
                editor,
                desc,
                extra,
                warnings,
                model=model,
                model_format=model_format,
                work_model=work / copy_name,
                sources=copied_from(
                    {
                        **{work / relative: str(source) for source, relative in plan.entries()},
                        work / copy_name: str(model),
                    }
                ),
                textures={role: str(work / relative) for role, relative in textures.items()},
                has_images=has_images,
                material_mode=material_mode,
                label=label,
                folder=folder,
                place=place,
                target=printable(arguments.get("target_collection")),
                transform=(location, rotation, scale),
            )
        except Exception:
            # The folder is this import's own, and Unreal has saved what it imported.
            editor.delete_folder(folder)
            raise
    finally:
        # Unreal has read every file into the project's own assets by now.
        shutil.rmtree(work, ignore_errors=True)


def _import(
    editor: UnrealEditor,
    desc: AssetDescriptor,
    extra: Dict[str, Any],
    warnings: List[ImportWarning],
    *,
    model: Path,
    model_format: str,
    work_model: Path,
    sources: Dict[str, str],
    textures: Dict[str, str],
    has_images: bool,
    material_mode: str,
    label: str,
    folder: str,
    place: bool,
    target: str,
    transform: Tuple[Any, Any, Any],
) -> Dict[str, Any]:
    name = folder.rsplit("/", 1)[-1]
    animation = extra.get("animation") is True
    skeletal = extra.get("skeletal", animation) is True
    fbx = {"skeletal": skeletal, "animation": skeletal and animation} if model_format == "fbx" else None
    try:
        editor.import_file(str(work_model), folder, name if fbx is not None else "", fbx)
        assets = editor.assets(folder)
        if fbx is not None and fbx["skeletal"] and not _meshes(assets):
            # An FBX without a skinned mesh: Unreal's skeletal import adds nothing; import it as a static mesh.
            editor.delete_folder(folder)
            if editor.folder_has_assets(folder):
                raise RuntimeError(f"{folder} still holds what the skeletal import left there")
            editor.import_file(str(work_model), folder, name, {"skeletal": False, "animation": False})
            assets = editor.assets(folder)
            if _meshes(assets):
                warnings.append(
                    _warning(
                        ImportWarningCode.ANIMATION_STRIPPED,
                        f"{model.name} has no skinned mesh, so it was imported as a static mesh without animation",
                    )
                )
    except Exception as exc:  # noqa: BLE001 - the editor raises its own error types
        editor.delete_folder(folder)
        said = reason(exc, work_model, work_model.parent, model, model.parent)
        return failed(f"Unreal could not import {model.name}: {said}", "import_failed", warnings, exc=exc)
    meshes = _meshes(assets)
    if not meshes:
        editor.delete_folder(folder)
        # Unreal logs that it could not read a file, but its Python API does not tell the caller (an import
        # task only lists what it imported). A file the format itself rules out is one it could not read.
        try:
            damage = fbx_damage(work_model) if fbx is not None else None
        except OSError:
            damage = None
        if damage is not None:
            problem = ModelFileError("model_unreadable", f"Unreal could not import {model.name}: the file {damage}")
            return failed(str(problem), problem.code, warnings, exc=problem)
        return failed(f"{model.name} has no mesh Unreal can import; nothing was imported", "nothing_imported", warnings)

    imported_animations = _tidy_animations(editor, folder, assets, (name, work_model.stem), extra, warnings)
    animation_fields, animation_warnings = check_imported_animations(imported_animations, extra)
    warnings.extend(animation_warnings)

    material = _material(editor, folder, name, textures, material_mode, has_images, warnings)
    try:
        editor.name_sources(folder, sources)
    except Exception:  # noqa: BLE001 - Reimport then asks for the file; the import stands
        _log.warning("Could not name the files %s was imported from", folder, exc_info=True)
    try:
        if not editor.save_folder(folder):
            raise RuntimeError("save_directory returned false")
    except Exception as exc:  # noqa: BLE001 - the assets are imported; saving is reported
        warnings.append(
            _warning(
                ImportWarningCode.UNSUPPORTED_FEATURE,
                f"Some assets in {folder} are not saved yet ({exc}); save them before closing the editor",
            )
        )

    try:
        assets = editor.assets(folder)
    except Exception:  # noqa: BLE001 - keep the list read before the material step
        pass
    animations = [path for path, kind in assets if kind == "AnimSequence"]
    if extra.get("animation") is False and animations:
        warnings.append(
            _warning(
                ImportWarningCode.UNSUPPORTED_FEATURE,
                "Unreal imported an animation although extra.animation is false, and it could not be removed",
            )
        )
    nodes, actors, level = _place(editor, meshes, label, folder, place, target, transform, warnings)
    outcome = ImportToSceneResult(
        success=True,
        imported_nodes=nodes,
        warnings=readable_warnings(warnings),
        extra={
            "asset_id": desc.asset_id,
            "format": model_format,
            "folder": folder,
            "assets": [path for path, _kind in assets],
            "meshes": meshes,
            "material": material,
            "animations": animations,
            "actors": actors,
            "level": level,
            **animation_fields,
        },
    )
    where = f" and placed it in {level}" if actors else ""
    return skill_success(
        f"Imported {model_format} model into {folder}{where}.",
        prompt="The assets are saved; the level is not. Read the actor back with meshy_unreal__inspect_model.",
        **outcome.to_dict(),
    )


def _meshes(assets: Sequence[Tuple[str, str]]) -> List[str]:
    return [path for path, kind in assets if kind in _MESH_CLASSES]


def _leaf(path: str) -> str:
    return path.rsplit(".", 1)[-1]


def file_animations(assets: Sequence[str], prefixes: Sequence[str], requested: Sequence[str]) -> Dict[str, str]:
    """The file's name for each AnimSequence asset name, among those *requested*.

    Unreal puts the model's name before an animation's: ``GolemWalk`` in 5.7,
    ``Golem_Anim_Walk`` from the older FBX importer, plain ``Walk`` in 5.4. One
    animation on its own is ``Golem_Anim`` in all of them.
    """
    if len(assets) == 1 and assets[0] in [f"{prefix}_Anim" for prefix in prefixes]:
        return {assets[0]: requested[0]} if len(requested) == 1 else {}
    known = {_NOT_ASSET.sub("_", name): name for name in requested}
    best: Dict[str, str] = {}
    # Without a prefix first: when both fit, the names are the file's already.
    for start in [""] + [f"{prefix}{joint}" for prefix in prefixes for joint in ("_Anim_", "", "_")]:
        names = {asset: asset[len(start) :] for asset in assets if asset.startswith(start)}
        names = {asset: known[name] for asset, name in names.items() if name in known}
        if len(names) > len(best):
            best = names
    return best


def _tidy_animations(
    editor: UnrealEditor,
    folder: str,
    assets: Sequence[Tuple[str, str]],
    prefixes: Sequence[str],
    extra: Dict[str, Any],
    warnings: List[ImportWarning],
) -> List[str]:
    """Give the imported animations the file's names, or remove those not wanted; return the names that are left."""
    animations = [path for path, kind in assets if kind == "AnimSequence"]
    unwanted = extra.get("animation") is False
    names = file_animations(
        [_leaf(path) for path in animations],
        [_NOT_ASSET.sub("_", prefix) for prefix in prefixes],
        extra.get("animation_names") or [],
    )
    taken = {_leaf(path).lower() for path, _kind in assets}
    renamed: Dict[str, str] = {}
    kept = 0  # animations that do not get the file's name
    unchecked = False
    for path in animations:
        name = _NOT_ASSET.sub("_", names.get(_leaf(path), ""))
        if not name or _CONTROL.search(name) or name.lower() == _leaf(path).lower():
            continue
        if name.lower() in taken:
            kept += 1
        else:
            taken.add(name.lower())
            renamed[path] = name
    try:
        if unwanted:
            editor.delete_assets(animations)
        elif renamed and not editor.rename_assets(renamed):
            raise RuntimeError("rename_assets returned false")
    except Exception as exc:  # noqa: BLE001 - the animations are imported, under Unreal's names
        _log.warning("Could not tidy up the imported animations: %s", type(exc).__name__)
        if not unwanted:
            # Unreal can have renamed some of them.
            try:
                kept += len(set(renamed) & {path for path, _kind in editor.assets(folder)})
            except Exception:  # noqa: BLE001 - the assets are imported and stay
                unchecked = True
    if not unwanted and (unchecked or kept):
        message = f"{kept} of {len(animations)} animations keep the names Unreal gave them, not the names in the file"
        if unchecked:
            message = f"Could not check which of {len(animations)} animations got the names in the file"
        warnings.append(_warning(ImportWarningCode.UNSUPPORTED_FEATURE, message))
    if unwanted and animations:
        # Unreal can keep an asset without raising an error.
        animations = [path for path, kind in editor.assets(folder) if kind == "AnimSequence"]
    return [names.get(_leaf(path), _leaf(path)) for path in animations]


def _material(
    editor: UnrealEditor,
    folder: str,
    name: str,
    textures: Dict[str, str],
    material_mode: str,
    has_images: bool,
    warnings: List[ImportWarning],
) -> Optional[str]:
    """Build and assign the material from the listed textures; any problem is a warning."""
    if not textures or material_mode != MaterialMode.AS_AUTHORED:
        return None
    if "height" in textures:
        warnings.append(
            _warning(
                ImportWarningCode.UNSUPPORTED_FEATURE, "The height map was not used: the material has no input for it"
            )
        )
    usable = {role: path for role, path in textures.items() if role in MATERIAL_ROLES}
    if "base_color" not in usable:
        warnings.append(
            _warning(
                ImportWarningCode.MATERIAL_FALLBACK,
                "No base_color texture was given, so the model keeps its own materials; "
                f"these maps were not used: {', '.join(sorted(textures))}",
            )
        )
        return None
    unknown = sorted(set(textures) - set(MATERIAL_ROLES) - {"height"})
    if unknown:
        warnings.append(
            _warning(ImportWarningCode.UNSUPPORTED_FEATURE, f"These maps were not used: {', '.join(unknown)}")
        )
    try:
        material = editor.build_material(folder, name, usable)
        meshes = _meshes(editor.assets(folder))
    except Exception as exc:  # noqa: BLE001 - the model is imported; the material is reported
        said = reason(exc, *usable.values(), *{os.path.dirname(path) for path in usable.values()})
        warnings.append(_warning(ImportWarningCode.MATERIAL_FALLBACK, f"The model keeps its own materials: {said}"))
        return None
    kept = []
    for mesh in meshes:
        try:
            editor.assign_material(mesh, material)
        except Exception as exc:  # noqa: BLE001 - the other meshes take the material
            kept.append(f"{mesh.rsplit('/', 1)[-1].split('.', 1)[0]} ({exc})")
    if kept and len(kept) == len(meshes):
        warnings.append(
            _warning(ImportWarningCode.MATERIAL_FALLBACK, f"The model keeps its own materials: {'; '.join(kept)}")
        )
        return None
    if kept:
        warnings.append(
            _warning(
                ImportWarningCode.MATERIAL_FALLBACK,
                f"The listed textures were applied to {len(meshes) - len(kept)} of {len(meshes)} meshes; "
                f"these keep their own materials: {'; '.join(kept)}",
            )
        )
    if has_images:
        warnings.append(
            _warning(
                ImportWarningCode.MATERIAL_FALLBACK,
                "The listed textures replace the materials the model file brought along",
            )
        )
    return material


def _place(
    editor: UnrealEditor,
    meshes: List[str],
    label: str,
    folder: str,
    place: bool,
    target: str,
    transform: Tuple[Any, Any, Any],
    warnings: List[ImportWarning],
) -> Tuple[List[str], List[Dict[str, Any]], Optional[str]]:
    """(imported_nodes, placed actors, level): the actor labels, or the mesh names when nothing is placed."""
    asset_names = [path.rsplit("/", 1)[-1].split(".", 1)[0] for path in meshes]
    if not place:
        return asset_names, [], None
    try:
        level = editor.level_path()
    except Exception as exc:  # noqa: BLE001
        level, reason = None, str(exc)
    else:
        reason = "no level is open" if not level else f"the open level {level} is not part of the project"
    if not level or not level.startswith(("/Game/", "/Temp/")):
        warnings.append(
            _warning(
                ImportWarningCode.UNSUPPORTED_FEATURE,
                f"The model was imported into {folder} but not placed: {reason}",
            )
        )
        return asset_names, [], level
    location, rotation, scale = transform
    base = actor_label(label)
    try:
        labels = set(editor.level_labels())
    except Exception as exc:  # noqa: BLE001 - the assets are imported and saved
        warnings.append(
            _warning(
                ImportWarningCode.UNSUPPORTED_FEATURE,
                f"The model was imported into {folder} but not placed: the level could not be read ({exc})",
            )
        )
        return asset_names, [], level
    group = "/".join(part for part in (target, base if len(meshes) > 1 else "") if part)
    placements = []
    renamed: List[Tuple[str, str]] = []
    for mesh, asset in zip(meshes, asset_names):
        wanted = base if len(meshes) == 1 else f"{base}_{asset}"
        chosen = unique(wanted, lambda candidate: candidate in labels)
        if chosen != wanted:
            renamed.append((wanted, chosen))
        labels.add(chosen)
        placements.append(
            {
                "mesh": mesh,
                "label": chosen,
                "rotation": list(rotation) if rotation else None,
                "scale": list(scale) if scale else None,
                "folder": group,
            }
        )
    try:
        placed = editor.spawn(label, placements, list(location))
    except Exception as exc:  # noqa: BLE001 - the assets are imported and saved
        warnings.append(
            _warning(
                ImportWarningCode.UNSUPPORTED_FEATURE,
                f"The model was imported into {folder} but could not be placed: {exc}",
            )
        )
        return asset_names, [], level
    if renamed:
        warnings.append(
            _warning(
                ImportWarningCode.NAMES_COLLIDED,
                "The level already has actors with these names, so the new ones are named: "
                + ", ".join(f"{wanted} -> {chosen}" for wanted, chosen in renamed),
            )
        )
    actors = [{"label": actor, "mesh": item["mesh"]} for actor, item in zip(placed, placements)]
    return placed, actors, level


__all__ = [
    "CONTENT_ROOT",
    "FORMATS",
    "STANDARD_KEYS",
    "SceneImportError",
    "UnrealEditor",
    "content_name",
    "import_to_scene",
    "material_wiring",
]
