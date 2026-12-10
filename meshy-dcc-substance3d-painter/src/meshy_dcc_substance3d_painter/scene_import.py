"""Create a Painter project from a model given as a standard scene import request.

``painter_project__create_project`` takes either the older ``mesh_path`` and
``project_path`` or a standard scene import request (``descriptor`` with file
variants, ``material_mode``, ``extra`` ...). This module handles the request.

Painter cannot add a mesh to an open project: its resource import takes no
mesh, and ``reload_mesh`` would replace the open project's mesh. So:

- With no project open, a new project is created from the GLB, FBX or OBJ.
  Painter reads the mesh into the project, so it no longer needs the file.
  ``imported_nodes`` lists the project's texture sets.
- With a project open, nothing is changed and the result is ``needs_action``
  with the code ``project_already_open``: the caller may ask again with
  ``extra.conflict_policy`` ``close_and_new``, which closes the open project
  first when it has no unsaved changes. ``import_resource`` (importing into the
  open project) is not offered.

``descriptor.extra.textures`` are imported into the project as resources and
become one fill layer on every texture set (base colour, normal, metallic,
roughness, emission, height). Only local image files are read, never a file on
a network share or a link. A failure there is a warning: the project stays.

The project is not saved. Its default save path is ``project_path`` when given,
else ``<Painter profile>/projects/<name>.spp`` with a number added when that
file exists.
"""

from __future__ import annotations

import os
import re
import struct
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from meshy_dcc_core.asset_import import (
    AssetDescriptor,
    AssetFileVariant,
    AssetImportValidationError,
    ImportToSceneResult,
    ImportWarning,
    ImportWarningCode,
    MaterialMode,
)
from meshy_dcc_core.skill import skill_error, skill_success

from meshy_dcc_substance3d_painter._model_files import TEXTURE_SUFFIXES, file_name, is_link, network_path, remote

STANDARD_KEYS = ("descriptor", "material_mode", "placement", "target_collection", "skip_existing", "extra")
FORMATS = {".glb": "glb", ".fbx": "fbx", ".obj": "obj"}
CONFLICT_POLICIES = ("ask", "import_resource", "close_and_new")
SUPPORTED_RESOLUTIONS = (128, 256, 512, 1024, 2048, 4096)
WORKFLOWS = {"default": "Default", "texture-set-per-uv-tile": "TextureSetPerUVTile", "uv-tile": "UVTile"}
# role -> (Painter channel, channel format when the stack lacks the channel)
CHANNELS = {
    "base_color": ("BaseColor", "sRGB8"),
    "normal": ("Normal", "RGB8"),
    "metallic": ("Metallic", "L8"),
    "roughness": ("Roughness", "L8"),
    "emission": ("Emissive", "sRGB8"),
    "height": ("Height", "L16F"),
}
_MAX_NAME = 64
# One import fits in this, inside the tool's 110 s and the caller's 120 s. project.create returns
# before Painter has loaded the mesh: the import waits for it, keeping time for the listed textures.
CALL_SECONDS = 100
TEXTURE_SECONDS = 20
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")
_GLB_MAGIC = b"glTF"


class SceneImportError(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def printable(value: Any) -> str:
    """Text without control characters, trimmed."""
    return _CONTROL.sub("", str(value or "")).strip()


def _warning(code: str, message: str) -> ImportWarning:
    return ImportWarning(code=code, message=message)


def failed(
    message: str,
    code: str,
    warnings: Optional[List[ImportWarning]] = None,
    extra: Optional[Dict[str, Any]] = None,
    **context: Any,
) -> Dict[str, Any]:
    result = ImportToSceneResult(
        success=False, warnings=list(warnings or []), error_message=message, extra=dict(extra or {})
    )
    return skill_error(message, code, **context, **result.to_dict())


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
    """The local model file a variant names; refuses anything else."""
    text = variant.local_path
    given = Path(text)
    if "\x00" in text or not given.is_absolute():
        raise SceneImportError("file_not_found", f"The model file does not exist: {given.name}")
    # Before any file system access: opening a network path authenticates to the remote host.
    if remote(given):
        raise SceneImportError("file_not_found", f"{given.name} is on a network share; copy it first")
    if not given.is_file():
        raise SceneImportError("file_not_found", f"The model file does not exist: {given.name}")
    real = Path(os.path.realpath(given))
    if network_path(str(real)):
        raise SceneImportError("file_not_found", f"{given.name} is on a network share; copy it first")
    if real.suffix.lower() != given.suffix.lower():
        raise SceneImportError("unsupported_format", f"{given.name} leads to {real.name}, not a glb, fbx or obj model")
    return given


def listed_textures(textures: Any) -> Tuple[Dict[str, Path], List[str]]:
    """(role -> image file, roles left out) for ``descriptor.extra.textures``.

    A texture is a local image file given by an absolute path; a link, a file
    on a network share and anything else is left out.
    """
    picked: Dict[str, Path] = {}
    refused: List[str] = []
    if not isinstance(textures, dict):
        return picked, refused
    for role, value in textures.items():
        path = Path(value) if isinstance(value, str) and value and "\x00" not in value else None
        usable = (
            path is not None
            and path.is_absolute()
            and path.suffix.lower() in TEXTURE_SUFFIXES
            and not remote(path)
            and not is_link(path)
            and path.is_file()
        )
        if usable:
            picked[str(role)] = path  # type: ignore[assignment]
        else:
            refused.append(str(role))
    return picked, refused


def glb_has_images(model: Path) -> bool:
    """Whether a GLB's JSON chunk lists images (Painter does not apply them)."""
    try:
        with model.open("rb") as stream:
            header = stream.read(20)
            if len(header) < 20:
                return False
            magic, _version, _length, size, _kind = struct.unpack("<4sIIII", header)
            if magic != _GLB_MAGIC:
                return False
            chunk = stream.read(min(size, 64 * 1024 * 1024))
    except OSError:
        return False
    return b'"images"' in chunk


def default_project_path(name: str, folder: Optional[Path] = None) -> Path:
    """``<folder>/<name>.spp``, with the first free number added when the file exists."""
    if folder is None:
        from meshy_dcc_substance3d_painter.install_cli import profile_dir  # noqa: PLC0415

        folder = profile_dir() / "projects"
    candidate = folder / f"{name}.spp"
    number = 2
    while os.path.lexists(candidate):
        candidate = folder / f"{name}_{number}.spp"
        number += 1
    return candidate


def texture_set_name(texture_set: Any) -> str:
    """A texture set's name: a property in Painter 12.2, a method before (calling it there is deprecated)."""
    value = texture_set.name
    if not isinstance(value, str) and callable(value):
        value = value()
    return printable(value)


def _option(arguments: Dict[str, Any], extra: Dict[str, Any], key: str, default: Any) -> Any:
    """A project option: the top-level argument, else ``extra``, else *default*."""
    if arguments.get(key) not in (None, ""):
        return arguments[key]
    if extra.get(key) not in (None, ""):
        return extra[key]
    return default


def unapplied(arguments: Dict[str, Any], extra: Dict[str, Any]) -> List[ImportWarning]:
    hints = {
        "placement": (bool(arguments.get("placement")), "a Painter project has no scene to place the model in"),
        "target_collection": (bool(arguments.get("target_collection")), "a Painter project has no collections"),
        "skip_existing": (bool(arguments.get("skip_existing")), "every import creates a new project"),
        "extra.animation": (extra.get("animation") is True, "Painter imports the mesh without animation"),
    }
    return [
        _warning(ImportWarningCode.UNSUPPORTED_FEATURE, f"{name} was ignored: {reason}")
        for name, (given, reason) in hints.items()
        if given
    ]


# ── the import ────────────────────────────────────────────────────────────────


def import_to_scene(arguments: Dict[str, Any]) -> Dict[str, Any]:
    """Create a project from the file an ImportToSceneRequest names and return an ImportToSceneResult."""
    deadline = time.monotonic() + CALL_SECONDS
    if arguments.get("mesh_path"):
        return failed("Pass either descriptor or mesh_path, not both", "invalid_arguments")
    if arguments.get("descriptor") is None:
        return failed("descriptor is required", "invalid_descriptor")
    try:
        desc = AssetDescriptor.from_dict(arguments["descriptor"])
        desc.validate()
    except (AssetImportValidationError, AttributeError, KeyError, TypeError, ValueError) as exc:
        return failed(f"Invalid AssetDescriptor: {exc}", "invalid_descriptor")
    extra = {} if arguments.get("extra") is None else arguments["extra"]
    if not isinstance(extra, dict):
        return failed("extra must be an object", "invalid_arguments")
    policy = str(extra.get("conflict_policy") or "ask").strip().lower()
    if policy not in CONFLICT_POLICIES:
        return failed(f"extra.conflict_policy must be one of {', '.join(CONFLICT_POLICIES)}", "invalid_arguments")
    material_mode = arguments.get("material_mode") or MaterialMode.AS_AUTHORED
    try:
        settings = _settings(arguments, extra)
    except SceneImportError as exc:
        return failed(str(exc), exc.code)
    variant = pick_variant(list(desc.variants))
    if variant is None:
        formats = sorted({variant.format for variant in desc.variants})
        return failed(f"Painter imports glb, fbx, obj, not {', '.join(formats)}", "unsupported_format")
    try:
        model = model_file(variant)
    except SceneImportError as exc:
        return failed(str(exc), exc.code)
    model_format = FORMATS[model.suffix.lower()]
    warnings = unapplied(arguments, extra)
    descriptor_extra = desc.extra if isinstance(desc.extra, dict) else {}
    label = printable(descriptor_extra.get("display_name")) or printable(desc.asset_id) or model.stem
    textures, refused = listed_textures(descriptor_extra.get("textures"))
    if refused:
        warnings.append(
            _warning(
                ImportWarningCode.MISSING_TEXTURES,
                f"descriptor.extra.textures {', '.join(refused)} not used: only a local image file "
                "given by an absolute path is read, never a link or a file on a network share",
            )
        )

    import substance_painter.project as project  # Lazy: Painter host only.

    if project.is_open():
        refusal = _open_project(project, policy, label, warnings)
        if refusal is not None:
            return refusal

    output = settings.pop("project_path") or default_project_path(file_name(label, "model")[:_MAX_NAME])
    try:
        output.parent.mkdir(parents=True, exist_ok=True)
        create_kwargs: Dict[str, Any] = {
            "settings": project.Settings(
                default_save_path=str(output),
                normal_map_format=getattr(project.NormalMapFormat, settings["normal_map_format"]),
                project_workflow=getattr(project.ProjectWorkflow, WORKFLOWS[settings["uv_workflow"]]),
                default_texture_resolution=settings["resolution"],
            )
        }
        if settings["template"] is not None:
            create_kwargs["template_file_path"] = str(settings["template"])
        project.create(str(model), **create_kwargs)
    except Exception as exc:  # noqa: BLE001 - Painter raises its own ProjectError, not a RuntimeError
        return failed(f"Painter could not create a project from {model.name}: {exc}", "import_failed", warnings)
    if not project.is_open():
        return failed(
            f"Painter did not open a project for {model.name}; nothing was imported", "import_failed", warnings
        )

    import substance_painter.textureset as textureset  # Lazy: Painter host only.

    if not _wait_until_loaded(project, textureset, deadline - (TEXTURE_SECONDS if textures else 0)):
        return failed(
            f"Painter is still loading {model.name}; the project opens when it finishes, but nothing was read back",
            "import_failed",
            warnings,
        )
    texture_sets = list(textureset.all_texture_sets())
    nodes = [name for name in (texture_set_name(item) for item in texture_sets) if name]
    if not nodes:
        _close_new_project(project)
        return failed(f"{model.name} gave Painter no texture set; nothing was imported", "nothing_imported", warnings)

    layers = _texture_layers(texture_sets, textures, material_mode, label, warnings, deadline)
    if not textures and model_format == "glb" and glb_has_images(model):
        warnings.append(
            _warning(
                ImportWarningCode.MATERIAL_FALLBACK,
                "Painter does not apply the textures inside the GLB; pass them in descriptor.extra.textures",
            )
        )
    outcome = ImportToSceneResult(
        success=True,
        imported_nodes=nodes,
        warnings=warnings,
        extra={
            "asset_id": desc.asset_id,
            "format": model_format,
            "project_path": str(output),
            "texture_sets": nodes,
            "layers": layers,
            "resolution": settings["resolution"],
            "normal_map_format": settings["normal_map_format"],
            "saved": False,
        },
    )
    return skill_success(
        f"Created a Painter project from the {model_format} model with {len(nodes)} texture set(s).",
        prompt="The project is not saved; save it with painter_project__save_project_as.",
        **outcome.to_dict(),
    )


def _settings(arguments: Dict[str, Any], extra: Dict[str, Any]) -> Dict[str, Any]:
    """The project options, from the top-level arguments or ``extra``."""
    raw_path = _option(arguments, extra, "project_path", None)
    project_path = None
    if raw_path is not None:
        if not isinstance(raw_path, str) or "\x00" in raw_path or not Path(raw_path).expanduser().is_absolute():
            raise SceneImportError("invalid_arguments", "project_path must be an absolute .spp path")
        project_path = Path(raw_path).expanduser()
        if project_path.suffix.casefold() != ".spp":
            raise SceneImportError("invalid_arguments", "project_path must end with .spp")
        if remote(project_path):
            raise SceneImportError("invalid_arguments", "project_path is on a network share")
    try:
        resolution = int(_option(arguments, extra, "resolution", 2048))
    except (TypeError, ValueError):
        resolution = 0
    if resolution not in SUPPORTED_RESOLUTIONS:
        raise SceneImportError("invalid_arguments", f"resolution must be one of {list(SUPPORTED_RESOLUTIONS)}")
    # The textures sent with a model follow the glTF convention: OpenGL normal maps.
    normal_map_format = str(_option(arguments, extra, "normal_map_format", "OpenGL"))
    if normal_map_format not in ("DirectX", "OpenGL"):
        raise SceneImportError("invalid_arguments", "normal_map_format must be DirectX or OpenGL")
    uv_workflow = str(_option(arguments, extra, "uv_workflow", "default")).strip().lower()
    if uv_workflow not in WORKFLOWS:
        raise SceneImportError("invalid_arguments", f"uv_workflow must be one of {', '.join(WORKFLOWS)}")
    raw_template = _option(arguments, extra, "template_path", None)
    template = None
    if raw_template is not None:
        template = Path(str(raw_template)).expanduser()
        if "\x00" in str(raw_template) or not template.is_absolute() or remote(template) or not template.is_file():
            raise SceneImportError("invalid_arguments", "template_path must be an existing local Painter template")
    return {
        "project_path": project_path,
        "resolution": resolution,
        "normal_map_format": normal_map_format,
        "uv_workflow": uv_workflow,
        "template": template,
    }


def _open_project(project: Any, policy: str, label: str, warnings: List[ImportWarning]) -> Optional[Dict[str, Any]]:
    """None after closing an open project the caller asked to close; else the ``needs_action`` result."""
    try:
        dirty = bool(project.needs_saving())
    except Exception:  # noqa: BLE001 - unknown counts as unsaved
        dirty = True
    try:
        path = project.file_path()
    except Exception:  # noqa: BLE001 - a project never saved has no file
        path = None
    open_name = Path(str(path)).name if path else ""
    if policy == "close_and_new" and not dirty:
        try:
            project.close()
        except Exception as exc:  # noqa: BLE001 - Painter raises its own ProjectError, not a RuntimeError
            return failed(f"Painter could not close the open project: {exc}", "import_failed", warnings)
        if not project.is_open():
            return None
        return failed("Painter still has the project open after closing it", "import_failed", warnings)
    shown = open_name or "an unsaved project"
    if dirty:
        message = (
            f"Painter has {shown} open with unsaved changes; save or close it, then import {label} again. "
            "Nothing was changed."
        )
    else:
        message = f"Painter has {shown} open; close it to import {label} into a new project. Nothing was changed."
    return failed(
        message,
        "project_already_open",
        warnings,
        extra={
            "needs_action": {
                "code": "project_already_open",
                "message": message,
                "details": {"dirty": dirty, "file_name": open_name or None, "allowed_policies": ["close_and_new"]},
            }
        },
    )


def _event_pump() -> Any:
    """One short turn of Painter's Qt event loop with user input left queued; a short sleep outside Painter."""
    try:
        from PySide6.QtCore import QCoreApplication, QEventLoop  # Lazy: provided by current Painter.
    except ImportError:
        try:
            from PySide2.QtCore import QCoreApplication, QEventLoop  # Older Painter releases.
        except ImportError:
            return lambda: time.sleep(0.05)
    flags = getattr(QEventLoop, "ProcessEventsFlag", QEventLoop).ExcludeUserInputEvents

    def pump() -> None:
        QCoreApplication.processEvents(flags, 50)
        time.sleep(0.01)

    return pump


def _wait_until_loaded(project: Any, textureset: Any, until: float) -> bool:
    """True once the new project can be edited and its texture sets read, waiting until *until*.

    The tool runs inside the dispatcher's Qt timer slot. Qt does not re-enter a
    timer slot, so turning the event loop here runs no other queued tool.
    """
    pump = _event_pump()
    while True:
        try:
            if project.is_in_edition_state():
                textureset.all_texture_sets()
                return True
        except Exception:  # noqa: BLE001 - Painter raises plain errors while the mesh is still loading
            pass
        if time.monotonic() >= until:
            return False
        pump()


def _close_new_project(project: Any) -> None:
    """Close the project this import just created (it holds nothing of the user's)."""
    try:
        project.close()
    except Exception:  # noqa: BLE001 - the result already reports the failure
        pass


def _texture_layers(
    texture_sets: Sequence[Any],
    textures: Dict[str, Path],
    material_mode: str,
    label: str,
    warnings: List[ImportWarning],
    deadline: float,
) -> List[Dict[str, Any]]:
    """Import the listed textures and add one fill layer to every texture set; problems are warnings."""
    if not textures:
        return []
    if material_mode != MaterialMode.AS_AUTHORED:
        warnings.append(
            _warning(
                ImportWarningCode.UNSUPPORTED_FEATURE,
                f"material_mode {material_mode} was ignored: the listed textures were not applied",
            )
        )
        return []
    unused = sorted(role for role in textures if role not in CHANNELS)
    if unused:
        warnings.append(
            _warning(
                ImportWarningCode.UNSUPPORTED_FEATURE,
                f"Painter fills one channel per map; these maps were not used: {', '.join(unused)}",
            )
        )
    usable = {role: path for role, path in textures.items() if role in CHANNELS}
    if not usable:
        return []
    import substance_painter.layerstack as layerstack  # Lazy: Painter host only.
    import substance_painter.resource as resource
    import substance_painter.textureset as textureset

    name = file_name(label, "model")[:_MAX_NAME]
    layers: List[Dict[str, Any]] = []

    def in_time() -> None:
        if time.monotonic() > deadline:
            raise TimeoutError(f"the import ran out of time after {len(layers)} of the texture set stacks")

    try:
        sources = {}
        for role, path in usable.items():
            in_time()
            sources[role] = resource.import_project_resource(
                str(path), resource.Usage.TEXTURE, name=f"{name}_{role}", group=name
            ).identifier()
        for texture_set in texture_sets:
            for stack in texture_set.all_stacks():
                in_time()
                channels = {}
                for role in sources:
                    channel_name, channel_format = CHANNELS[role]
                    channel = getattr(textureset.ChannelType, channel_name)
                    if not stack.has_channel(channel):
                        stack.add_channel(channel, getattr(textureset.ChannelFormat, channel_format))
                    channels[role] = channel
                layer = layerstack.insert_fill(layerstack.InsertPosition.from_textureset_stack(stack))
                layer.set_name(label)
                layer.active_channels = set(channels.values())
                for role, channel in channels.items():
                    layer.set_source(channel, sources[role])
                layers.append(
                    {"texture_set": texture_set_name(texture_set), "layer": label, "channels": sorted(channels)}
                )
    except Exception as exc:  # noqa: BLE001 - the project exists; the textures are reported
        warnings.append(
            _warning(
                ImportWarningCode.MATERIAL_FALLBACK,
                f"The project was created, but the listed textures could not be applied: {exc}",
            )
        )
    return layers


__all__ = [
    "CONFLICT_POLICIES",
    "FORMATS",
    "STANDARD_KEYS",
    "default_project_path",
    "import_to_scene",
    "texture_set_name",
]
