"""Import a model file into the open TouchDesigner project.

``touchdesigner_scripting__import_model`` takes either the older ``path``,
``parent_path`` and ``name``, or a standard scene import request
(``descriptor`` with file variants, ``material_mode``, ``placement``,
``extra`` ...). Both create TouchDesigner's own importer component (glTF In,
FBX or USD COMP) and pulse Import; see :mod:`meshy_dcc_touchdesigner.meshy_ops`.

The importer components keep reading the file their ``file`` parameter names,
so for a standard request the model is first copied into a folder of the
project (``<project folder>/imports/<name>/``) together with the files it
needs: the buffers and images a glTF or GLB refers to, the images an FBX names
and its ``.fbm`` folder, and the textures the request lists. The component
reads that copy, so the project keeps working after the original file is
deleted. Only local files are copied: nothing on a network share or behind a
link to one is opened, a link in the model's folder must stay inside it, the
``.fbm`` folder is listed without following any link in it (a link there is
copied only when the FBX names it), and a texture must be an image file. An
FBX that names a texture on a network share or another host is refused, since
TouchDesigner would open it. A component name already taken gets a numbered
one. The project's cook rate, real-time mode and root timeline are kept; an
importer that changes them is undone and reported.
"""

from __future__ import annotations

import os
import re
import shutil
import stat
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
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
from meshy_dcc_core.skill import skill_error, skill_exception, skill_success

from meshy_dcc_touchdesigner.install_lifecycle import integration_root
from meshy_dcc_touchdesigner.meshy_ops import (
    DEFAULT_PARENT,
    IMPORTERS,
    MeshyModelError,
    _check_model,
    _gltf_document,
    _inspect,
    _link_reaches_network,
    _model_file,
    _network_path,
    _operator,
    _par,
    _pulse_import,
    _td,
    import_meshy_model,
)
from meshy_dcc_touchdesigner.operations import operator_summary

STANDARD_KEYS = ("descriptor", "material_mode", "placement", "target_collection", "skip_existing", "extra")
LEGACY_KEYS = ("path", "parent_path", "name")
IMPORT_FOLDER = "imports"
_MAX_NAME = 64
# The standard request copies the model into the project before importing it.
# A loose USD layer names its sublayers and textures by relative path, which
# that copy would not carry; a USDZ package holds its own.
_STANDARD_SUFFIXES = (".glb", ".gltf", ".fbx", ".usdz")
_TIMELINE = (("project", "cookRate"), ("project", "realTime"), ("time", "rate"), ("time", "start"), ("time", "end"))
# The images a material can name. A texture the request lists, a file an FBX
# names and an entry of its .fbm folder are copied only when they are one of these.
TEXTURE_SUFFIXES = frozenset(
    (".png", ".jpg", ".jpeg", ".webp", ".tif", ".tiff", ".bmp", ".tga", ".exr", ".hdr", ".dds", ".ktx2")
)
_MAX_COMPANIONS = 1000
_FBX_CHUNK = 8 * 1024 * 1024
_MAX_NAME_BYTES = 1024
_FBX_IMAGE = re.compile(rb"\.(?:png|jpe?g|webp|tiff?|bmp|tga|exr|hdr|dds|ktx2)", re.IGNORECASE)
# What ends a file name stored in an FBX: control bytes (the length before a
# binary FBX string) and the double quotes around an ASCII FBX string. An
# apostrophe is part of a name.
_NAME_STOPS = frozenset(range(32)) | {ord('"')}
# A Windows reparse point that stands for another path (a junction, a symbolic link) has this bit
# in its tag; a cloud placeholder such as a OneDrive file does not.
_NAME_SURROGATE = 0x20000000
# An entry of a glTF In COMP's Animation menu is Walk:animation1, numbered from 0 in the file's order.
_MENU_NUMBER = re.compile(r":animation(\d+)\Z")
# The entry TouchDesigner adds to play no animation.
_NO_ANIMATION = "None:animation"


def run_import_tool(**arguments: Any) -> Dict[str, Any]:
    """The tool entry: a standard request, or the older path, parent_path and name."""
    if any(key in arguments for key in STANDARD_KEYS):
        return import_to_scene(arguments)
    if not arguments.get("path"):
        return skill_error("Model import failed.", "path or descriptor is required", code="invalid_arguments")
    try:
        result = import_meshy_model(
            arguments.get("path"),
            parent_path=arguments.get("parent_path", DEFAULT_PARENT),
            name=arguments.get("name"),
        )
    except MeshyModelError as exc:
        return skill_error("Model import failed.", str(exc), code=exc.code, possible_solutions=exc.solutions or None)
    except Exception as exc:
        return skill_exception(exc, message="Model import failed.", include_traceback=False)
    return skill_success(
        f"Imported {result['format']} model as {result['operator']['path']}.",
        imported_nodes=[result["operator"]["path"]],
        warnings=[],
        **result,
    )


# ── the standard request ──────────────────────────────────────────────────────


def _exception_name(exc: BaseException) -> str:
    """The class name of *exc*; a lower-case one gets its module: struct.error is StructError."""
    kind = type(exc)
    if kind.__module__ in ("struct", "zlib", "socket") and kind.__name__.islower():
        return kind.__module__.capitalize() + kind.__name__.capitalize()
    return kind.__name__


def _failed(
    message: str,
    code: str,
    warnings: Optional[List[ImportWarning]] = None,
    *,
    exc: Optional[Exception] = None,
    **context: Any,
) -> Dict[str, Any]:
    result = ImportToSceneResult(success=False, warnings=list(warnings or []), error_message=message)
    name = _exception_name(exc) if exc is not None else ""
    meta = {"dcc.error": {"type": name}} if re.fullmatch(r"[A-Z][A-Za-z0-9_]{1,47}", name) else None
    return skill_error(message, code, _meta=meta, **context, **result.to_dict())


def _importable(variant: AssetFileVariant) -> bool:
    suffix = Path(variant.local_path).suffix.lower()
    return suffix in _STANDARD_SUFFIXES and variant.format.lower() in ("unknown", IMPORTERS[suffix][0])


def _animated(extra: Dict[str, Any]) -> bool:
    """Whether the request says that the model has animations."""
    said = extra.get("animation")
    return said is True or (said is not False and bool(extra.get("animation_names")))


def _pick_variant(variants: List[AssetFileVariant], animated: bool) -> Optional[AssetFileVariant]:
    """The preferred importable variant, else the first importable one; a GLB or glTF when *animated*."""
    if animated:
        variants = [variant for variant in variants if Path(variant.local_path).suffix.lower() in (".glb", ".gltf")]
    for variant in variants:
        if variant.preferred and _importable(variant):
            return variant
    return next((variant for variant in variants if _importable(variant)), None)


def _unapplied(arguments: Dict[str, Any], extra: Dict[str, Any]) -> List[ImportWarning]:
    hints = {
        "material_mode": (
            arguments.get("material_mode") not in (None, MaterialMode.AS_AUTHORED),
            "TouchDesigner builds the materials the file has",
        ),
        "placement": (bool(arguments.get("placement")), "the component is created at its default place"),
        "target_collection": (bool(arguments.get("target_collection")), f"the component is created in {DEFAULT_PARENT}"),
        "skip_existing": (
            bool(arguments.get("skip_existing")),
            "TouchDesigner cannot tell whether the asset is already in the project",
        ),
    }
    warnings = [
        ImportWarning(code=ImportWarningCode.UNSUPPORTED_FEATURE, message=f"{name} was ignored: {reason}")
        for name, (given, reason) in hints.items()
        if given
    ]
    return warnings


def _imported_animations(comp: Any, names: List[str]) -> Optional[List[str]]:
    """Which of the file's animations the component's Animation menu offers, or None when it has no menu.

    *names* holds one entry for each animation in the file, empty for one without a name.
    """
    menu = getattr(_par(comp, "animation"), "menuNames", None)
    if not isinstance(menu, (list, tuple)):
        return None
    entries = [str(entry) for entry in menu if entry != _NO_ANIMATION]
    numbers = [_MENU_NUMBER.search(entry) for entry in entries]
    if all(number and int(number[1]) < len(names) for number in numbers):
        # By number, since the menu leaves colons out of the name.
        arrived = {int(number[1]) for number in numbers}
        return [name for index, name in enumerate(names) if name and index in arrived]
    return [name for name in names if name and name in entries]


def _numbered(names: List[str]) -> List[str]:
    """*names* with their count in front, so that animations with the same name differ."""
    seen: Dict[str, int] = {}
    numbered = []
    for name in names:
        seen[name] = seen.get(name, 0) + 1
        numbered.append(f"{seen[name]} {name}")
    return numbered


def _check_animations(imported: List[str], extra: Dict[str, Any]) -> Tuple[Dict[str, Any], List[ImportWarning]]:
    """Core's comparison, which looks at different names only, counting animations with the same name one by one."""
    names = extra.get("animation_names")
    expected = {} if names is None else {"animation_names": _numbered(names)}
    fields, warnings = check_imported_animations(_numbered(imported), expected)
    return {**fields, "imported_animations": imported}, warnings


def _component_name(text: str, taken: set) -> str:
    """A TouchDesigner operator name from *text*, numbered when it is taken."""
    base = re.sub(r"[^A-Za-z0-9_]+", "_", text).strip("_") or "model"
    if base[0].isdigit():
        base = "model_" + base
    base = base[: _MAX_NAME - 4]
    name, number = base, 1
    while name in taken:
        number += 1
        name = f"{base}_{number}"
    return name


def _inside_application(folder: str) -> bool:
    """Whether *folder* is inside TouchDesigner's own installation (on macOS, an application bundle)."""
    real = Path(os.path.realpath(folder))
    parts = [part.lower() for part in real.parts]
    if any(part.endswith(".app") and following == "contents" for part, following in zip(parts, parts[1:])):
        return True
    try:
        install = str(getattr(getattr(_td(), "app", None), "installFolder", "") or "")
    except Exception:
        install = ""
    if not install or not os.path.isabs(install):
        return False
    root = Path(os.path.realpath(install))
    return real == root or root in real.parents


def _project_folder() -> Tuple[Path, Optional[ImportWarning]]:
    """Where the copies go: the project's folder, else the adapter's own folder."""
    try:
        folder = str(getattr(_td().project, "folder", "") or "")
    except Exception:
        folder = ""
    if (
        folder
        and os.path.isabs(folder)
        and os.path.isdir(folder)
        and os.access(folder, os.W_OK)
        and not _inside_application(folder)
    ):
        return Path(folder) / IMPORT_FOLDER, None
    return integration_root() / IMPORT_FOLDER, ImportWarning(
        code=ImportWarningCode.UNKNOWN,
        message="The project has no folder it can write to, so the model was copied to the "
        "TouchDesigner adapter's imports folder; save the project to keep it with the project.",
    )


def _within(path: Path, folder: Path) -> bool:
    return path == folder or folder in path.parents


def _remote(path: Path) -> bool:
    """A network path, or a link on the way to one; read without opening anything."""
    text = str(path)
    return _network_path(text) or _link_reaches_network(text)


def _placed(folder: Path, source: Path, suffixes: Optional[frozenset], anywhere: bool) -> Optional[Tuple[Path, Path]]:
    """(the file to copy, where it goes in the copy folder) for *source*, or None when it is not copied.

    Nothing is opened before the path is known to be local. A file in the model's folder keeps its
    place there and must still be inside the folder once links are followed. A file elsewhere, which
    only a listed texture may be (*anywhere*), goes next to the model copy and must not be a link.
    """
    if "\x00" in str(source):
        return None
    if suffixes is not None and source.suffix.lower() not in suffixes:
        return None
    if not source.is_absolute() or _remote(source):
        return None
    real = Path(os.path.realpath(source))
    if suffixes is not None and real.suffix.lower() not in suffixes:
        return None
    lexical = Path(os.path.normpath(source))
    real_folder = Path(os.path.realpath(folder))
    if _within(lexical, folder):
        if not _within(real, real_folder):
            return None
        relative = lexical.relative_to(folder)
    elif _within(real, real_folder):
        relative = real.relative_to(real_folder)
    elif anywhere and not os.path.islink(lexical):
        relative = Path(lexical.name)
    else:
        return None
    if not relative.parts or not real.is_file():
        return None
    return real, relative


def _fbx_texture_names(model: Path) -> List[str]:
    """The image file names an FBX stores (binary or ASCII), as written."""
    names: Dict[str, None] = {}
    tail = b""
    with model.open("rb") as stream:
        while len(names) < _MAX_COMPANIONS:
            chunk = stream.read(_FBX_CHUNK)
            if not chunk:
                break
            data = tail + chunk
            for match in _FBX_IMAGE.finditer(data):
                begin, floor = match.start(), max(0, match.start() - _MAX_NAME_BYTES)
                while begin > floor and data[begin - 1] not in _NAME_STOPS:
                    begin -= 1
                try:
                    names[data[begin : match.end()].decode("utf-8")] = None
                except UnicodeDecodeError:
                    continue
            tail = data[-(_MAX_NAME_BYTES + 16) :]
    return list(names)[:_MAX_COMPANIONS]


def _fbx_candidates(model: Path) -> List[Path]:
    """Where the FBX's images would be in its folder: the relative path it names, and the bare name."""
    candidates = []
    for name in _fbx_texture_names(model):
        written = name.replace("\\", "/")
        bare = written.rsplit("/", 1)[-1]
        if not written.startswith("/") and not re.match(r"^[A-Za-z]:", written):
            candidates.append(model.parent / written)
        if bare not in ("", ".", ".."):
            candidates.append(model.parent / bare)
    return candidates


def _is_link(entry: "os.DirEntry[str]") -> bool:
    """A symbolic link, or on Windows a junction or other name surrogate, read from the entry itself."""
    if entry.is_symlink():
        return True
    try:
        tag = getattr(entry.stat(follow_symlinks=False), "st_reparse_tag", 0)
    except OSError:
        return True
    return bool(tag & _NAME_SURROGATE)


def _link_at(path: Path) -> bool:
    """Whether *path* itself is a link or, on Windows, a junction or other name surrogate; nothing is followed."""
    try:
        status = os.lstat(path)
    except (OSError, ValueError):
        return False
    return stat.S_ISLNK(status.st_mode) or bool(getattr(status, "st_reparse_tag", 0) & _NAME_SURROGATE)


def _fbm_entries(fbm: Path) -> Tuple[List[Path], List[Path]]:
    """(the files in an FBX's .fbm folder and its subfolders, the links there), following no link.

    Looking at where a link leads (even to ask whether it is a folder) already contacts the remote
    host when it leads to a network share, so a link is never looked through: it is only listed.
    """
    files: List[Path] = []
    links: List[Path] = []
    pending = [fbm]
    while pending:
        folder = pending.pop(0)
        try:
            with os.scandir(folder) as listing:
                entries = sorted(listing, key=lambda entry: entry.name)
        except OSError:
            continue
        for entry in entries:
            path = folder / entry.name
            if _is_link(entry):
                links.append(path)
            elif entry.is_dir(follow_symlinks=False):
                pending.append(path)
            else:
                files.append(path)
    return files, links


def _companion_files(model: Path, textures: Any) -> Tuple[List[Tuple[Path, Path]], List[str], List[str]]:
    """(source, path inside the copy folder) for the files the importer reads next to the model,
    the listed texture channels that are not copied, and the links in the .fbm folder left out."""
    folder = model.parent
    chosen: Dict[str, Tuple[Path, Path]] = {model.name.lower(): (model, Path(model.name))}

    def add(source: Path, suffixes: Optional[frozenset], anywhere: bool = False) -> bool:
        """Copy *source*; False when it may not be copied (a name already taken is not a refusal)."""
        placed = _placed(folder, source, suffixes, anywhere)
        if placed is None:
            return False
        key = placed[1].as_posix().lower()
        # Never overwrite a file the model itself reads.
        if key not in chosen and len(chosen) <= _MAX_COMPANIONS:
            chosen[key] = placed
        return True

    suffix = model.suffix.lower()
    fbm_links: List[Path] = []
    if suffix in (".glb", ".gltf"):
        document = _gltf_document(model)
        for section in ("buffers", "images"):
            for item in document.get(section) or []:
                uri = item.get("uri") if isinstance(item, dict) else None
                if isinstance(uri, str) and not uri.startswith("data:"):
                    add(folder / unquote(uri), None)
    if suffix == ".fbx":
        fbm = folder / f"{model.stem}.fbm"
        if not _remote(fbm) and not _link_at(fbm) and fbm.is_dir():
            files, fbm_links = _fbm_entries(fbm)
            for path in files:
                add(path, TEXTURE_SUFFIXES)
        for candidate in _fbx_candidates(model):
            add(candidate, TEXTURE_SUFFIXES)
    refused = []
    if isinstance(textures, dict):
        for channel, value in textures.items():
            if not (isinstance(value, str) and value and add(Path(value), TEXTURE_SUFFIXES, anywhere=True)):
                refused.append(str(channel))
    # A link the FBX names is still copied by that name when it stays inside the model's folder.
    skipped = [link.relative_to(folder).as_posix() for link in fbm_links]
    skipped = [link for link in skipped if link.lower() not in chosen]
    del chosen[model.name.lower()]
    return sorted(chosen.values(), key=lambda item: item[1].as_posix()), refused, skipped


def _copy_folder(base: Path, name: str) -> Path:
    """A new folder for one import, numbered when anything (a dangling link too) has the name."""
    base.mkdir(parents=True, exist_ok=True)
    for number in range(1, 10_000):
        target = base / (name if number == 1 else f"{name}_{number}")
        if os.path.lexists(target):
            continue
        try:
            target.mkdir()
        except FileExistsError:
            continue
        return target
    raise OSError(f"no free folder name for {name} in {base}")


def _copy_model(model: Path, textures: Any, base: Path, name: str) -> Tuple[Path, Path, int, List[str], List[str]]:
    """Copy the model and its companion files into a new folder.

    Returns (folder, model copy, files copied, listed texture channels not copied, .fbm links left out).
    """
    companions, refused, skipped = _companion_files(model, textures)
    target = _copy_folder(base, name)
    try:
        copy = target / model.name
        shutil.copy2(model, copy)
        for source, relative in companions:
            destination = target / relative
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, destination)
    except BaseException:
        shutil.rmtree(target, ignore_errors=True)
        raise
    return target, copy, 1 + len(companions), refused, skipped


def _built_geometry(readback: Dict[str, Any]) -> bool:
    """Whether a mesh came in with points or primitives (or one whose counts TouchDesigner does not give).

    A readback cut short may not have reached the meshes, so it never counts as empty.
    """
    for item in readback.get("geometry") or []:
        for mesh in item.get("meshes") or []:
            points, primitives = mesh.get("points"), mesh.get("primitives")
            if points is None and primitives is None:
                return True
            if (points or 0) > 0 or (primitives or 0) > 0:
                return True
    return bool(readback.get("truncated"))


def _copied_texture(copy: Path, name: str) -> bool:
    """Whether the folder of the model *copy* holds *name*: as the FBX names it, by its bare name, or
    by its bare name in the copy's ``.fbm`` folder."""
    written = name.replace("\\", "/")
    bare = written.rsplit("/", 1)[-1]
    candidates = [bare, f"{copy.stem}.fbm/{bare}"] if bare else []
    if not written.startswith("/") and not re.match(r"^[A-Za-z]:", written) and ".." not in written.split("/"):
        candidates.append(written)
    return any(candidate and (copy.parent / candidate).is_file() for candidate in candidates)


def _textures_outside(comp: Any, copy: Path) -> List[str]:
    """Textures an FBX COMP read from outside the folder of the model *copy* and has no copy of, from
    its texture_info table.

    TouchDesigner reads a texture at the absolute path an FBX gives while that file exists, and the
    file of the same name next to the FBX or in its ``.fbm`` folder once it is gone; a texture copied
    there is not missing.
    """
    folder = copy.parent
    try:
        info = comp.op("touchTextures/texture_info")
        rows = [[str(getattr(cell, "val", cell)).strip() for cell in row] for row in info.rows()]
    except Exception:
        return []
    header = [cell.lower() for cell in rows[0]] if rows else []
    if "texture_name" not in header or "external_file_path" not in header:
        return []
    name_at, path_at = header.index("texture_name"), header.index("external_file_path")
    imported_at = header.index("imported") if "imported" in header else None
    real_folder = Path(os.path.realpath(folder))
    outside = []
    for row in rows[1:]:
        if len(row) <= max(name_at, path_at):
            continue
        name = row[name_at].replace("\\", "/").rsplit("/", 1)[-1] or row[name_at]
        source = row[path_at]
        if not source:
            missing = imported_at is None or len(row) <= imported_at or row[imported_at] in ("", "0")
            if missing:
                outside.append(name)
            continue
        path = Path(os.path.normpath(source))
        if _within(path, folder):
            continue
        if not path.is_absolute() or _remote(path) or not _within(Path(os.path.realpath(path)), real_folder):
            if not _copied_texture(copy, row[name_at]):
                outside.append(name)
    return outside


def _timeline_owners() -> Dict[str, Any]:
    owners: Dict[str, Any] = {}
    try:
        td = _td()
        owners["project"] = getattr(td, "project", None)
        root = td.op("/")
        owners["time"] = getattr(root, "time", None) if root is not None else None
    except Exception:
        pass
    return owners


def _timeline_snapshot(owners: Dict[str, Any]) -> Dict[Tuple[str, str], Any]:
    snapshot = {}
    for owner, attribute in _TIMELINE:
        target = owners.get(owner)
        if target is None:
            continue
        try:
            snapshot[(owner, attribute)] = getattr(target, attribute)
        except Exception:
            continue
    return snapshot


def _restore_timeline(owners: Dict[str, Any], before: Dict[Tuple[str, str], Any]) -> List[ImportWarning]:
    """Put back the cook rate, real-time mode and root timeline an importer changed."""
    changed = []
    for (owner, attribute), value in before.items():
        target = owners[owner]
        try:
            now = getattr(target, attribute)
        except Exception:
            continue
        if now == value:
            continue
        try:
            setattr(target, attribute, value)
            changed.append(f"{owner}.{attribute} {now} -> {value} (restored)")
        except Exception:
            changed.append(f"{owner}.{attribute} {value} -> {now} (could not restore)")
    if not changed:
        return []
    return [
        ImportWarning(
            code=ImportWarningCode.UNSUPPORTED_FEATURE,
            message="The importer changed project timing: " + "; ".join(changed),
        )
    ]


def import_to_scene(arguments: Dict[str, Any]) -> Dict[str, Any]:
    """Import the file an ImportToSceneRequest names and return an ImportToSceneResult."""
    try:
        return _import_to_scene(arguments)
    except Exception as exc:  # noqa: BLE001 - host errors outside the known failure paths
        return _failed("The model import failed unexpectedly", "import_failed", exc=exc)


def _import_to_scene(arguments: Dict[str, Any]) -> Dict[str, Any]:
    mixed = sorted(key for key in LEGACY_KEYS if key in arguments)
    if mixed:
        return _failed(f"Pass either descriptor or {' and '.join(mixed)}, not both", "invalid_arguments")
    if arguments.get("descriptor") is None:
        return _failed("descriptor is required", "invalid_descriptor")
    try:
        desc = AssetDescriptor.from_dict(arguments["descriptor"])
        desc.validate()
    except (AssetImportValidationError, AttributeError, KeyError, TypeError, ValueError) as exc:
        return _failed(f"Invalid AssetDescriptor: {exc}", "invalid_descriptor", exc=exc)
    extra = {} if arguments.get("extra") is None else arguments["extra"]
    if not isinstance(extra, dict):
        return _failed("extra must be an object", "invalid_arguments")
    names = extra.get("animation_names")
    if not isinstance(names, list) or not all(isinstance(name, str) for name in names):
        extra = {key: value for key, value in extra.items() if key != "animation_names"}
    animated = _animated(extra)
    variant = _pick_variant(list(desc.variants), animated)
    if variant is None:
        formats = sorted({variant.format for variant in desc.variants})
        if animated and _pick_variant(list(desc.variants), False) is not None:
            return _failed(f"An animated model must be a GLB or glTF, not {', '.join(formats)}", "unsupported_format")
        supported = ", ".join(sorted(IMPORTERS[suffix][0] for suffix in _STANDARD_SUFFIXES))
        return _failed(f"TouchDesigner imports {supported}, not {', '.join(formats)}", "unsupported_format")

    warnings = _unapplied(arguments, extra)
    try:
        model = _model_file(variant.local_path)
        if model.suffix.lower() not in _STANDARD_SUFFIXES:
            # A link named like a standard file that leads to a loose USD layer.
            raise MeshyModelError(
                "unsupported_format", f"{Path(variant.local_path).name} leads to {model.name}, a loose USD layer"
            )
        model_format, op_type = IMPORTERS[model.suffix.lower()]
        if animated and op_type != "gltfinCOMP":
            # A link named .glb can lead to another format.
            raise MeshyModelError("unsupported_format", f"An animated model must be a GLB or glTF, not {model_format}")
        _check_model(model)
        file_animations = _gltf_document(model).get("animations") or [] if op_type == "gltfinCOMP" else []
        if extra.get("animation") is False and (file_animations or op_type != "gltfinCOMP"):
            warnings.append(
                ImportWarning(
                    code=ImportWarningCode.UNSUPPORTED_FEATURE,
                    message="extra.animation false was ignored: the importer reads the animation the file has",
                )
            )
        parent = _operator(DEFAULT_PARENT, code="parent_not_found")
        if not callable(getattr(parent, "create", None)):
            raise MeshyModelError("parent_not_found", f"{DEFAULT_PARENT} is not a component that can hold operators")
    except MeshyModelError as exc:
        return _failed(str(exc), exc.code, warnings, exc=exc)

    label = str((desc.extra or {}).get("display_name") or desc.asset_id or model.stem)
    name = _component_name(label, {str(getattr(child, "name", "")) for child in getattr(parent, "children", ())})
    base, folder_warning = _project_folder()
    if folder_warning is not None:
        warnings.append(folder_warning)
    try:
        folder, copy, copied, refused, skipped = _copy_model(model, (desc.extra or {}).get("textures"), base, name)
    except (OSError, MeshyModelError) as exc:
        return _failed(f"Could not copy {model.name} into the project: {exc}", "copy_failed", warnings, exc=exc)
    if refused:
        warnings.append(
            ImportWarning(
                code=ImportWarningCode.MISSING_TEXTURES,
                message=f"descriptor.extra.textures {', '.join(refused)} not copied: only a local image file "
                "is copied, never one on a network share or a link that leaves the model's folder",
            )
        )
    if skipped:
        warnings.append(
            ImportWarning(
                code=ImportWarningCode.MISSING_TEXTURES,
                message=f"{len(skipped)} link(s) in the .fbm folder were not followed, so what they lead to "
                f"was not copied: {', '.join(skipped[:20])}{' ...' if len(skipped) > 20 else ''}",
            )
        )

    owners = _timeline_owners()
    before = _timeline_snapshot(owners)
    comp = None
    try:
        comp = parent.create(op_type, name)
        file_parameter = _par(comp, "file")
        if file_parameter is None:
            raise MeshyModelError("importer_unavailable", f"{op_type} has no file parameter")
        file_parameter.val = str(copy)
        pulse = _pulse_import(comp)
        readback = _inspect(comp)
        file_names = [str(item.get("name") or "") for item in file_animations]
        imported_animations = _imported_animations(comp, file_names)
    except Exception as exc:
        warnings.extend(_restore_timeline(owners, before))
        if comp is not None:
            try:
                comp.destroy()
            except Exception:
                pass
        shutil.rmtree(folder, ignore_errors=True)
        code = exc.code if isinstance(exc, MeshyModelError) else "import_failed"
        return _failed(f"TouchDesigner could not import {model.name}: {exc}", code, warnings, exc=exc)
    warnings.extend(_restore_timeline(owners, before))

    if not _built_geometry(readback):
        try:
            comp.destroy()
        except Exception:
            pass
        shutil.rmtree(folder, ignore_errors=True)
        return _failed(f"Import finished but {op_type} built no geometry from {model.name}", "nothing_imported", warnings)
    if readback["unresolved"]:
        warnings.append(
            ImportWarning(
                code=ImportWarningCode.MISSING_TEXTURES,
                message=f"{len(readback['unresolved'])} material map(s) did not resolve to a texture",
            )
        )
    outside = _textures_outside(comp, copy) if op_type == "fbxCOMP" else []
    if outside:
        warnings.append(
            ImportWarning(
                code=ImportWarningCode.MISSING_TEXTURES,
                message=f"{len(outside)} texture(s) are missing, or were read from outside the copy in the "
                f"project and will be missing once those files are gone: {', '.join(outside)}",
            )
        )
    animation_fields: Dict[str, Any] = {}
    if op_type == "gltfinCOMP" and imported_animations is not None:
        animation_fields, animation_warnings = _check_animations(imported_animations, extra)
        warnings.extend(animation_warnings)
    path = str(comp.path)
    result = ImportToSceneResult(
        success=True,
        imported_nodes=[path],
        warnings=warnings,
        extra={
            "asset_id": desc.asset_id,
            "operator": operator_summary(comp),
            "file": str(copy),
            "copied_files": copied,
            "format": model_format,
            "importer": {"type": op_type, "pulse": pulse},
            "readback": readback,
            **animation_fields,
        },
    )
    return skill_success(
        f"Imported {model_format} model as {path}.",
        prompt="Use touchdesigner_scripting__inspect_operator or meshy_touchdesigner__inspect_model to read it back.",
        **result.to_dict(),
    )


__all__ = ["STANDARD_KEYS", "import_to_scene", "run_import_tool"]
