"""Where the paths a model and a scene import request give lead, read before Painter opens them.

Painter creates a project from the model file where it is and reads the files
the model names next to it: a GLB's buffers and images, an OBJ's ``.mtl``
libraries. None of these names is trusted:

- nothing on a network share, or behind a link to one, is opened: on Windows,
  opening such a path already authenticates to the remote host;
- a model that names a file on another host (a network share, a device path
  or a URL) is refused; a GLB buffer or image and an OBJ material library must
  also stay inside the model's folder once links are followed. A texture path
  an FBX or a ``.mtl`` writes may be any local path (exporters write the path
  on the machine that made the file) unless a link on the way leads to a
  network share, and so may the ``.fbm`` folder Painter writes an FBX's
  embedded media into;
- a model that cannot be read whole is refused, as what it names is unknown.

A listed texture is a local image file. One in the model's folder must stay
inside it once links are followed; one elsewhere must not be a link.
"""

from __future__ import annotations

import json
import os
import re
import stat
import struct
from pathlib import Path, PurePosixPath
from typing import Any, BinaryIO, Dict, Iterator, List, Optional, Sequence, Tuple
from urllib.parse import unquote

# The images a material can name.
TEXTURE_SUFFIXES = frozenset(
    (
        ".png",
        ".jpg",
        ".jpeg",
        ".webp",
        ".tif",
        ".tiff",
        ".bmp",
        ".tga",
        ".exr",
        ".hdr",
        ".dds",
        ".ktx2",
    )
)
# Characters Windows cannot use in a file or folder name.
_UNSAFE = re.compile(r'[\x00-\x1f<>:"/\\|?*]+')
# Names Windows keeps for devices, with or without an extension.
_RESERVED = re.compile(r"^(con|prn|aux|nul|com[0-9]|lpt[0-9])(\..*)?$", re.IGNORECASE)
# A Windows reparse point that stands for another path (a junction, a symbolic link)
# has this bit in its tag; a cloud placeholder such as a OneDrive file does not.
_NAME_SURROGATE = 0x20000000
# A URL scheme; a drive letter (C:) is one character and is not one.
_SCHEME = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]+:")

_GLB_MAGIC = b"glTF"
_GLB_JSON = 0x4E4F534A
_MAX_GLTF_JSON_BYTES = 64 * 1024 * 1024
# The model files are read in pieces, never memory mapped: a file cut short
# meanwhile makes a mapping crash the process instead of raising.
_CHUNK = 8 * 1024 * 1024
_MAX_PATH_BYTES = 4096
_MAX_FBX_PATHS = 100_000
# Where an FBX keeps a path: the FileName, Filename and RelativeFilename of a
# texture or video, a KString property flagged XRefUrl (FBX 7, such as a
# video's Path) and the charptr Path or RelPath of FBX 6.
_FBX_PATH_KEY = re.compile(rb"RelativeFilename|FileName|Filename|XRefUrl|charptr")
_FBX_ASCII_PATH = re.compile(
    rb'(?<![\w|])(?:RelativeFilename|FileName|Filename)\s*:\s*"([^"]*)"'
    rb'|"[^"]*",\s*"KString",\s*"XRefUrl",\s*"[^"]*",\s*"([^"]*)"'
    rb'|"(?:Rel)?Path",\s*"charptr",\s*"[^"]*",\s*"([^"]*)"'
)
# What comes before the key in a binary FBX property: the type before XRefUrl,
# the name before charptr (each a string property: S, a 4-byte length, bytes).
_FBX_BINARY_BEFORE = {b"XRefUrl": (b"KStringS\x07\x00\x00\x00",), b"charptr": (b"PathS\x07\x00\x00\x00",)}
# The same paths read on from the key, across line ends: the ASCII FBX reader takes them as spaces.
_FBX_ASCII_AFTER = re.compile(
    rb'(?:RelativeFilename|FileName|Filename)\s*:\s*"([^"]*)"'
    rb'|XRefUrl"\s*,\s*"[^"]*"\s*,\s*"([^"]*)"'
    rb'|charptr"\s*,\s*"[^"]*"\s*,\s*"([^"]*)"'
)
_FBX_ASCII_KEY_ONLY = re.compile(rb"(?:RelativeFilename|FileName|Filename)\s*:\s*")
_CONTROL = re.compile(rb"[\x00-\x08\x0b\x0c\x0e-\x1f]")
# A line ends at LF, CRLF or a lone CR.
_OBJ_LIBRARY = re.compile(rb"(?:(?<=[\r\n])|\A)[ \t]*mtllib[ \t]+([^\r\n]*)", re.IGNORECASE)
_OBJ_LIBRARY_START = re.compile(rb"[ \t]*mtllib", re.IGNORECASE)
_MAX_OBJ_LINE = 64 * 1024
_MAX_OBJ_LIBRARIES = 1000
_MAX_MTL_BYTES = 16 * 1024 * 1024
# The MTL statements that name an image.
_MTL_MAPS = ("bump", "disp", "decal", "refl", "norm")


class ModelFileError(Exception):
    """A refused model: ``code`` is ``external_reference`` or ``model_unreadable``."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def file_name(text: str, fallback: str) -> str:
    """A file or folder name every OS accepts, with its extension kept."""
    name = _UNSAFE.sub("_", text).strip(" .~")
    if _RESERVED.match(name):
        stem, dot, suffix = name.partition(".")
        name = f"{stem}_{dot}{suffix}"
    return name or fallback


# ── where a path leads, read without opening it ──────────────────────────────


def _remote_drive(path: str) -> bool:
    """On Windows, whether *path*'s drive letter is mapped to a network share; opens nothing."""
    match = re.match(r"^([A-Za-z]:)[\\/]", path)
    if os.name != "nt" or match is None:
        return False
    import ctypes

    drive_remote = 4
    return ctypes.windll.kernel32.GetDriveTypeW(match.group(1) + "\\") == drive_remote


def network_path(path: str) -> bool:
    """UNC (``\\\\server\\share``, ``//server/share``, ``\\\\?\\UNC\\``), device paths
    (``\\\\.\\``), or a mapped network drive. Mapped drives are recognised on Windows only."""
    text = path.strip()
    # The extended form of a local drive path (\\?\C:\...) is still local.
    extended = re.match(r"^[\\/]{2}\?[\\/]([A-Za-z]:[\\/].*)$", text, re.DOTALL)
    if extended:
        text = extended.group(1)
    if text[:2] in ("\\\\", "//", "\\/", "/\\"):
        return True
    return _remote_drive(text)


def other_host(name: str) -> bool:
    """A path on a network share or a device, or a URL (``file:``, ``https:`` ...)."""
    text = name.strip()
    return network_path(text) or bool(_SCHEME.match(text))


def link_reaches_network(path: str) -> bool:
    """Whether a link on the way to *path* points at a network path, read without opening a target.

    ``os.readlink`` reads a link (or a Windows junction) itself; ``is_file()`` and
    ``realpath()`` would open what it points at.
    """
    pending = list(Path(path).parts)
    current = Path(pending.pop(0)) if pending else Path(path)
    hops = 0
    while pending:
        current = current / pending.pop(0)
        try:
            target = os.readlink(current)
        except (OSError, ValueError):
            continue
        hops += 1
        if hops > 40 or network_path(target):
            return True
        target_path = Path(target) if Path(target).is_absolute() else current.parent / target
        parts = list(target_path.parts)
        current = Path(parts[0])
        pending = parts[1:] + pending
    return False


def remote(path: Path) -> bool:
    """A network path, or a path with a link to one on the way."""
    text = str(path)
    return network_path(text) or link_reaches_network(text)


def is_link(path: Path) -> bool:
    """A symbolic link, or on Windows a junction or other name surrogate; follows nothing.

    ``os.path.islink`` and ``Path.is_symlink`` do not report a junction.
    A path that is not there is not a link; one that cannot be read counts as one.
    """
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return False
    except (OSError, ValueError):
        return True
    return stat.S_ISLNK(info.st_mode) or bool(getattr(info, "st_reparse_tag", 0) & _NAME_SURROGATE)


def reference(text: str) -> Optional[PurePosixPath]:
    """A path a model file writes, as a path below the model's folder.

    None when it may lead anywhere else: absolute, a drive or URL scheme, or a
    ``..`` part. A backslash counts as a separator, as Windows tools write one.
    """
    written = text.strip().replace("\\", "/")
    if not written or "\x00" in written or written.startswith("/") or re.match(r"^[A-Za-z][A-Za-z0-9+.-]*:", written):
        return None
    parts = [part for part in written.split("/") if part not in ("", ".")]
    if not parts or ".." in parts:
        return None
    return PurePosixPath(*parts)


def reaches_network(name: str, folders: Sequence[Path]) -> bool:
    """Whether a local path a model gives (absolute, or relative to one of *folders*) leads through a
    link to a network path; only links are read, nothing is opened."""
    text = name.strip().strip('"')
    if not text or "\x00" in text:
        return False
    if os.name != "nt":
        # Windows tools write a backslash between folders.
        text = text.replace("\\", "/")
    path = Path(text)
    candidates = [path] if path.is_absolute() else [folder / path for folder in folders]
    return any(link_reaches_network(str(candidate)) for candidate in candidates)


def _within(path: Path, folder: Path) -> bool:
    return path == folder or folder in path.parents


def texture_file(value: Any, folder: Path) -> Optional[Path]:
    """The image file a listed texture leads to, or None when it is not read.

    *value* is an absolute path to a local image file. One in *folder* (the
    model's) must still be inside it once links are followed; one elsewhere
    must not be a link. Nothing is opened before the path is known to be local.
    """
    if not isinstance(value, str) or not value or "\x00" in value:
        return None
    given = Path(value)
    if not given.is_absolute() or given.suffix.lower() not in TEXTURE_SUFFIXES or remote(given):
        return None
    lexical = Path(os.path.normpath(given))
    inside = _within(lexical, Path(os.path.normpath(folder)))
    if not inside and is_link(lexical):
        return None
    try:
        real = Path(os.path.realpath(given))
    except (OSError, ValueError):
        return None
    if network_path(str(real)) or real.suffix.lower() not in TEXTURE_SUFFIXES:
        return None
    if inside and not _within(real, Path(os.path.realpath(folder))):
        return None
    return real if real.is_file() else None


# ── what a model names ────────────────────────────────────────────────────────


def check_model(model: Path) -> Optional[Dict[str, Any]]:
    """Refuse a model that names a file on another host or, for a GLB or OBJ, outside its folder.

    Returns a GLB's JSON document (None for FBX and OBJ). Raises
    :class:`ModelFileError`.
    """
    suffix = model.suffix.lower()
    try:
        if suffix == ".glb":
            return _check_glb(model)
        if suffix == ".fbx":
            _check_fbx(model)
        elif suffix == ".obj":
            _check_obj(model)
    except OSError as exc:
        raise ModelFileError("model_unreadable", f"{model.name} could not be read: {exc}") from None
    return None


def _beside(model: Path, written: str, what: str) -> Path:
    """The file *written* names next to *model*; refuses one that may lead outside the model's folder."""
    relative = reference(written)
    if relative is None:
        raise ModelFileError(
            "external_reference", f"{model.name} refers to {what} {written[:200]!r} outside its folder"
        )
    path = model.parent / relative
    # Before following any link: opening a network path authenticates to the remote host.
    if remote(path):
        raise ModelFileError(
            "external_reference", f"{model.name} refers to {what} {written[:200]!r} on a network share"
        )
    real = Path(os.path.realpath(path))
    if network_path(str(real)) or not _within(real, Path(os.path.realpath(model.parent))):
        raise ModelFileError(
            "external_reference", f"{model.name} refers to {what} {written[:200]!r}, which leads outside its folder"
        )
    return real


def _check_glb(model: Path) -> Dict[str, Any]:
    with model.open("rb") as stream:
        header = stream.read(20)
        if len(header) < 20:
            raise ModelFileError("model_unreadable", f"{model.name} is not a GLB file")
        magic, version, _length, size, kind = struct.unpack("<4sIIII", header)
        if magic != _GLB_MAGIC or version != 2 or kind != _GLB_JSON:
            raise ModelFileError("model_unreadable", f"{model.name} is not a glTF 2.0 binary (GLB) file")
        if size > _MAX_GLTF_JSON_BYTES:
            raise ModelFileError("model_unreadable", f"{model.name} has an oversized JSON chunk")
        chunk = stream.read(size)
    if len(chunk) != size:
        raise ModelFileError("model_unreadable", f"{model.name} is cut short")
    try:
        document = json.loads(chunk.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError) as exc:
        raise ModelFileError("model_unreadable", f"{model.name} has no readable glTF JSON: {exc}") from None
    if not isinstance(document, dict):
        raise ModelFileError("model_unreadable", f"{model.name} has no glTF JSON document")
    for section in ("buffers", "images"):
        items = document.get(section) or []
        if not isinstance(items, list):
            raise ModelFileError("model_unreadable", f"{model.name}: {section} is not a list")
        for item in items:
            uri = item.get("uri") if isinstance(item, dict) else None
            if uri is None:
                continue
            if not isinstance(uri, str):
                raise ModelFileError("model_unreadable", f"{model.name}: a {section} uri is not text")
            if uri.startswith("data:"):
                continue
            # glTF separates with "/" only; a loader may still read a backslash as one.
            if "\\" in uri:
                raise ModelFileError("external_reference", f"{model.name} refers to {uri[:200]!r}, a Windows path")
            _beside(model, unquote(uri), f"the {section[:-1]}")
    return document


def _read_at(stream: BinaryIO, at: int, size: int) -> bytes:
    stream.seek(at)
    return stream.read(size)


def _binary_string(stream: BinaryIO, at: int) -> Optional[Tuple[bytes, int]]:
    """The binary FBX string property at *at* (``S``, a 4-byte length, the bytes) and the offset after it."""
    head = _read_at(stream, at, 5)
    if len(head) < 5 or head[:1] != b"S":
        return None
    length = int.from_bytes(head[1:], "little")
    return stream.read(min(length, _MAX_PATH_BYTES)), at + 5 + length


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


def _fbx_paths_at(stream: BinaryIO, at: int, key: bytes) -> List[bytes]:
    """The paths the FBX gives where *key* starts at *at*, read as binary and as ASCII.

    In a binary FBX a node name follows its length byte and comes before its
    string property, and a property is a run of string properties (name, type,
    flag, label, value). In an ASCII FBX the line is read without its comment,
    and a line of text longer than what is read is refused rather than left
    unchecked.
    """
    begin = max(0, at - _MAX_PATH_BYTES)
    before = _read_at(stream, begin, at - begin)
    end = at + len(key)
    if key in _FBX_BINARY_BEFORE:
        binary = before.endswith(_FBX_BINARY_BEFORE[key])
        label = _binary_string(stream, end) if binary else None
        value = _binary_string(stream, label[1]) if label is not None else None
    else:
        value = _binary_string(stream, end) if before[-1:] == bytes([len(key)]) else None
    paths = [] if value is None else [value[0]]
    after = _read_at(stream, at, 2 * _MAX_PATH_BYTES)
    if value is None:
        spread = _FBX_ASCII_AFTER.match(after)
        if spread is not None:
            paths.append(next(group for group in spread.groups() if group is not None))
        elif len(after) == 2 * _MAX_PATH_BYTES and _FBX_ASCII_KEY_ONLY.fullmatch(after):
            raise ModelFileError("model_unreadable", "a texture path of the FBX is too far from its key to check")
    window = before + after
    line_start = window.rfind(b"\n", 0, len(before)) + 1
    line_end = window.find(b"\n", len(before))
    line = window[line_start : len(window) if line_end < 0 else line_end]
    cut = (begin > 0 and not line_start) or (line_end < 0 and len(after) == 2 * _MAX_PATH_BYTES)
    if value is None and cut and not _CONTROL.search(line):
        raise ModelFileError("model_unreadable", "a line of the FBX is too long to check for texture paths")
    for match in _FBX_ASCII_PATH.finditer(_uncommented(line)):
        paths.append(next(group for group in match.groups() if group is not None))
    return paths


def _fbx_paths(stream: BinaryIO) -> Iterator[bytes]:
    """Each path an FBX (binary or ASCII) gives, as written; read in pieces."""
    offset, tail, keys = 0, b"", 0
    while True:
        stream.seek(offset + len(tail))
        chunk = stream.read(_CHUNK)
        if not chunk:
            return
        data = tail + chunk
        for match in _FBX_PATH_KEY.finditer(data):
            # A key that ends inside the tail was found with the previous piece.
            if match.end() <= len(tail):
                continue
            keys += 1
            if keys > _MAX_FBX_PATHS:
                raise ModelFileError("model_unreadable", f"the FBX gives more than {_MAX_FBX_PATHS} paths to check")
            yield from _fbx_paths_at(stream, offset + match.start(), match.group())
        # A key cut by the end of this piece is found whole with the next one.
        keep = min(len(data), len(b"RelativeFilename") - 1)
        offset, tail = offset + len(data) - keep, data[len(data) - keep :]


def _check_fbx(model: Path) -> None:
    """Refuse an FBX that gives a path on another host, or a local one through a link to a network
    share; every path in the file is read. Painter writes the media an FBX embeds into the
    ``<name>.fbm`` folder beside it, so that folder must not lead to a share either."""
    if remote(model.parent / f"{model.stem}.fbm"):
        raise ModelFileError("external_reference", f"{model.stem}.fbm beside {model.name} leads to a network share")
    seen = set()
    try:
        with model.open("rb") as stream:
            for raw in _fbx_paths(stream):
                if raw in seen:
                    continue
                seen.add(raw)
                # A path that is not UTF-8 still reaches the host.
                name = raw.decode("utf-8", "replace")
                if other_host(name) or reaches_network(name, [model.parent]):
                    raise ModelFileError(
                        "external_reference", f"{model.name} names a file on another host: {name[:200]!r}"
                    )
    except ModelFileError as exc:
        if exc.code == "model_unreadable":
            raise ModelFileError("model_unreadable", f"{model.name}: {exc}") from None
        raise


def _obj_libraries(model: Path) -> List[str]:
    """The text after each ``mtllib`` of an OBJ, read in pieces."""
    found: List[str] = []
    carry = b""
    with model.open("rb") as stream:
        while True:
            chunk = stream.read(_CHUNK)
            data = carry + chunk
            cut = max(data.rfind(b"\n"), data.rfind(b"\r")) + 1 if chunk else len(data)
            lines, carry = data[:cut], data[cut:]
            for match in _OBJ_LIBRARY.finditer(lines):
                found.append(match.group(1).decode("utf-8", "replace").strip())
                if len(found) > _MAX_OBJ_LIBRARIES:
                    raise ModelFileError(
                        "model_unreadable", f"{model.name} names more than {_MAX_OBJ_LIBRARIES} material libraries"
                    )
            if len(carry) > _MAX_OBJ_LINE:
                if _OBJ_LIBRARY_START.match(carry):
                    raise ModelFileError("model_unreadable", f"{model.name} has an mtllib line too long to check")
                # The rest of this line cannot start an mtllib line.
                carry = b"-"
            if not chunk:
                return found


def _names(text: str) -> List[str]:
    """The whole text and each word of it: a name may hold spaces, or a line may list several."""
    words = [word.strip('"') for word in text.split()]
    return list(dict.fromkeys([text.strip().strip('"')] + words))


def _check_obj(model: Path) -> None:
    """Refuse an OBJ whose material libraries leave its folder or name an image on another host."""
    for line in _obj_libraries(model):
        for name in _names(line):
            if not name:
                continue
            library = _beside(model, name, "the material library")
            # Whatever its name: the OBJ reader reads the file mtllib gives.
            if library.is_file():
                _check_mtl(model, library)


def _check_mtl(model: Path, library: Path) -> None:
    if library.stat().st_size > _MAX_MTL_BYTES:
        raise ModelFileError("model_unreadable", f"{library.name}, which {model.name} reads, is too large to check")
    text = library.read_bytes().decode("utf-8", "replace")
    for line in text.splitlines():
        parts = line.split(None, 1)
        if len(parts) != 2:
            continue
        keyword = parts[0].lower()
        if not keyword.startswith("map_") and keyword not in _MTL_MAPS:
            continue
        for name in _names(parts[1]):
            if other_host(name) or reaches_network(name, [library.parent, model.parent]):
                raise ModelFileError(
                    "external_reference",
                    f"{library.name}, which {model.name} reads, names an image on another host: {name[:200]!r}",
                )
