"""Import a model into the scene open in the Cinema 4D GUI.

``import_model`` takes Core's standard ``ImportToSceneRequest`` (``descriptor``,
``material_mode``, ``placement``, ``target_collection``, ``skip_existing``,
``extra``) and returns an ``ImportToSceneResult``.

The file a caller passes may sit in a download folder that is deleted as soon
as the import returns, and Cinema 4D's FBX and OBJ importers keep texture
paths rather than the pictures. So before anything reaches Cinema 4D the model
is copied to a folder that stays:

* next to a saved document: ``<document folder>/tex/meshy_imports/<asset>-<id>/``
  (``tex`` is where Cinema 4D looks for a document's textures);
* for an unsaved document: the connector's data folder
  (``MESHY_DCC_C4D_IMPORT_DIR``, else ``<Meshy DCC data folder>/c4d/imports``),
  with a warning, since such a document has no folder of its own yet.

What is copied: the model and every picture in ``descriptor.extra.textures``;
for FBX and OBJ also the pictures and material files beside the model (and in
a ``textures``/``tex``/``images``/``maps``/``<name>.fbm`` folder next to it)
and the pictures an OBJ's MTL names. A GLB carries its own textures. Earlier
copies under the destination folder are never copied again.
Cinema 4D then merges the copy, so nothing in the scene points into the
download folder.

Only files inside the model's folder are taken from what the model and its MTL
name: a reference that leaves the folder (an absolute path elsewhere, ``..``
past the folder, a symbolic link out of it) or that is not a picture is never
read or copied. A file never overwrites another in the copy.

Nothing on a network share is opened, and no path with a NUL byte reaches the
file system: a UNC or device path (``\\\\server\\share``, ``//server``,
``\\\\?\\``, ``\\\\.\\``), a URL, a drive mapped to a share, or a link to one is
refused before anything resolves or stats it (on Windows, opening such a path
already authenticates to the remote host). The copied OBJ and MTL keep no
such reference, so Cinema 4D does not open it either. The folders beside the
model are listed without following a link or junction, and a listed texture
may not be a link.

A GLB or FBX names its files inside a binary the connector does not rewrite,
so the copy Cinema 4D will merge is read first: a GLB buffer or image outside
the model's folder or on another host, or an FBX texture or video path on a
network share or another host, refuses the import with ``external_reference``
before Cinema 4D opens it; a GLB or FBX that cannot be read whole is
``model_unreadable``.
"""

from __future__ import annotations

import json
import logging
import os
import posixpath
import re
import shutil
import struct
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path, PureWindowsPath
from typing import Any, BinaryIO, Iterator, Mapping, Optional
from urllib.parse import unquote, urlsplit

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

from ..bridge import _is_link_or_reparse
from .transport import SceneTransport, TransportError

logger = logging.getLogger(__name__)

#: Formats this connector declares, most preferred first.
FORMATS = ("glb", "fbx", "obj")
MAX_FILE_SIZE_MB = 1024
MODEL_EXTENSIONS = {".glb": "glb", ".fbx": "fbx", ".obj": "obj"}
TEXTURE_EXTENSIONS = {
    ".bmp",
    ".dds",
    ".exr",
    ".gif",
    ".hdr",
    ".jpeg",
    ".jpg",
    ".png",
    ".psd",
    ".tga",
    ".tif",
    ".tiff",
    ".webp",
}
SIDECAR_EXTENSIONS = TEXTURE_EXTENSIONS | {".mtl"}
TEXTURE_FOLDERS = {"images", "maps", "tex", "texture", "textures"}
MAX_COPY_FILES = 512
MAX_COPY_BYTES = 4 * 1024**3
MAX_MTL_BYTES = 16 * 1024 * 1024
MAX_MTL_LIBRARIES = 16
MAX_EXTRA_TEXTURES = 32
IMPORT_DIR_ENV = "MESHY_DCC_C4D_IMPORT_DIR"
DOCUMENT_SUBFOLDER = Path("tex") / "meshy_imports"
# Detail of the standard ``unknown`` warning for a model kept outside the document.
UNSAVED_DOCUMENT = "unsaved_document"
# Meshy DCC Core gives a scene import call 120 s. The tool finishes inside this
# (health, copy and merge), leaving the transport's reply grace inside Core's.
IMPORT_BUDGET_SECS = 110.0
# Less than this left for the merge after the copy: give up before asking Cinema 4D.
MIN_MERGE_SECS = 5.0
_WINDOWS = os.name == "nt"
_DRIVE_REMOTE = 4
# A Windows reparse point whose tag has this bit stands for another path (link, junction).
_NAME_SURROGATE = 0x20000000
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")
# A texture statement, its options (on/off, channel and type arguments included)
# and the file name.
_MTL_MAP = re.compile(
    r"^(\s*(?:map_\w+|bump|disp|decal|refl|norm)\b"
    r"(?:\s+-(?:blendu|blendv|cc|clamp)\s+(?:on|off)\b"
    r"|\s+-(?:imfchan|type)\s+\S+"
    r"|\s+-\S+(?:\s+[-+]?[\d.]+)*)*\s+)(.+?)\s*$",
    re.I,
)


class ImportRefused(Exception):
    def __init__(self, code: str, message: str, prompt: str = "") -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.prompt = prompt


@dataclass
class PersistedSources:
    folder: Path
    model: Path
    files: list[Path] = field(default_factory=list)
    textures: dict[str, Path] = field(default_factory=dict)
    warnings: list[ImportWarning] = field(default_factory=list)


# ---------------------------------------------------------------------------
# Request
# ---------------------------------------------------------------------------


def variant_format(variant: AssetFileVariant) -> Optional[str]:
    """The format of a variant: its file extension when that names a model, else ``format``."""
    by_extension = MODEL_EXTENSIONS.get(Path(variant.local_path).suffix.lower())
    if by_extension:
        return by_extension
    declared = str(variant.format or "").strip().lower()
    return declared if declared in FORMATS else None


def pick_variant(variants: list[AssetFileVariant]) -> tuple[AssetFileVariant, str]:
    usable = [(variant, variant_format(variant)) for variant in variants]
    usable = [(variant, fmt) for variant, fmt in usable if fmt is not None]
    if not usable:
        given = sorted({Path(v.local_path).suffix.lower() or str(v.format) for v in variants})
        raise ImportRefused(
            "unsupported_format",
            "Cinema 4D imports %s here; the request has %s"
            % (", ".join(FORMATS), ", ".join(given) or "no file"),
            "Download the model as GLB (recommended), FBX or OBJ.",
        )
    for variant, fmt in usable:
        if variant.preferred:
            return variant, fmt
    return min(usable, key=lambda item: FORMATS.index(item[1]))


def _parse_descriptor(descriptor: Any) -> AssetDescriptor:
    if not isinstance(descriptor, Mapping):
        raise ImportRefused(
            "invalid_descriptor",
            "descriptor is required",
            "Send descriptor with asset_id and at least one variant with a local_path.",
        )
    try:
        parsed = AssetDescriptor.from_dict(descriptor)
        parsed.validate()
    except (AssetImportValidationError, AttributeError, KeyError, TypeError, ValueError) as exc:
        raise ImportRefused(
            "invalid_descriptor",
            "Invalid descriptor: %s" % exc,
            "Send descriptor with asset_id and at least one variant with a local_path.",
        ) from exc
    return parsed


def _model_file(variant: AssetFileVariant) -> Path:
    text = _local_form(str(variant.local_path or ""))
    if _unsafe(text):
        raise ImportRefused(
            "invalid_path",
            "local_path must be a local file: not a network path, a URL or a path with a NUL byte",
        )
    path = Path(text)
    if not path.is_absolute():
        raise ImportRefused("invalid_path", "local_path must be absolute: %s" % path)
    if _links_to_network(path):
        raise ImportRefused("invalid_path", "local_path leads to a network path: %s" % path)
    try:
        if not path.is_file():
            raise ImportRefused("file_not_found", "The model file does not exist: %s" % path)
        size = path.stat().st_size
    except OSError as exc:
        raise ImportRefused("file_not_found", "The model file cannot be read: %s" % path) from exc
    if size > MAX_FILE_SIZE_MB * 1024 * 1024:
        raise ImportRefused(
            "file_too_large", "The model is larger than %d MB: %s" % (MAX_FILE_SIZE_MB, path)
        )
    return path


def _texture_paths(extra: Mapping[str, Any]) -> dict[str, str]:
    textures = extra.get("textures")
    if not isinstance(textures, Mapping):
        return {}
    return {
        str(channel): value
        for channel, value in textures.items()
        if isinstance(value, str) and value.strip()
    }


# ---------------------------------------------------------------------------
# Persistent copy
# ---------------------------------------------------------------------------


def import_data_dir(environ: Optional[Mapping[str, str]] = None) -> Path:
    """Where models for unsaved documents are kept."""
    source = os.environ if environ is None else environ
    configured = source.get(IMPORT_DIR_ENV, "").strip()
    if configured:
        return Path(configured).expanduser().absolute()
    data = source.get("MESHY_DCC_DATA_DIR", "").strip()
    base = Path(data).expanduser() if data else Path.home() / ".meshy-dcc"
    return (base / "c4d" / "imports").absolute()


def destination_root(
    document: Optional[Mapping[str, Any]], environ: Optional[Mapping[str, str]] = None
) -> tuple[Path, str, list[ImportWarning]]:
    """The folder that keeps imported files, where it is, and why when it is not the document's."""
    folder = str((document or {}).get("folder") or "").strip()
    if (document or {}).get("active_unknown"):
        reason = "Cinema 4D did not say which of its open documents is active"
    elif folder and Path(folder).is_dir():
        root = Path(folder) / DOCUMENT_SUBFOLDER
        try:
            root.mkdir(parents=True, exist_ok=True)
            return root, "document_folder", []
        except OSError as exc:
            reason = "the document folder is not writable (%s)" % type(exc).__name__
    else:
        reason = "the document is not saved yet"
    warning = ImportWarning(
        code=ImportWarningCode.UNKNOWN,
        detail=UNSAVED_DOCUMENT,
        message=(
            "The model and its textures were kept in the connector's data folder because %s. "
            "Save the document with File > Save Project with Assets to keep them with it."
            % reason
        ),
    )
    root = import_data_dir(environ)
    root.mkdir(parents=True, exist_ok=True)
    return root, "connector_data", [warning]


def _slug(value: str) -> str:
    text = re.sub(r"[^A-Za-z0-9_-]+", "_", value).strip("_")[:48]
    return text or "asset"


def _remote_drive(text: str) -> bool:
    """On Windows, whether *text* starts with a drive mapped to a network share; opens nothing."""
    match = re.match(r"^([A-Za-z]:)[\\/]", text)
    if not _WINDOWS or match is None:
        return False
    try:
        import ctypes

        kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
        return kernel32.GetDriveTypeW(match.group(1) + "\\") == _DRIVE_REMOTE
    except (AttributeError, OSError):
        return False


# The extended form of a local drive path, \\?\C:\..., in any mix of slashes.
_EXTENDED_DRIVE = re.compile(r"^[\\/]{2}\?[\\/]([A-Za-z]:[\\/].*)$", re.DOTALL)


def _local_form(text: str) -> str:
    """*text* with the extended form of a drive path (``\\\\?\\C:\\x``) read as ``C:\\x``.

    Meshy DCC Core canonicalizes a download path, which on Windows gives
    that form. Any other device form (``\\\\?\\UNC\\``, ``\\\\.\\``, a volume
    GUID) is left for `_unsafe` to refuse.
    """
    extended = _EXTENDED_DRIVE.match(text.strip())
    return extended.group(1) if extended else text


# Folders macOS and Linux mount from the host a path names on its first look.
_AUTOMOUNTED = re.compile(r"^/+(?:net|network)(?:/|$)", re.IGNORECASE)


def _unsafe(text: str) -> bool:
    """Whether a path must never reach the file system.

    A NUL byte, a URL, a UNC or device path in any mix of slashes
    (``\\\\server\\share``, ``//server/share``, ``\\\\?\\``, ``\\\\.\\``), on
    Windows a drive mapped to a network share, and elsewhere a path under the
    automounted ``/net`` or ``/Network``. Read from the text alone.
    """
    if "\x00" in text or "://" in text:
        return True
    slashed = text.strip().strip('"').replace("\\", "/")
    if not _WINDOWS and _AUTOMOUNTED.match(slashed):
        return True
    # "\\??\\" is the NT namespace, which Windows passes through to a share as well.
    return slashed.startswith(("//", "/??/")) or _remote_drive(slashed)


# Where Windows says a link or mount point leads on a local disk: \\?\C:\..., \??\C:\...,
# or a volume without a drive letter, \\?\Volume{GUID}\....
_LOCAL_TARGET = re.compile(
    r"^(?:[\\/]{2}\?|[\\/]\?\?)[\\/]"
    r"(?:(?P<drive>[A-Za-z]:(?:[\\/].*)?)|Volume\{[0-9A-Fa-f-]+\}(?:[\\/].*)?)$",
    re.DOTALL,
)


def _unsafe_target(target: str) -> bool:
    """`_unsafe` for where a link points, with Windows' forms of a local disk allowed."""
    local = _LOCAL_TARGET.match(target)
    if local is None:
        return _unsafe(target)
    return "\x00" in target or bool(local.group("drive") and _remote_drive(local.group("drive")))


def _links_to_network(path: Path, base: Optional[Path] = None) -> bool:
    """Whether a link (or junction) on the way to *path* leads to a network path.

    Reads each link with ``os.readlink`` and never opens what it points at.
    With *base*, *path* is relative to that folder and only the links below it
    are read: the folder itself is the user's own (a document may well be kept
    on a share).
    """
    pending = list(path.parts)
    if base is not None:
        current = base
    elif not pending:
        return False
    else:
        current = Path(pending.pop(0))
    hops = 0
    while pending:
        current = current / pending.pop(0)
        try:
            target = os.readlink(current)
        except (OSError, ValueError):
            continue
        hops += 1
        if hops > 40 or _unsafe_target(target):
            return True
        followed = Path(target) if Path(target).is_absolute() else current.parent / target
        parts = list(followed.parts)
        current = Path(parts[0])
        pending = parts[1:] + pending
    return False


def _link_to_network(base: Path, name: str) -> bool:
    """Whether a link or junction on the way to the file *name* leads to a network path.

    A relative *name* is read from *base*, as Cinema 4D reads it from the
    folder of the file that names it; only the links below *base* count.
    Each link is read with ``os.readlink``; what it points at is never opened.
    """
    text = name.strip().strip('"')
    if not text:
        return False
    written = Path(text if _WINDOWS else text.replace("\\", "/"))
    if written.is_absolute():
        return _links_to_network(written)
    return _links_to_network(written, base)


def _climbs_out(name: str) -> bool:
    """Whether a relative file name leaves the folder it is read from (``..`` past it)."""
    written = name.strip().strip('"').replace("\\", "/")
    if written.startswith("/") or PureWindowsPath(written).drive:
        return False
    normal = posixpath.normpath(written)
    return normal == ".." or normal.startswith("../")


def _is_link(path: Path) -> bool:
    """A symbolic link or junction (any reparse point that names another path).

    A cloud placeholder (a OneDrive file) is a reparse point too, but holds the
    file itself, so it is not a link.
    """
    if not _is_link_or_reparse(path):
        return False
    try:
        tag = getattr(os.lstat(path), "st_reparse_tag", None)
    except (OSError, ValueError):
        return True
    return tag is None or bool(tag & _NAME_SURROGATE)


def _resolved(path: Path) -> Optional[Path]:
    """*path* with links followed; ``None`` when it may not be resolved or cannot be.

    A network path, or one a link leads to the network, is never resolved.
    """
    if _unsafe(str(path)) or _links_to_network(path):
        return None
    try:
        resolved = path.resolve()
    except (OSError, RuntimeError, ValueError):
        return None
    return None if _unsafe_target(str(resolved)) else resolved


def _within(path: Path, root: Path) -> bool:
    """Whether *path* is *root* or below it once links are followed; ``False`` when unsure."""
    resolved, resolved_root = _resolved(path), _resolved(root)
    if resolved is None or resolved_root is None:
        return False
    try:
        resolved.relative_to(resolved_root)
    except ValueError:
        return False
    return True


def _normalized(path: Path) -> Path:
    return Path(os.path.normpath(str(path.absolute())))


def _inside(reference: str, base: Path, source_dir: Path) -> Optional[tuple[Path, Path]]:
    """``(file, path relative to source_dir)`` for a file reference that stays inside *source_dir*.

    A relative *reference* is read from *base*. Backslashes count as
    separators. ``None`` for a reference that leaves the folder: an absolute
    path elsewhere, ``..`` past the folder, a symbolic link out of it, a
    Windows drive path on another system, a drive-relative one (``D:x.png``)
    or one on another drive than the folder's. A network, device or URL path
    or one with a NUL byte is ``None`` before anything touches the file system.
    """
    text = reference.strip().strip('"')
    if not text or _unsafe(text):
        return None
    text = text.replace("\\", "/")
    written = PureWindowsPath(text)
    if written.drive and (
        not _WINDOWS
        or not written.root
        or written.drive.casefold() != PureWindowsPath(str(source_dir)).drive.casefold()
    ):
        return None
    root = _resolved(source_dir)
    if root is None:
        return None
    candidate = Path(text)
    if candidate.is_absolute():
        source = _resolved(candidate)
        if source is None:
            return None
        try:
            relative = source.relative_to(root)
        except ValueError:
            return None
    else:
        source = _normalized(base / candidate)
        try:
            relative = source.relative_to(_normalized(source_dir))
        except ValueError:
            return None
        if not _within(source, root):
            return None
    if not relative.parts or ".." in relative.parts:
        return None
    return source, relative


@dataclass
class _ObjFiles:
    #: ``(file, path relative to the model's folder)`` to copy.
    files: list[tuple[Path, Path]] = field(default_factory=list)
    #: Relative names the OBJ or its MTL use that cannot be kept with the copy.
    missing: list[str] = field(default_factory=list)
    #: Per MTL (relative path in the copy): written map name -> name that works in the copy,
    #: or ``None`` to leave the map out of the copy.
    rewrites: dict[Path, dict[str, Optional[str]]] = field(default_factory=dict)
    #: Network, device, URL or NUL names the OBJ or its MTL use; never opened or kept.
    unsafe: list[str] = field(default_factory=list)
    #: Whether an ``mtllib`` line of the OBJ needs other names in the copy (`_library_in_copy`).
    library_lines: bool = False


def _library_names(rest: str, source_dir: Path) -> list[str]:
    """The names an ``mtllib`` line gives: one name with spaces if that file exists, else each."""
    if len(rest.split()) > 1:
        whole = _inside(rest, source_dir, source_dir)
        if whole and whole[0].is_file():
            return [rest]
    return rest.split()


def _library_in_copy(name: str, source_dir: Path) -> Optional[str]:
    """The name an ``mtllib`` entry gets in the copied OBJ, or ``None`` to leave it out.

    Cinema 4D reads every library the OBJ names, and only the copied ``.mtl``
    files are checked. An ``.mtl`` inside the folder stays as written when
    relative (the copy has no links) and becomes relative to the folder when
    absolute. Anything else is left out: another kind of file (it is copied
    unchecked), a network, device or URL path, a name outside the folder.
    """
    if _unsafe(name) or not name.strip().strip('"').lower().endswith(".mtl"):
        return None
    place = _inside(name, source_dir, source_dir)
    if place is None:
        return None
    written = name.strip().strip('"').replace("\\", "/")
    if written.startswith("/") or PureWindowsPath(written).drive:
        return place[1].as_posix()
    return name


def _library_line(rest: str, source_dir: Path, room: int) -> tuple[list[str], list[str]]:
    """The names an ``mtllib`` line gives (at most *room*) and the ones the copy keeps.

    With no room left nothing touches the file system and nothing is kept.
    """
    if room <= 0:
        return [], []
    names = _library_names(rest, source_dir)[:room]
    kept = [usable for usable in (_library_in_copy(name, source_dir) for name in names) if usable]
    return names, kept


def _mtl_libraries(model: Path) -> tuple[list[str], bool]:
    """The MTL names an OBJ gives, and whether the copied OBJ must give other ones."""
    libraries: list[str] = []
    rewrite = False
    try:
        with model.open("r", encoding="utf-8", errors="surrogateescape") as stream:
            for line in stream:
                parts = line.split(None, 1)
                if len(parts) != 2 or parts[0] != "mtllib":
                    continue
                rest = parts[1].strip()
                room = MAX_MTL_LIBRARIES - len(libraries)
                names, kept = _library_line(rest, model.parent, room)
                rewrite = rewrite or kept not in (rest.split(), [rest])
                libraries.extend(names)
    except OSError:
        pass
    return libraries, rewrite


def _obj_references(model: Path) -> _ObjFiles:
    """The MTL libraries an OBJ names and the pictures they name, inside the model's folder.

    Nothing outside that folder is opened: a library or map that leaves it, or
    a library that is not ``.mtl`` or a map that is not a picture, is skipped.
    A map name is read from the MTL's own folder, then from the OBJ's.
    Cinema 4D's OBJ importer reads map names from the OBJ's folder, so a map
    of an MTL in a subfolder is rewritten relative to the OBJ's folder.
    """
    source_dir = model.parent
    found = _ObjFiles()

    def note_missing(name: str) -> None:
        if name not in found.missing:
            found.missing.append(name)

    def note_unsafe(name: str) -> None:
        if name not in found.unsafe:
            found.unsafe.append(name)

    libraries, found.library_lines = _mtl_libraries(model)
    for library in libraries:
        if _unsafe(library):
            note_unsafe(library)
            continue
        place = (
            _inside(library, source_dir, source_dir)
            if _library_in_copy(library, source_dir) is not None
            else None
        )
        if place is None or place[1].suffix.lower() != ".mtl" or not place[0].is_file():
            # The copied OBJ does not name a library the copy does not hold.
            note_missing(library)
            continue
        mtl, mtl_relative = place
        found.files.append(place)
        try:
            if mtl.stat().st_size > MAX_MTL_BYTES:
                continue
            # The same decoding as _rewrite_mtl, so the names match in the copy.
            text = mtl.read_text(encoding="utf-8", errors="surrogateescape")
        except OSError:
            continue
        rewrites: dict[str, Optional[str]] = {}
        # Split as _rewrite_lines does (read_text already made every line end "\n").
        for line in text.split("\n"):
            match = _MTL_MAP.match(line)
            if not match:
                continue
            name = match.group(2).strip().strip('"')
            if _unsafe(name):
                # Left out of the copy, so Cinema 4D does not open it either.
                note_unsafe(name)
                rewrites[name] = None
                continue
            texture = _inside(name, mtl.parent, source_dir)
            if (texture is None or not texture[0].is_file()) and mtl.parent != source_dir:
                texture = _inside(name, source_dir, source_dir) or texture
            absolute = Path(name.replace("\\", "/")).is_absolute()
            if texture is None or texture[1].suffix.lower() not in TEXTURE_EXTENSIONS:
                if texture is None and absolute:
                    # A picture elsewhere on this computer still works once the download
                    # is gone; one behind a link to a share is left out of the copy.
                    if _link_to_network(source_dir, name):
                        note_unsafe(name)
                    continue
                note_missing(name)
                continue
            if not texture[0].is_file():
                note_missing(name)
                continue
            found.files.append(texture)
            usable = texture[1].as_posix()
            if usable != name:
                rewrites[name] = usable
        if rewrites:
            found.rewrites[mtl_relative] = rewrites
    return found


def _rewrite_lines(copied: Path, change: Any) -> None:
    """Rewrite *copied* a line at a time; *change* returns the new line or the same one.

    Lines end where any of ``\\n``, ``\\r\\n`` or ``\\r`` does, and keep that end. Bytes that
    are not UTF-8 (a Latin-1 material name) go back out unchanged.
    """
    partial = copied.with_name(copied.name + ".partial")
    changed = False
    options: dict[str, Any] = {"encoding": "utf-8", "errors": "surrogateescape", "newline": ""}
    with copied.open("r", **options) as source, partial.open("w", **options) as target:
        for line in source:
            new = change(line)
            changed = changed or new != line
            target.write(new)
    if changed:
        os.replace(str(partial), str(copied))
    else:
        partial.unlink()


def _commented(line: str) -> str:
    """*line* commented out, without its NUL bytes: Cinema 4D's OBJ importer stops at one."""
    return "# " + line.replace("\x00", "")


def _rewrite_mtl(copied: Path, rewrites: Mapping[str, Optional[str]], root: Path) -> None:
    """Point the copied MTL's maps at the copied pictures, from the OBJ's folder *root*.

    Commented out: a map rewritten to ``None``; any map naming a network,
    device or URL path or one with a NUL byte; a relative name that climbs out
    of *root*, which from the copy would name another place; and a name
    behind a link to a network share.
    """

    def change(line: str) -> str:
        body = line.rstrip("\r\n")
        match = _MTL_MAP.match(body)
        if not match:
            return line
        name = match.group(2).strip().strip('"')
        if _unsafe(name):
            return _commented(line)
        if name in rewrites:
            usable = rewrites[name]
            if usable is None:
                return _commented(line)
            return match.group(1) + usable + line[len(body) :]
        if _climbs_out(name) or _link_to_network(root, name):
            return _commented(line)
        return line

    _rewrite_lines(copied, change)


def _rewrite_libraries(copied: Path, source_dir: Path) -> None:
    """Give the copied OBJ's ``mtllib`` lines the names `_library_in_copy` gives.

    Past `MAX_MTL_LIBRARIES` names nothing is kept. A line left without a
    name is commented out.
    """
    room = MAX_MTL_LIBRARIES

    def change(line: str) -> str:
        nonlocal room
        parts = line.split(None, 1)
        if len(parts) != 2 or parts[0] != "mtllib":
            return line
        rest = parts[1].strip()
        names, kept = _library_line(rest, source_dir, room)
        room -= len(names)
        if kept in (rest.split(), [rest]):
            return line
        if not kept:
            return _commented(line)
        body = line.rstrip("\r\n")
        return "mtllib " + " ".join(kept) + line[len(body) :]

    _rewrite_lines(copied, change)


def _listed_texture(value: str) -> Optional[Path]:
    """The picture a ``descriptor.extra.textures`` entry names, or ``None`` when it is not copied.

    Only a local picture file that is not itself a link or junction, judged by
    the file it is; nothing is opened before the path is known to be local.
    """
    value = _local_form(value)
    if _unsafe(value):
        return None
    source = Path(value)
    if not source.is_absolute() or source.suffix.lower() not in TEXTURE_EXTENSIONS:
        return None
    if _links_to_network(source) or _is_link(source):
        return None
    resolved = _resolved(source)
    if resolved is None or resolved.suffix.lower() not in TEXTURE_EXTENSIONS:
        return None
    try:
        return resolved if resolved.is_file() else None
    except OSError:
        return None


# ---------------------------------------------------------------------------
# Files a GLB or FBX names inside itself
# ---------------------------------------------------------------------------

MAX_GLB_JSON_BYTES = 64 * 1024 * 1024
_GLB_HEADER = struct.Struct("<4sIIII")
_GLB_JSON = 0x4E4F534A
# Where an FBX keeps a path Cinema 4D opens: the FileName, Filename and
# RelativeFilename of a texture or video, a KString property flagged XRefUrl
# (FBX 7, such as a video's Path) and the charptr Path or RelPath of FBX 6.
# Comments and embedded image data are not paths.
_FBX_PATH_KEY = re.compile(rb"RelativeFilename|FileName|Filename|XRefUrl|charptr")
_FBX_ASCII_PATH = re.compile(
    rb'(?<![\w|])(?:RelativeFilename|FileName|Filename)\s*:\s*"([^"]*)"'
    rb'|"[^"]*",\s*"KString",\s*"XRefUrl",\s*"[^"]*",\s*"([^"]*)"'
    rb'|"(?:Rel)?Path",\s*"charptr",\s*"[^"]*",\s*"([^"]*)"'
)
# What comes before the key in a binary FBX property: the type before XRefUrl,
# the name before charptr (each a string property: S, a 4-byte length, bytes).
_FBX_BINARY_BEFORE = {b"XRefUrl": b"KStringS\x07\x00\x00\x00", b"charptr": b"PathS\x07\x00\x00\x00"}
_FBX_CHUNK = 8 * 1024 * 1024
_FBX_PATH_BYTES = 4096
# Bytes no ASCII FBX line has; a window with one is binary.
_FBX_BINARY_BYTES = re.compile(rb"[\x00-\x08\x0b\x0c\x0e-\x1f]")
MAX_FBX_PATHS = 100_000
_ELSEWHERE_PROMPT = (
    "Import the GLB Meshy produced, which embeds its textures, or copy the textures next to "
    "the model and name them there."
)
_UNREADABLE_PROMPT = "Download the model again and import the new file."


def _require_time(deadline: Optional[float], doing: str) -> None:
    """Stop with ``timeout`` once too little of *deadline* is left for Cinema 4D to merge."""
    if deadline is not None and time.monotonic() > deadline - MIN_MERGE_SECS:
        raise ImportRefused(
            "timeout",
            "The import ran out of time while %s" % doing,
            "Import again; if the model is very large, save the document on a faster disk.",
        )


def _other_host(name: str) -> bool:
    """Whether a file name a model gives is on a network share or another host, or no valid path.

    What `_unsafe` refuses, and a URL written with backslashes
    (``file:\\\\server\\share``). Read from the text alone.
    """
    if _unsafe(name):
        return True
    try:
        return bool(urlsplit(name.strip().replace("\\", "/")).netloc)
    except ValueError:
        return True


def _unreadable(model: Path, reason: str) -> ImportRefused:
    return ImportRefused("model_unreadable", "%s %s" % (model.name, reason), _UNREADABLE_PROMPT)


def _single_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """A JSON object, refused when it gives a key twice: readers differ on which one counts."""
    document: dict[str, Any] = {}
    for key, value in pairs:
        if key in document:
            raise ValueError("the key %r is given twice" % key)
        document[key] = value
    return document


def _glb_document(model: Path) -> Any:
    """The JSON a GLB holds, read whole."""
    with model.open("rb") as stream:
        header = stream.read(_GLB_HEADER.size)
        if len(header) < _GLB_HEADER.size:
            raise _unreadable(model, "is not a GLB file")
        magic, version, length, size, kind = _GLB_HEADER.unpack(header)
        if magic != b"glTF" or version != 2 or kind != _GLB_JSON:
            raise _unreadable(model, "is not a glTF 2.0 binary (GLB) file")
        # The header gives the whole file's length: a shorter file was cut, and
        # Cinema 4D would read a binary chunk that is not all there.
        if length < _GLB_HEADER.size + size or os.fstat(stream.fileno()).st_size < length:
            raise _unreadable(model, "is cut short")
        if size > MAX_GLB_JSON_BYTES:
            raise _unreadable(model, "has a JSON chunk larger than this connector reads")
        text = stream.read(size)
    if len(text) != size:
        raise _unreadable(model, "is cut short")
    try:
        # Some writers pad the chunk with NUL bytes or start it with a BOM.
        return json.loads(text.rstrip(b"\x00").decode("utf-8-sig"), object_pairs_hook=_single_keys)
    except (ValueError, RecursionError) as exc:
        raise _unreadable(model, "has JSON that cannot be read (%s)" % exc) from None


def _outside_uri(uri: str) -> bool:
    """Whether a glTF URI names a file outside the model's folder, on a share or another host.

    A glTF URI is relative and separates with ``/`` only; Cinema 4D reads it
    from the folder of the copy it merges.
    """
    relative = unquote(uri)
    if "\\" in relative or _other_host(uri) or _other_host(relative):
        return True
    try:
        if urlsplit(uri).scheme or urlsplit(relative).scheme:
            return True
    except ValueError:
        return True
    if relative.startswith("/") or PureWindowsPath(relative).drive:
        return True
    normal = posixpath.normpath(relative)
    return normal == ".." or normal.startswith("../")


def _check_glb(model: Path) -> None:
    document = _glb_document(model)
    if not isinstance(document, dict):
        raise _unreadable(model, "has no glTF JSON object")
    for section in ("buffers", "images"):
        items = document.get(section)
        if items is None:
            continue
        if not isinstance(items, list):
            raise _unreadable(model, "gives %s that are not a list" % section)
        for item in items:
            uri = item.get("uri") if isinstance(item, dict) else None
            if uri is None:
                continue
            if not isinstance(uri, str):
                raise _unreadable(model, "gives a %s uri that is not a string" % section)
            if not uri.startswith("data:") and _outside_uri(uri):
                raise ImportRefused(
                    "external_reference",
                    "%s names %r, outside the model's folder or on another host"
                    % (model.name, uri[:200]),
                    _ELSEWHERE_PROMPT,
                )


def _read_at(stream: BinaryIO, at: int, size: int) -> bytes:
    stream.seek(at)
    return stream.read(size)


def _binary_string(stream: BinaryIO, at: int) -> Optional[tuple[bytes, int]]:
    """The binary FBX string property at *at* and the offset after it.

    A string property is ``S``, a 4-byte length, then the bytes.
    """
    head = _read_at(stream, at, 5)
    if len(head) < 5 or head[:1] != b"S":
        return None
    length = int.from_bytes(head[1:], "little")
    return stream.read(min(length, _FBX_PATH_BYTES)), at + 5 + length


def _uncommented(line: bytes) -> bytes:
    """An ASCII FBX line up to its ``;`` comment, if it has one outside quotes."""
    if b";" not in line:
        return line
    quoted = False
    for index, byte in enumerate(line):
        if byte == 0x22:
            quoted = not quoted
        elif byte == 0x3B and not quoted:
            return line[:index]
    return line


def _fbx_paths_at(stream: BinaryIO, at: int, key: bytes) -> list[bytes]:
    """The paths the FBX gives where *key* starts at *at*, read as binary and as ASCII.

    In a binary FBX a node name follows its length byte and comes before its
    string property, and a property is a run of string properties (name,
    type, flag, label, value). In an ASCII FBX the whole line is read without
    its comment; a line of text longer than what is read is refused rather
    than left unchecked.
    """
    begin = max(0, at - _FBX_PATH_BYTES)
    before = _read_at(stream, begin, at - begin)
    end = at + len(key)
    if key in _FBX_BINARY_BEFORE:
        label = _binary_string(stream, end) if before.endswith(_FBX_BINARY_BEFORE[key]) else None
        value = _binary_string(stream, label[1]) if label is not None else None
    else:
        value = _binary_string(stream, end) if before[-1:] == bytes([len(key)]) else None
    paths = [] if value is None else [value[0]]
    after = _read_at(stream, at, 2 * _FBX_PATH_BYTES)
    window = before + after
    # A line ends at "\n", "\r\n" or a lone "\r".
    line_start = max(window.rfind(b"\n", 0, len(before)), window.rfind(b"\r", 0, len(before))) + 1
    ends = (window.find(b"\n", len(before)), window.find(b"\r", len(before)))
    line_end = min((index for index in ends if index >= 0), default=-1)
    line = window[line_start : len(window) if line_end < 0 else line_end]
    cut = (begin > 0 and not line_start) or (line_end < 0 and len(after) == 2 * _FBX_PATH_BYTES)
    if value is None and cut and not _FBX_BINARY_BYTES.search(line):
        raise ValueError("has a line too long to check for texture paths")
    for match in _FBX_ASCII_PATH.finditer(_uncommented(line)):
        paths.append(next(group for group in match.groups() if group is not None))
    return paths


def _fbx_paths(stream: BinaryIO, deadline: Optional[float] = None) -> Iterator[bytes]:
    """Each path an FBX (binary or ASCII) gives Cinema 4D to open, as written; read in pieces.

    The file is read, never memory mapped: a mapping of a file another process
    cuts short crashes the reading process instead of raising. Reading stops
    with ``timeout`` when *deadline* comes too close.
    """
    offset, tail, keys = 0, b"", 0
    while True:
        _require_time(deadline, "checking the FBX")
        stream.seek(offset + len(tail))
        chunk = stream.read(_FBX_CHUNK)
        if not chunk:
            return
        data = tail + chunk
        for match in _FBX_PATH_KEY.finditer(data):
            # A key that ends inside the tail was found with the previous piece.
            if match.end() <= len(tail):
                continue
            keys += 1
            if keys > MAX_FBX_PATHS:
                raise ValueError("gives more than %d paths to check" % MAX_FBX_PATHS)
            yield from _fbx_paths_at(stream, offset + match.start(), match.group())
        # A key cut by the end of this piece is found whole with the next one.
        keep = min(len(data), len(b"RelativeFilename") - 1)
        offset, tail = offset + len(data) - keep, data[len(data) - keep :]


def _check_fbx(model: Path, deadline: Optional[float] = None) -> None:
    """Every path the FBX gives is read; a file that cannot be read whole is refused."""
    checked: set[str] = set()
    try:
        with model.open("rb") as stream:
            for raw in _fbx_paths(stream, deadline):
                # A path that is not UTF-8 still reaches the host. A NUL that ends the
                # string ends the path too.
                name = raw.rstrip(b"\x00").decode("utf-8", "replace")
                if name in checked:
                    continue
                checked.add(name)
                if _other_host(name) or _link_to_network(model.parent, name):
                    raise ImportRefused(
                        "external_reference",
                        "%s names a texture on a network share or another host (or behind a "
                        "link to one), or by a device path: %r" % (model.name, name[:200]),
                        _ELSEWHERE_PROMPT,
                    )
    except ValueError as exc:
        raise _unreadable(model, str(exc)) from None


def check_references(model: Path, deadline: Optional[float] = None) -> None:
    """Refuse a GLB or FBX that names a file Cinema 4D would open from elsewhere.

    Raises `ImportRefused`: ``external_reference`` for a GLB buffer or image
    outside the model's folder or on another host, or an FBX texture or video
    path on a network share or another host; ``model_unreadable`` when the
    file cannot be read whole; ``timeout`` when reading an FBX takes *deadline*
    too close. Only *model* itself is opened.
    """
    suffix = model.suffix.lower()
    try:
        if suffix == ".glb":
            _check_glb(model)
        elif suffix == ".fbx":
            _check_fbx(model, deadline)
    except OSError as exc:
        raise _unreadable(model, "could not be read (%s)" % type(exc).__name__) from None


def _files_beside(model: Path, source_root: Path, root: Path) -> list[tuple[Path, Path]]:
    """Pictures and MTLs beside *model* and in its texture folders, as (file, path in the copy).

    No link or junction is followed: each is skipped before anything stats
    what it points at. *source_root* is the model's folder with links
    followed; files under *root* (earlier copies) are skipped.
    """
    source_dir = model.parent
    # The connector's own folder (perhaps the document's, on a share): no network check.
    try:
        root_real = root.resolve()
    except (OSError, RuntimeError, ValueError):
        root_real = _normalized(root)

    def earlier_copy(path: Path) -> bool:
        # No link below the model's folder is followed, so this is where *path* really is.
        real = source_root / path.relative_to(source_dir)
        return real == root_real or root_real in real.parents

    def listing(folder: Path) -> list[Path]:
        try:
            with os.scandir(folder) as entries:
                return [folder / name for name in sorted(entry.name for entry in entries)]
        except OSError:
            return []

    found: list[tuple[Path, Path]] = []
    folders = []
    for entry in listing(source_dir):
        if entry == model or _is_link(entry) or earlier_copy(entry):
            continue
        name = entry.name.lower()
        if entry.suffix.lower() in SIDECAR_EXTENSIONS and entry.is_file():
            found.append((entry, Path(entry.name)))
        elif (name in TEXTURE_FOLDERS or name == model.stem.lower() + ".fbm") and entry.is_dir():
            folders.append(entry)
    while folders:
        folder = folders.pop(0)
        for item in listing(folder):
            if _is_link(item) or earlier_copy(item):
                continue
            if item.is_dir():
                folders.append(item)
            elif item.suffix.lower() in SIDECAR_EXTENSIONS and item.is_file():
                found.append((item, item.relative_to(source_dir)))
    return found


def persist_sources(
    model: Path,
    textures: Mapping[str, str],
    root: Path,
    asset_id: str,
    deadline: Optional[float] = None,
) -> PersistedSources:
    """Copy the model and the files it needs into a new folder under *root*.

    A copy that fails part of the way, or that would leave too little of
    *deadline* for the merge (`ImportRefused` ``timeout``, checked before each
    file), removes the folder again.
    """
    stamp = time.strftime("%Y%m%d-%H%M%S")
    folder = root / ("%s-%s-%s" % (_slug(asset_id), stamp, uuid.uuid4().hex[:6]))
    folder.mkdir(parents=True)
    try:
        return _persist_into(folder, model, textures, root, deadline)
    except BaseException:
        shutil.rmtree(folder, ignore_errors=True)
        raise


def _persist_into(
    folder: Path,
    model: Path,
    textures: Mapping[str, str],
    root: Path,
    deadline: Optional[float] = None,
) -> PersistedSources:
    source_dir = model.parent
    persisted = PersistedSources(folder=folder, model=folder / model.name)
    source_root = _resolved(source_dir)
    if source_root is None:
        raise OSError("The model's folder cannot be resolved: %s" % source_dir)

    planned: dict[Path, Path] = {}
    # Case-folded name in the copy -> the file bound for it.
    used: dict[str, Path] = {}

    def plan(source: Path, relative: Path) -> Optional[Path]:
        """Book *relative* in the copy for *source*; the name it has there, or ``None``."""
        key = _normalized(source)
        if key in planned:
            return planned[key]
        if relative.is_absolute() or relative.drive or ".." in relative.parts:
            return None
        # *folder* is the connector's new folder, so a textual check is enough here.
        try:
            _normalized(folder / relative).relative_to(_normalized(folder))
        except ValueError:
            return None
        real = _resolved(source)
        if real is None:
            return None
        name = relative.as_posix().casefold()
        if name in used:
            # The same file reached another way keeps its place; another file
            # never overwrites it.
            return relative if used[name] == real else None
        planned[key] = relative
        used[name] = real
        return relative

    def plan_unique(source: Path, relative: Path) -> Optional[Path]:
        for index in range(1, 100):
            name = relative if index == 1 else relative.with_name(
                "%s_%d%s" % (relative.stem, index, relative.suffix)
            )
            booked = plan(source, name)
            if booked is not None:
                return booked
        return None

    plan(model, Path(model.name))

    inside: list[tuple[str, Path, Path]] = []
    outside: list[tuple[str, Path]] = []
    for channel, value in list(textures.items())[:MAX_EXTRA_TEXTURES]:
        source = _listed_texture(value)
        if source is None:
            persisted.warnings.append(
                ImportWarning(
                    code=ImportWarningCode.MISSING_TEXTURES,
                    message="The %s texture is not a local picture file (a network path or a "
                    "link is never read) and was skipped" % channel,
                )
            )
            continue
        try:
            inside.append((channel, source, source.relative_to(source_root)))
        except ValueError:
            outside.append((channel, source))

    extras: list[tuple[Path, Path]] = []
    if model.suffix.lower() != ".glb":
        extras = _files_beside(model, source_root, root)
    references = _obj_references(model) if model.suffix.lower() == ".obj" else _ObjFiles()
    extras.extend(references.files)
    missing = list(references.missing)

    for channel, source, relative in inside:
        booked = plan(source, relative)
        if booked is not None:
            persisted.textures[channel] = folder / booked

    total = sum(source.stat().st_size for source in planned)
    limited = False
    for source, relative in extras:
        if _normalized(source) in planned:
            continue
        size = source.stat().st_size
        if len(planned) >= MAX_COPY_FILES or total + size > MAX_COPY_BYTES:
            limited = True
            continue
        if plan(source, relative) is not None:
            total += size
        elif relative.as_posix() not in missing:
            missing.append(relative.as_posix())

    for channel, source in outside:
        booked = plan_unique(source, Path("textures") / ("%s_%s" % (_slug(channel), source.name)))
        if booked is not None:
            persisted.textures[channel] = folder / booked

    if limited:
        persisted.warnings.append(
            ImportWarning(
                code=ImportWarningCode.MISSING_TEXTURES,
                message=(
                    "Only the first %d files beside the model were kept; textures beyond that "
                    "may be missing once the source folder is gone" % MAX_COPY_FILES
                ),
            )
        )
    if missing:
        shown = ", ".join(Path(name.replace("\\", "/")).name for name in missing[:5])
        persisted.warnings.append(
            ImportWarning(
                code=ImportWarningCode.MISSING_TEXTURES,
                message="%d file(s) the model names were not kept with it: %s"
                % (len(missing), shown),
            )
        )
    if references.unsafe:
        persisted.warnings.append(
            ImportWarning(
                code=ImportWarningCode.MISSING_TEXTURES,
                message="%d file(s) the model names are on a network share, a URL or not a valid "
                "path; they were not opened and were left out of the copy"
                % len(references.unsafe),
            )
        )

    for source, relative in planned.items():
        _require_time(deadline, "copying %s" % model.name)
        target = folder / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(str(source), str(target))
        if relative.suffix.lower() == ".mtl":
            # Every MTL, read for its maps or not: Cinema 4D may read any it is given.
            _rewrite_mtl(target, references.rewrites.get(relative, {}), folder)
        if references.library_lines and source == _normalized(model):
            _rewrite_libraries(target, source_dir)
        persisted.files.append(target)
    return persisted


# ---------------------------------------------------------------------------
# The tool
# ---------------------------------------------------------------------------


def _unapplied(placement: Any, target_collection: Any, skip_existing: Any) -> list[ImportWarning]:
    hints = (
        ("placement", placement, "the model keeps the position its file gives it"),
        ("target_collection", target_collection, "the model is added at the top of the scene"),
        ("skip_existing", skip_existing, "the model is imported again"),
    )
    return [
        ImportWarning(
            code=ImportWarningCode.UNSUPPORTED_FEATURE,
            message="%s was ignored: %s" % (name, reason),
        )
        for name, given, reason in hints
        if given
    ]


def _settings_warnings(restored: Any) -> list[ImportWarning]:
    warnings = []
    for item in restored if isinstance(restored, list) else []:
        if not isinstance(item, Mapping):
            continue
        warnings.append(
            ImportWarning(
                code=ImportWarningCode.UNSUPPORTED_FEATURE,
                message="The importer changed the document's %s (%s); it was set back to %s"
                % (item.get("setting"), item.get("importer_set"), item.get("kept")),
            )
        )
    return warnings


def _texture_warnings(
    result: Mapping[str, Any], source_dir: Path, kept: Path
) -> list[ImportWarning]:
    warnings = []
    missing = [
        str(item.get("file"))
        for item in result.get("missing_textures") or []
        if isinstance(item, Mapping)
    ]
    if missing:
        shown = ", ".join(Path(name).name for name in missing[:5])
        warnings.append(
            ImportWarning(
                code=ImportWarningCode.MISSING_TEXTURES,
                message="Cinema 4D cannot find %d texture file(s): %s" % (len(missing), shown),
            )
        )
    outside = [
        str(item.get("resolved"))
        for item in result.get("textures") or []
        if isinstance(item, Mapping)
        and item.get("resolved")
        and "://" not in str(item["resolved"])
        and _within(Path(str(item["resolved"])), source_dir)
        and not _within(Path(str(item["resolved"])), kept)
    ]
    if outside:
        warnings.append(
            ImportWarning(
                code=ImportWarningCode.MISSING_TEXTURES,
                message="%d texture(s) still point at the download folder and will be missing "
                "once it is removed" % len(outside),
            )
        )
    return warnings


def _transport_warnings(items: Any) -> list[ImportWarning]:
    """Warnings the transport sends with its answer: what it could not do."""
    return [
        ImportWarning(
            code=str(item.get("code") or ImportWarningCode.UNKNOWN),
            message=str(item.get("message") or ""),
            detail=str(item["detail"]) if item.get("detail") else None,
        )
        for item in (items if isinstance(items, list) else [])
        if isinstance(item, Mapping) and item.get("message")
    ]


def _exception_name(exc: BaseException) -> str:
    """The class name of *exc*; a lower-case one gets its module: struct.error is StructError."""
    kind = type(exc)
    if kind.__module__ in ("struct", "zlib", "socket") and kind.__name__.islower():
        return kind.__module__.capitalize() + kind.__name__.capitalize()
    return kind.__name__


def import_failure(
    code: str,
    message: str,
    prompt: str = "",
    warnings: Optional[list[ImportWarning]] = None,
    extra: Optional[dict[str, Any]] = None,
    *,
    exc: Optional[Exception] = None,
) -> dict[str, Any]:
    result = ImportToSceneResult(
        success=False, warnings=list(warnings or []), error_message=message, extra=extra or {}
    )
    name = _exception_name(exc) if exc is not None else ""
    meta = {"dcc.error": {"type": name}} if re.fullmatch(r"[A-Z][A-Za-z0-9_]{1,47}", name) else None
    if not isinstance(code, str) or not re.fullmatch(r"[a-z][a-z0-9_]{1,47}", code):
        code = "import_failed"
    return skill_error(message, code, _meta=meta, prompt=prompt or None, **result.to_dict())


def import_model(
    transport: SceneTransport,
    descriptor: Any = None,
    material_mode: Optional[str] = MaterialMode.AS_AUTHORED,
    placement: Any = None,
    target_collection: Any = None,
    skip_existing: Any = False,
    extra: Any = None,
    environ: Optional[Mapping[str, str]] = None,
    host_health: Optional[Mapping[str, Any]] = None,
    deadline: Optional[float] = None,
    **_ignored: Any,
) -> dict[str, Any]:
    """Run one standard import against *transport* and return the tool's result.

    *host_health* is a ``bridge.health`` answer the caller already has.
    *deadline* (``time.monotonic()``) is when the whole call must be answered,
    by default ``IMPORT_BUDGET_SECS`` from now; Cinema 4D gets what is left of
    it for the merge. An unexpected error is logged here and answered without
    its traceback.
    """
    try:
        return _import_model(
            transport,
            descriptor,
            material_mode,
            placement,
            target_collection,
            skip_existing,
            environ,
            host_health,
            deadline,
        )
    except Exception as exc:  # noqa: BLE001 - the caller gets a result, the log the details
        logger.exception("cinema4d_scene import_model failed")
        return import_failure(
            "import_failed",
            "The import stopped on an unexpected %s; the connector log has the details"
            % type(exc).__name__,
            "Import again; if it fails again, send the connector log to support.",
            exc=exc,
        )


def _import_model(
    transport: SceneTransport,
    descriptor: Any,
    material_mode: Optional[str],
    placement: Any,
    target_collection: Any,
    skip_existing: Any,
    environ: Optional[Mapping[str, str]],
    host_health: Optional[Mapping[str, Any]],
    deadline: Optional[float],
) -> dict[str, Any]:
    if deadline is None:
        deadline = time.monotonic() + IMPORT_BUDGET_SECS
    warnings = _unapplied(placement, target_collection, skip_existing)
    try:
        parsed = _parse_descriptor(descriptor)
        variant, fmt = pick_variant(list(parsed.variants))
        model = _model_file(variant)
        mode = material_mode or MaterialMode.AS_AUTHORED
        if mode not in (MaterialMode.AS_AUTHORED, MaterialMode.DEFAULT_GRAY, MaterialMode.SKIP):
            raise ImportRefused("invalid_material_mode", "Unknown material_mode: %s" % mode)
    except ImportRefused as exc:
        return import_failure(exc.code, exc.message, exc.prompt, warnings, exc=exc)

    try:
        document = transport.import_document(host_health or transport.health(), deadline)
    except TransportError as exc:
        return import_failure(
            "host_unavailable",
            "Cinema 4D is not reachable: %s" % exc,
            "Check that Cinema 4D is running with the Meshy DCC plugin loaded, or with its "
            "own MCP server allowed when the connector uses that.",
            warnings,
            exc=exc,
        )
    if not document:
        return import_failure("no_document", "Cinema 4D has no active document", "", warnings)

    try:
        root, stored_in, where_warnings = destination_root(document, environ)
        textures = _texture_paths(parsed.extra or {})
        persisted = persist_sources(model, textures, root, parsed.asset_id, deadline)
    except ImportRefused as exc:
        return import_failure(exc.code, exc.message, exc.prompt, warnings, exc=exc)
    except OSError as exc:
        return import_failure(
            "copy_failed",
            "Could not keep a copy of the model for the scene: %s" % exc,
            "Free disk space or save the document in a writable folder, then import again.",
            warnings,
            exc=exc,
        )
    try:
        # The copy is what Cinema 4D merges, so the copy is what is checked.
        check_references(persisted.model, deadline)
    except ImportRefused as exc:
        shutil.rmtree(persisted.folder, ignore_errors=True)
        return import_failure(
            exc.code, exc.message, exc.prompt, warnings + persisted.warnings, exc=exc
        )
    warnings.extend(where_warnings)
    warnings.extend(persisted.warnings)
    if persisted.textures:
        warnings.append(
            ImportWarning(
                code=ImportWarningCode.UNSUPPORTED_FEATURE,
                message="The extra textures (%s) were kept in the import folder but not assigned "
                "to materials; the materials use the textures the model file names"
                % ", ".join(sorted(persisted.textures)),
            )
        )
    details: dict[str, Any] = {
        "asset_id": parsed.asset_id,
        "format": fmt,
        "file": model.name,
        "stored_in": stored_in,
        "import_folder": str(persisted.folder),
        "copied_files": len(persisted.files),
        "transport": transport.kind,
    }

    remaining = deadline - time.monotonic()
    if remaining < MIN_MERGE_SECS:
        shutil.rmtree(persisted.folder, ignore_errors=True)
        details.pop("import_folder")
        return import_failure(
            "timeout",
            "The import ran out of time before Cinema 4D could merge %s" % model.name,
            "Import again; if the model is very large, save the document on a faster disk.",
            warnings,
            details,
        )
    try:
        result = transport.import_file(
            str(persisted.model), materials=mode == MaterialMode.AS_AUTHORED, timeout=remaining
        )
    except TransportError as exc:
        if not exc.outcome_unknown:
            shutil.rmtree(persisted.folder, ignore_errors=True)
            details.pop("import_folder")
        if exc.outcome_unknown:
            # It may be in the scene: never "did not import", and the copy it may use stays.
            message = (
                "Cinema 4D may have imported %s; its outcome is unknown: %s. The import may "
                "still finish in Cinema 4D; check the scene before importing again"
                % (model.name, exc)
            )
        else:
            message = "Cinema 4D did not import %s: %s" % (model.name, exc)
        return import_failure(
            exc.code if exc.code != "host_error" else "import_failed",
            message,
            "Check the Cinema 4D console, then import again.",
            warnings + _settings_warnings(exc.data.get("restored_settings")),
            details,
            exc=exc,
        )

    copy = dict(details)
    try:
        return _merged(result, model, root, list(warnings), details, persisted.folder)
    except Exception as exc:  # noqa: BLE001 - the model is in the scene; say so
        logger.exception("cinema4d_scene import_model could not read the merge result")
        return import_failure(
            "import_failed",
            "Cinema 4D merged %s, but its answer could not be read (%s); check the scene "
            "before importing again" % (model.name, type(exc).__name__),
            "Use cinema4d_scene__get_scene to see what the import added.",
            warnings,
            copy,
            exc=exc,
        )


def _merged(
    result: Mapping[str, Any],
    model: Path,
    root: Path,
    warnings: list[ImportWarning],
    details: dict[str, Any],
    folder: Path,
) -> dict[str, Any]:
    """The tool's result once Cinema 4D has answered the merge."""
    objects = [item for item in result.get("objects") or [] if isinstance(item, Mapping)]
    nodes = [
        _CONTROL.sub("", str(item.get("name") or "")).strip()
        or _CONTROL.sub("", str(item.get("type") or "")).strip()
        or "Object"
        for item in objects
    ]
    warnings.extend(_settings_warnings(result.get("restored_settings")))
    warnings.extend(_texture_warnings(result, model.parent, root))
    warnings.extend(_transport_warnings(result.get("warnings")))
    details.update(
        {
            "objects": objects,
            "materials": list(result.get("materials") or []),
            "layers": list(result.get("layers") or []),
            "undo_step": bool(result.get("undo_step")),
            "relinked_textures": result.get("relinked_textures", 0),
            "merge_secs": result.get("merge_secs"),
            "document": result.get("document"),
        }
    )
    failed = result.get("merged") is False
    if failed or not nodes:
        # The plugin takes a failed or empty merge back out; keep the copy only
        # when another transport says it left something that may use it.
        if not objects and not details["materials"] and not details["layers"]:
            shutil.rmtree(folder, ignore_errors=True)
            details.pop("import_folder")
        if failed:
            return import_failure(
                "merge_failed",
                "Cinema 4D could not merge %s" % model.name,
                "Check the Cinema 4D console and the scene, then import again.",
                warnings,
                details,
            )
        return import_failure(
            "nothing_imported",
            "Cinema 4D merged %s but no object was added to the scene" % model.name,
            "Check that the file holds geometry Cinema 4D can read.",
            warnings,
            details,
        )
    imported = ImportToSceneResult(
        success=True, imported_nodes=nodes, warnings=warnings, extra=details
    )
    return skill_success(
        "Imported %s into Cinema 4D: %s" % (model.name, ", ".join(nodes[:10])),
        prompt="Use cinema4d_scene__get_scene to read the scene back.",
        **imported.to_dict(),
    )
