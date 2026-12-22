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

Before Painter opens the model, the files it names are checked (see
:mod:`meshy_dcc_substance3d_painter._model_files`): a model that names a file
on another host, or a GLB buffer or image or an OBJ material library outside
its folder, is refused with ``external_reference``; one that cannot be read
whole with ``model_unreadable``. A model without a mesh is refused with
``nothing_imported``, and one with a mesh without texture coordinates with
``import_failed`` where Painter does not unwrap models by itself: Painter
opens an empty project for either and never finishes loading it. While
Painter shows a dialog other than its Home screen, nothing is created: the
dialog is waiting for the user.

``descriptor.extra.textures`` are imported into the project as resources and
become one fill layer on every texture set (base colour, normal, metallic,
roughness, emission, height). Only local image files are read, never a file on
a network share, nor a link that leaves the model's folder. Painter imports
copies kept in a temporary folder until it quits, as it may read an image only
after the caller has deleted the download. A failure there is a warning: the
project stays.

Painter's Python API has no event or state for a mesh that could not be
loaded. When Painter's log says so, the import ends and the project it created
is closed. A mesh that is neither loaded nor reported at the time limit is a
failure too, and its project stays open. Before each step the project is
checked to be the one the import created: once the user has closed it, the
import fails, and a project opened since is not read, changed or closed.

The project is not saved. Its default save path is ``project_path`` when given,
else ``<Painter profile>/projects/<name>.spp`` with a number added when that
file exists.
"""

from __future__ import annotations

import atexit
import collections
import dataclasses
import functools
import os
import re
import shutil
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Deque, Dict, List, Optional, Sequence, Tuple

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

from meshy_dcc_substance3d_painter._model_files import (
    ModelFileError,
    check_model,
    file_name,
    lacks,
    local_form,
    network_path,
    reason,
    remote,
    resolved,
    texture_file,
    through_link,
)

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
# One import fits in this: the listed textures are applied until then, and what is left is a warning.
# The caller drops the result of a call that takes longer than its own limit: 120 s from when it starts
# to load the skill, or less on a gateway set to a shorter limit.
CALL_SECONDS = 90
# project.create returns before Painter can edit the new project: the import waits for it until
# CALL_SECONDS, and at least LOAD_GRACE_SECONDS after create returns, but never past LIMIT_SECONDS.
LOAD_GRACE_SECONDS = 5
LIMIT_SECONDS = 95
# How long the project may still become editable after Painter logged an error about it and last read
# a mesh, and how long closing the project may take.
LOAD_FAILED_SECONDS = 3
CLOSE_SECONDS = 3
# Painter writes its log in the language of its interface; the level and the module are the same in all.
# The paint editor reports a scene it cannot open. English releases also wrote the second line.
_LOAD_FAILED = re.compile(rb"\[ *ERR(?:OR)?\] <Paint editor>|(?!.*qt:///).*Failed to load 3D scene")
# What the Scene 3D module writes when it gives up on a model, as Painter's translations name it. The
# rest of its errors repeat what the importer (Assimp) just wrote, also for a model that then loads.
_SCENE_FAILURE = ("Alg::ResourceScene", "Failed to load 3D scene.\n%1")
_SCENE_ERROR = re.compile(rb"\[ *ERR(?:OR)?\] <Scene 3D> (.*)")
_IMPORTER_ERROR = re.compile(rb'\[ *ERR(?:OR)?\] <Qt> "\[DBG [A-Z]+\]\[Assimp\]" "Error, T\d+: (.*)"')
_LOG_PREFIX = re.compile(rb"\[[ A-Z]+\] <")
_NOT_WORDS = re.compile(rb"[^0-9A-Za-z\x80-\xff]+")
_READING = re.compile(rb"\[[^\]]*\] <Qt> \"\[DBG [A-Z]+\]\[(?:Assimp|Scene 3D)\]")
# What the reason is, where Painter says it in English.
_NO_UVS = re.compile(rb"\[ *ERR(?:OR)?\].*(?:need UV data|has no UV coordinates)")
_MAX_LOG_BYTES = 4 * 1024 * 1024
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")
_CONTROL_RUN = re.compile(r"[\x00-\x1f\x7f]+")
# This Painter session's copies of the listed textures (see _keep).
_kept: Optional[Path] = None


class SceneImportError(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def printable(value: Any) -> str:
    """Text without control characters, trimmed."""
    return _CONTROL.sub("", str(value or "")).strip()


def readable(text: str) -> str:
    """A message with each run of control characters as one space: a file name it quotes may hold any."""
    return _CONTROL_RUN.sub(" ", text).strip()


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
    extra: Optional[Dict[str, Any]] = None,
    *,
    exc: Optional[Exception] = None,
    **context: Any,
) -> Dict[str, Any]:
    message = readable(message)
    result = ImportToSceneResult(
        success=False, warnings=readable_warnings(warnings or []), error_message=message, extra=dict(extra or {})
    )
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
    """The local model file a variant names; refuses anything else."""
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
            "unsupported_format", f"{name} leads to {printable(real.name)}, not a glb, fbx or obj model"
        )
    return given


def listed_textures(textures: Any, folder: Path) -> Tuple[Dict[str, Path], List[str]]:
    """(role -> the image file it leads to, roles left out) for ``descriptor.extra.textures``.

    A texture is a local image file given by an absolute path: one in the
    model's *folder* must stay inside it once links are followed, one elsewhere
    must not be a link, and nothing on a network share is read.
    """
    picked: Dict[str, Path] = {}
    refused: List[str] = []
    if not isinstance(textures, dict):
        return picked, refused
    for role, value in textures.items():
        path = texture_file(value, folder)
        if path is None:
            refused.append(str(role))
        else:
            picked[str(role)] = path
    return picked, refused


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
    try:
        return _import_to_scene(arguments)
    except Exception as exc:  # noqa: BLE001 - host errors outside the known failure paths
        return failed("The model import failed unexpectedly", "import_failed", exc=exc)


def _import_to_scene(arguments: Dict[str, Any]) -> Dict[str, Any]:
    start = time.monotonic()
    if arguments.get("mesh_path"):
        return failed("Pass either descriptor or mesh_path, not both", "invalid_arguments")
    if arguments.get("descriptor") is None:
        return failed("descriptor is required", "invalid_descriptor")
    try:
        desc = AssetDescriptor.from_dict(arguments["descriptor"])
        desc.validate()
    except (AssetImportValidationError, AttributeError, KeyError, TypeError, ValueError) as exc:
        return failed(f"Invalid AssetDescriptor: {exc}", "invalid_descriptor", exc=exc)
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
        return failed(str(exc), exc.code, exc=exc)
    variant = pick_variant(list(desc.variants))
    if variant is None:
        formats = sorted({variant.format for variant in desc.variants})
        return failed(f"Painter imports glb, fbx, obj, not {', '.join(formats)}", "unsupported_format")
    try:
        model = model_file(variant)
        document = check_model(model)
    except (SceneImportError, ModelFileError) as exc:
        return failed(str(exc), exc.code, exc=exc)
    warnings = unapplied(arguments, extra)
    descriptor_extra = desc.extra if isinstance(desc.extra, dict) else {}
    label = (
        printable(descriptor_extra.get("display_name")) or printable(desc.asset_id) or printable(model.stem) or "model"
    )
    textures, refused = listed_textures(descriptor_extra.get("textures"), model.parent)
    if refused:
        warnings.append(
            _warning(
                ImportWarningCode.MISSING_TEXTURES,
                f"descriptor.extra.textures {', '.join(refused)} not used: only a local image file "
                "given by an absolute path is read, never a file on a network share or a link "
                "that leaves the model's folder",
            )
        )

    dialog = _modal_dialog()
    if dialog is not None:
        return failed(
            f"Painter is showing a dialog ({dialog}); close it, then import {label} again. Nothing was changed.",
            "import_failed",
            warnings,
        )

    import substance_painter.project as project  # Lazy: Painter host only.

    # Before an open project is closed for a model Painter cannot load.
    try:
        missing = lacks(model, document)
    except OSError as exc:
        return failed(f"{model.name} could not be read ({reason(exc)})", "model_unreadable", warnings, exc=exc)
    if missing == "mesh":
        return failed(f"{model.name} has no mesh; nothing was imported", "nothing_imported", warnings)
    # Painter 12.0.2 and newer unwrap a model only when project.create asks for it; older ones follow
    # the user's preferences.
    if missing is not None and hasattr(project, "AutoUnwrapSettings"):
        what = "no UV coordinates" if missing == "uv" else "a mesh with no UV coordinates"
        return failed(
            f"{model.name} has {what}, and Painter only loads a model when every mesh has them; "
            "unwrap the model, then import it again. Nothing was changed.",
            "import_failed",
            warnings,
        )

    if project.is_open():
        refusal = _open_project(project, policy, label, warnings)
        if refusal is not None:
            return refusal

    log = _PainterLog()
    created = _NewProject(project, model)
    try:
        return _create(
            project,
            created,
            log,
            desc,
            settings,
            warnings,
            start=start,
            model=model,
            document=document,
            textures=textures,
            material_mode=material_mode,
            label=label,
        )
    except _ProjectUnconfirmed:
        return failed(
            "Painter could not confirm which project is open. "
            "Import stopped. Check the open project before trying again.",
            "import_failed",
            warnings,
        )
    except _ProjectGone:
        return failed(
            "The new project was closed before the import finished. "
            "A project opened since was not read or changed.",
            "import_failed",
            warnings,
        )
    finally:
        created.forget()


def _create(
    project: Any,
    created: _NewProject,
    log: _PainterLog,
    desc: AssetDescriptor,
    settings: Dict[str, Any],
    warnings: List[ImportWarning],
    *,
    start: float,
    model: Path,
    document: Optional[Dict[str, Any]],
    textures: Dict[str, Path],
    material_mode: str,
    label: str,
) -> Dict[str, Any]:
    """Create the project, wait for its mesh and add the listed textures."""
    deadline = start + CALL_SECONDS
    model_format = FORMATS[model.suffix.lower()]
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
        said = reason(exc, model, model.parent, output, output.parent)
        return failed(
            f"Painter could not create a project from {model.name}: {said}", "import_failed", warnings, exc=exc
        )
    if not project.is_open():
        return failed(
            f"Painter did not open a project for {model.name}; nothing was imported", "import_failed", warnings
        )

    import substance_painter.textureset as textureset  # Lazy: Painter host only.

    created.before_loading()
    until = min(max(deadline, time.monotonic() + LOAD_GRACE_SECONDS), start + LIMIT_SECONDS)
    problem = _wait_until_loaded(project, created, textureset, until, log)
    if problem == "closed":
        return failed(
            "The project closed before Painter could load the mesh",
            "import_failed",
            warnings,
        )
    if problem == "failed":
        why = "it has no UV coordinates" if log.no_uvs else "Painter reports that loading the mesh failed"
        try:
            cleared = (
                "The new project was closed."
                if created.close()
                else "If the new project is still open, close it in Painter (discard it) before importing again."
            )
        except _ProjectUnconfirmed:
            cleared = "Painter could not confirm which project is open. Check it before trying again."
        return failed(f"Painter could not load the model: {why}. {cleared}", "import_failed", warnings)
    if problem is not None:
        # Closing a project Painter is still loading has no predictable outcome, so it stays; until
        # it is closed, the next import answers project_already_open.
        shown = " and is waiting for a dialog to be answered" if _modal_dialog() else ""
        return failed(
            f"Painter is still loading the model{shown}, or could not load it; nothing was read back. "
            "If the new project is still open, close it in Painter before trying again, "
            "or restart Painter if it stays busy.",
            "import_failed",
            warnings,
        )
    created.check()
    texture_sets = list(textureset.all_texture_sets())
    nodes = []
    for item in texture_sets:
        created.check()
        name = texture_set_name(item)
        if name:
            nodes.append(name)
    if not nodes:
        created.close()
        return failed(f"{model.name} gave Painter no texture set; nothing was imported", "nothing_imported", warnings)

    layers = _texture_layers(created, texture_sets, textures, material_mode, label, warnings, deadline)
    created.check()
    if not textures and document is not None and document.get("images"):
        warnings.append(
            _warning(
                ImportWarningCode.MATERIAL_FALLBACK,
                "Painter does not apply the textures inside the GLB; pass them in descriptor.extra.textures",
            )
        )
    outcome = ImportToSceneResult(
        success=True,
        imported_nodes=nodes,
        warnings=readable_warnings(warnings),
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
        template = _template(raw_template)
    return {
        "project_path": project_path,
        "resolution": resolution,
        "normal_map_format": normal_map_format,
        "uv_workflow": uv_workflow,
        "template": template,
    }


def _template(raw: Any) -> Path:
    """The local Painter template (.spt) file *raw* names; refuses one reached through a link, and anything on a
    network share."""
    refusal = SceneImportError("invalid_arguments", "template_path must be an existing local Painter template (.spt)")
    if not isinstance(raw, str) or "\x00" in raw:
        raise refusal
    template = Path(local_form(raw)).expanduser()
    # Before any file system access: opening a network path authenticates to the remote host.
    if not template.is_absolute() or template.suffix.lower() != ".spt" or remote(template):
        raise refusal
    # Not a link or junction, nor through one on the way (see through_link).
    if through_link(template):
        raise refusal
    real = resolved(template)
    if real is None or not real.is_file():
        raise refusal
    return real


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
    open_name = printable(Path(str(path)).name) if path else ""
    if policy == "close_and_new" and not dirty:
        try:
            project.close()
        except Exception as exc:  # noqa: BLE001 - Painter raises its own ProjectError, not a RuntimeError
            said = reason(exc, *([Path(str(path)), Path(str(path)).parent] if path else []))
            return failed(f"Painter could not close the open project: {said}", "import_failed", warnings, exc=exc)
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
                "details": {
                    "dirty": dirty,
                    "file_name": open_name or None,
                    # close_and_new never closes unsaved work.
                    "allowed_policies": [] if dirty else ["close_and_new"],
                },
            }
        },
    )


def _qt() -> Any:
    """Painter's Qt classes (QCoreApplication, QEventLoop, QApplication), or None outside Painter."""
    try:
        from PySide6 import QtCore, QtWidgets  # Lazy: provided by current Painter.
    except ImportError:
        try:
            from PySide2 import QtCore, QtWidgets  # Older Painter releases.
        except ImportError:
            return None
    return SimpleNamespace(
        QCoreApplication=QtCore.QCoreApplication, QEventLoop=QtCore.QEventLoop, QApplication=QtWidgets.QApplication
    )


def _home_screen(widget: Any) -> bool:
    """Whether *widget* is Painter's Home screen.

    Painter 12 opens it as an application-modal dialog after every start and
    leaves it open; a new project opens behind it, so it waits on nothing.
    """
    try:
        return widget.objectName() == "WelcomeScreen" or widget.metaObject().className() == "Alg::WelcomeScreen"
    except Exception:  # noqa: BLE001
        return False


def _modal_dialog() -> Optional[str]:
    """The title of the dialog Painter waits on (one that blocks the rest of its window), else None."""
    qt = _qt()
    if qt is None:
        return None
    try:
        widget = qt.QApplication.activeModalWidget()
    except Exception:  # noqa: BLE001 - no application yet
        return None
    if widget is None or _home_screen(widget):
        return None
    try:
        title = printable(widget.windowTitle())
    except Exception:  # noqa: BLE001
        title = ""
    return title or "untitled"


def _event_pump() -> Any:
    """One short turn of Painter's Qt event loop; a short sleep outside Painter.

    User input waits in the queue, so that nothing the user does runs in the
    middle of the import; while a dialog is open it gets the user's input, as
    the rest of Painter does not take any then.
    """
    qt = _qt()
    if qt is None:
        return lambda: time.sleep(0.05)
    flags = getattr(qt.QEventLoop, "ProcessEventsFlag", qt.QEventLoop)

    def pump() -> None:
        dialog = _modal_dialog() is not None
        qt.QCoreApplication.processEvents(flags.AllEvents if dialog else flags.ExcludeUserInputEvents, 50)
        time.sleep(0.01)

    return pump


def _log_file() -> Path:
    """The log Painter writes, where Adobe documents it (Painter 7.2 and newer)."""
    if os.name == "nt":
        base = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local")
    elif sys.platform == "darwin":
        base = Path.home() / "Library" / "Application Support"
    else:
        base = Path.home() / ".local" / "share"
    return base / "Adobe" / "Adobe Substance 3D Painter" / "log.txt"


def _scene_failure() -> bytes:
    """The first line of _SCENE_FAILURE in the language Painter runs in, asked of the translation it loaded."""
    try:
        said = str(_qt().QCoreApplication.translate(*_SCENE_FAILURE) or "")
    except Exception:  # noqa: BLE001 - no Qt, or one without translations
        said = ""
    return (said.strip() or _SCENE_FAILURE[1]).split("\n")[0].strip().encode("utf-8", "replace")


class _PainterLog:
    """What Painter writes to its log from now on about a mesh it could not load.

    The log is not part of Painter's documented API: without it, or with other
    module names, nothing is found and the import waits for its limit.
    """

    def __init__(self) -> None:
        self.no_uvs = False
        # When Painter wrote the error, or read a mesh after it.
        self._failed_at: Optional[float] = None
        self._scene_failure = _scene_failure()
        self._importer_errors: Deque[bytes] = collections.deque(maxlen=64)
        self._scene_error = False
        self._tail = b""
        self._path = _log_file()
        try:
            self._at: Optional[int] = self._path.stat().st_size
        except OSError:
            self._at = None

    def _scene_failed(self, line: bytes) -> bool:
        """Whether *line* tells that Painter gave up on the model.

        Either it is the text of _SCENE_FAILURE, or, should Painter word it in
        another way, the second line of an error of the Scene 3D module that
        the importer did not write before: no other error there has two lines.
        """
        pending, self._scene_error = self._scene_error, False
        if b"qt:///" in line:  # one of Painter's own models
            return False
        if pending and not _LOG_PREFIX.match(line):
            return True
        importer = _IMPORTER_ERROR.fullmatch(line)
        if importer is not None:
            self._importer_errors.append(_NOT_WORDS.sub(b"", importer[1]))
            return False
        scene = _SCENE_ERROR.fullmatch(line)
        if scene is None:
            return False
        # Qt escapes the importer's text, and puts all its lines in one.
        words = _NOT_WORDS.sub(b"", scene[1])
        self._scene_error = not any(said.startswith(words) for said in self._importer_errors)
        return scene[1].strip() == self._scene_failure

    def load_failed(self) -> bool:
        """Whether Painter wrote that the load failed and has read no mesh for LOAD_FAILED_SECONDS since."""
        if self._at is None:
            return False
        now = time.monotonic()
        try:
            # Read only what was added: this runs at each turn of the wait.
            if self._path.stat().st_size > self._at:
                with self._path.open("rb") as stream:
                    stream.seek(self._at)
                    added = stream.read(_MAX_LOG_BYTES)
                self._at += len(added)
                *lines, self._tail = (self._tail + added).split(b"\n")
                for line in (line.rstrip(b"\r") for line in lines):
                    self.no_uvs = self.no_uvs or _NO_UVS.match(line) is not None
                    if self._scene_failed(line) or _LOAD_FAILED.match(line):
                        self._failed_at = now
                    elif self._failed_at is not None and _READING.match(line):
                        self._failed_at = now
        except OSError:
            pass
        return self._failed_at is not None and now - self._failed_at >= LOAD_FAILED_SECONDS


class _ProjectGone(Exception):
    """The project this import created is no longer the open one."""


class _ProjectUnconfirmed(_ProjectGone):
    """The open project cannot be identified safely."""


class _NewProject:
    """Track the project across turns of Painter's event loop."""

    def __init__(self, project: Any, model: Path) -> None:
        self._project = project
        self._model = resolved(model)
        self._uuid: Any = None
        self._gone = False
        self._listener = self._closing
        try:
            import substance_painter.event as event  # Lazy: Painter host only.

            event.DISPATCHER.connect_strong(event.ProjectAboutToClose, self._listener)
        except Exception:  # noqa: BLE001 - without events the project is never closed
            self._event = None
        else:
            self._event = event

    def _closing(self, _event: Any) -> None:
        self._gone = True

    def before_loading(self) -> None:
        # Without close events, only a UUID observed before the first event-loop
        # turn can establish continuity. A user project can use the very same mesh.
        if self._event is None:
            try:
                self._uuid = self._project.get_uuid()
            except Exception:  # noqa: BLE001 - Painter may still be loading
                self._uuid = None

    def check(self, *, loading: bool = False) -> None:
        """Only poll while loading. Require a confirmed identity for any project access."""
        if self._gone:
            raise _ProjectGone
        if loading:
            # Until Painter allows editing, the mesh path can still be empty.
            return
        if self._event is None and not self._uuid:
            raise _ProjectUnconfirmed
        try:
            opened = self._project.is_open()
            mesh = self._project.last_imported_mesh_path()
            current = resolved(Path(mesh)) if mesh else None
            uuid = self._project.get_uuid()
        except Exception as exc:  # noqa: BLE001 - unavailable host identity
            raise _ProjectUnconfirmed from exc
        if not uuid or current is None or self._model is None:
            raise _ProjectUnconfirmed
        if self._gone or current != self._model or not opened:
            raise _ProjectGone
        if self._uuid is None:
            # Close events cover loading, when Painter may still change the UUID.
            self._uuid = uuid
        elif self._uuid != uuid:
            raise _ProjectGone

    def close(self) -> bool:
        """Close the project (it holds nothing of the user's); whether no project is open afterwards."""
        self.check()
        if self._event is not None:
            pump = _event_pump()
            until = time.monotonic() + CLOSE_SECONDS
            try:
                self._project.close()
                while self._project.is_open() and time.monotonic() < until:
                    pump()
            except Exception:  # noqa: BLE001 - Painter refuses while it holds the project locked
                pass
        try:
            return not self._project.is_open()
        except Exception:  # noqa: BLE001
            return False

    def forget(self) -> None:
        if self._event is None:
            return
        try:
            self._event.DISPATCHER.disconnect(self._event.ProjectAboutToClose, self._listener)
        except Exception:  # noqa: BLE001 - a listener left behind only clears its own flag
            pass


def _wait_until_loaded(
    project: Any, created: _NewProject, textureset: Any, until: float, log: _PainterLog
) -> Optional[str]:
    """None once the new project can be edited and its texture sets read; else ``closed`` when
    Painter closed it, ``failed`` when it logged that it could not load the mesh, or ``timeout`` when
    it still loads at *until*. Raises when another project has taken its place.

    The tool runs inside the dispatcher's Qt timer slot. Qt does not re-enter a
    timer slot, so turning the event loop here runs no other queued tool.
    """
    pump = _event_pump()
    while True:
        ready = False
        try:
            if not project.is_open():
                return "closed"
            ready = project.is_in_edition_state()
        except Exception:  # noqa: BLE001 - Painter raises plain errors while the mesh is still loading
            pass
        created.check(loading=not ready)
        if ready:
            try:
                textureset.all_texture_sets()
                return None
            except Exception:  # noqa: BLE001 - as above
                pass
        if log.load_failed():
            return "failed"
        if time.monotonic() >= until:
            return "timeout"
        pump()


def _remove_on_quit(folder: Path) -> None:
    """Remove *folder* when Painter quits.

    Painter ends without running Python's atexit handlers (checked on Painter
    12.2); Qt's aboutToQuit comes after Painter has asked to save the project.
    """
    remove = functools.partial(shutil.rmtree, str(folder), True)
    atexit.register(remove)
    qt = _qt()
    try:
        qt.QCoreApplication.instance().aboutToQuit.connect(remove)
    except Exception:  # noqa: BLE001 - outside Painter, no Qt application
        pass


def _keep(textures: Dict[str, Path]) -> Dict[str, Path]:
    """Copies of *textures* that stay until Painter quits.

    Painter may read an imported image only after the import has returned (on
    Painter 12.2, at the next tool call or when the project is saved), and the
    caller deletes its download folder once the import returns. A project
    whose images are gone cannot be saved, so Painter is given copies.
    """
    global _kept
    if _kept is None or not _kept.is_dir():
        _kept = Path(tempfile.mkdtemp(prefix="meshy-dcc-painter-textures-"))
        _remove_on_quit(_kept)
    folder = Path(tempfile.mkdtemp(dir=str(_kept)))
    copies: Dict[str, Path] = {}
    try:
        for role, path in textures.items():
            copies[role] = folder / f"{role}{path.suffix.lower()}"
            shutil.copyfile(str(path), str(copies[role]))
    except Exception as exc:
        shutil.rmtree(str(folder), ignore_errors=True)
        raise RuntimeError(reason(exc, *textures.values(), *copies.values(), folder, _kept)) from None
    return copies


def _texture_layers(
    created: _NewProject,
    texture_sets: Sequence[Any],
    textures: Dict[str, Path],
    material_mode: str,
    label: str,
    warnings: List[ImportWarning],
    deadline: float,
) -> List[Dict[str, Any]]:
    """Import the listed textures and add one fill layer to every texture set; problems are warnings,
    except that the project is no longer the one the import created."""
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
        created.check()
        if time.monotonic() > deadline:
            raise TimeoutError(f"the import ran out of time after {len(layers)} of the texture set stacks")

    try:
        in_time()
        usable = _keep(usable)
        sources = {}
        for role, path in usable.items():
            in_time()
            imported = resource.import_project_resource(
                str(path), resource.Usage.TEXTURE, name=f"{name}_{role}", group=name
            )
            created.check()
            sources[role] = imported.identifier()
        for texture_set in texture_sets:
            created.check()
            for stack in texture_set.all_stacks():
                in_time()
                channels = {}
                for role in sources:
                    channel_name, channel_format = CHANNELS[role]
                    channel = getattr(textureset.ChannelType, channel_name)
                    created.check()
                    if not stack.has_channel(channel):
                        created.check()
                        stack.add_channel(channel, getattr(textureset.ChannelFormat, channel_format))
                    channels[role] = channel
                created.check()
                position = layerstack.InsertPosition.from_textureset_stack(stack)
                created.check()
                layer = layerstack.insert_fill(position)
                created.check()
                layer.set_name(label)
                created.check()
                layer.active_channels = set(channels.values())
                for role, channel in channels.items():
                    created.check()
                    layer.set_source(channel, sources[role])
                created.check()
                layers.append(
                    {"texture_set": texture_set_name(texture_set), "layer": label, "channels": sorted(channels)}
                )
    except _ProjectGone:
        raise
    except Exception as exc:  # noqa: BLE001 - the project exists; the textures are reported
        # Painter reads the copies (usable, once kept); an error may quote them or the originals.
        given = [*textures.values(), *usable.values()]
        folders = {path.parent for path in given} | ({_kept} if _kept is not None else set())
        said = reason(exc, *given, *folders)
        reached = f" reached only {len(layers)} texture set stack(s)" if layers else " could not be applied"
        warnings.append(
            _warning(
                ImportWarningCode.MATERIAL_FALLBACK,
                f"The project was created, but the listed textures{reached}: {said}",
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
