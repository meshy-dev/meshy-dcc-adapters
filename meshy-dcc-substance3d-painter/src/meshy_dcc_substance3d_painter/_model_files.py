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

A listed texture is a local image file. Where it leads, with links followed,
is compared with where the model's folder leads: one that ends up elsewhere
must not be a link or junction, nor go through one on its way (only the
folders macOS keeps as links right below the root, such as ``/tmp``, do not
count).

Messages name files, never the folders they are in.
"""

from __future__ import annotations

import json
import os
import posixpath
import re
import stat
import struct
import sys
from pathlib import Path, PurePosixPath
from typing import Any, BinaryIO, Dict, Iterator, List, Optional, Sequence, Set, Tuple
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
# The extended form of a local drive path, \\?\C:\..., in any mix of slashes.
_EXTENDED_DRIVE = re.compile(r"^[\\/]{2}\?[\\/]([A-Za-z]:[\\/].*)$", re.DOTALL)
# Folders macOS and Linux mount from the host a path names on its first look.
_AUTOMOUNTED = re.compile(r"^/+(?:net|network)(?:/|$)", re.IGNORECASE)
# How Windows writes where a link or junction leads on a local drive: \\?\C:\... or \??\C:\....
_LOCAL_TARGET = re.compile(r"^(?:[\\/]{2}\?|[\\/]\?\?)[\\/](?P<drive>[A-Za-z]:[\\/].*)$", re.DOTALL)
_CONTROL_TEXT = re.compile(r"[\x00-\x1f\x7f]+")
# The folders right below the root that macOS keeps as links into /private.
_ROOT_ALIASES = frozenset(("tmp", "var", "etc")) if sys.platform == "darwin" else frozenset()

_GLB_MAGIC = b"glTF"
_GLB_JSON = 0x4E4F534A
_MAX_GLTF_JSON_BYTES = 64 * 1024 * 1024
_MAX_GLB_CHUNKS = 1000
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
# What is read of a key whose path lies past what is read: the key and any of what comes before
# the path in _FBX_ASCII_AFTER, the start of the path included, and nothing else.
_FBX_ASCII_KEY_ONLY = re.compile(
    rb'(?:RelativeFilename|FileName|Filename)\s*(?::\s*(?:"[^"]*)?)?'
    rb'|(?:XRefUrl|charptr)"\s*(?:,\s*(?:"[^"]*(?:"\s*(?:,\s*(?:"[^"]*)?)?)?)?)?'
)
# What comes right before a key that is part of a longer name, such as Original|FileName.
_FBX_LONGER_NAME = re.compile(rb"[\w|]\Z")
_LINE_END = re.compile(rb"(\r\n|\r|\n)")
_CONTROL = re.compile(rb"[\x00-\x08\x0b\x0c\x0e-\x1f]")
# A line ends at LF, CRLF or a lone CR.
_OBJ_LIBRARY = re.compile(rb"(?:(?<=[\r\n])|\A)[ \t]*mtllib[ \t]+([^\r\n]*)", re.IGNORECASE)
_OBJ_LIBRARY_START = re.compile(rb"[ \t]*mtllib", re.IGNORECASE)
# mtllib as one statement, once lines are joined.
_OBJ_STATEMENT = re.compile(r"[ \t]*mtllib[ \t]+(.*)", re.IGNORECASE | re.DOTALL)
# A backslash at the end of a line (spaces and tabs may follow it): readers may carry the statement on.
_CARRIED_END = re.compile(rb"\\[ \t]*(?:\r\n|\r|\n|\Z)")
# mtllib starting a line (after spaces), parted by lines that end in a backslash (a reader that joins
# them reads it whole) or on a line that ends in one; any other mtllib is read as it is (_OBJ_LIBRARY).
# Only a line's first word can be a statement, so each line is looked at once.
_CARRIED_GAP = rb"(?:\\[ \t]*(?:\r\n|\r|\n))"
_OBJ_LIBRARY_PARTED = re.compile(
    rb"(?:(?<=[\r\n])|\A)[ \t]*(?:"
    + b"|".join(
        b"mtllib"[:at] + _CARRIED_GAP + b"+" + (_CARRIED_GAP + b"*").join(bytes([c]) for c in b"mtllib"[at:])
        for at in range(1, 6)
    )
    + rb"|mtllib(?=[^\r\n]*\\[ \t]*(?:\r\n|\r|\n|\Z)))",
    re.IGNORECASE,
)
_MAX_CARRIED_LINES = 64
_MAX_OBJ_LINE = 64 * 1024
_MAX_OBJ_LIBRARIES = 1000
_MAX_MTL_BYTES = 16 * 1024 * 1024
_MAX_MTL_NAMES = 100_000
# Words a material statement may have: its options come before the file name.
_MAX_WORDS = 64
# The MTL statements that name an image.
_MTL_MAPS = ("bump", "disp", "decal", "refl", "norm")
_MTL_LINE_END = re.compile(r"\r\n|\r|\n")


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
    try:
        import ctypes

        drive_remote = 4
        return ctypes.windll.kernel32.GetDriveTypeW(match.group(1) + "\\") == drive_remote
    except (AttributeError, OSError):
        return False


def local_form(path: str) -> str:
    """*path* with the extended form of a drive path (``\\\\?\\C:\\x``) read as ``C:\\x``.

    Meshy DCC Core sends that form on Windows. Any other device form is left
    for :func:`network_path` to refuse.
    """
    extended = _EXTENDED_DRIVE.match(path.strip())
    return extended.group(1) if extended else path


def network_path(path: str) -> bool:
    """Whether *path* is on another host or names a device; read from the text alone.

    UNC (``\\\\server\\share``, ``//server/share``, ``\\\\?\\UNC\\``), device paths
    (``\\\\.\\``), the NT namespace (``\\??\\``, which reaches shares too), on Windows a
    drive mapped to a network share, and elsewhere a path under the automounted
    ``/net`` or ``/Network``, in any spelling that comes down to one.
    """
    text = local_form(path.strip())
    slashed = text.replace("\\", "/")
    if slashed.startswith(("//", "/??/")):
        return True
    if os.name != "nt" and _AUTOMOUNTED.match(posixpath.normpath(slashed)):
        return True
    return _remote_drive(text)


def other_host(name: str) -> bool:
    """A path on a network share or a device, or a URL (``file:``, ``https:`` ...)."""
    text = name.strip()
    return network_path(text) or bool(_SCHEME.match(text))


def link_reaches_network(path: str) -> bool:
    """Whether the way to *path* reaches a network path, read part by part without opening a target.

    Each part is read with ``os.readlink``, which reads a link (or a Windows
    junction) itself; ``is_file()`` and ``realpath()`` would open what it points
    at. A link is followed only once where it points is known to be local, and
    ``..`` goes up from where the links so far have led, so each place on the
    way is checked before it is read. A link Windows writes as ``\\\\?\\C:\\...``
    is followed as ``C:\\...``; any other device path (a volume without a
    drive letter too) does not count as local.
    """
    pending = list(Path(path).parts)
    if not pending:
        return False
    current = Path(pending.pop(0))
    hops = 0
    while pending:
        part = pending.pop(0)
        current = current.parent if part == ".." else current / part
        if network_path(str(current)):
            return True
        try:
            target = os.readlink(current)
        except (OSError, ValueError):
            continue
        hops += 1
        local = _LOCAL_TARGET.match(target)
        target = local.group("drive") if local else target
        if hops > 40 or network_path(target):
            return True
        followed = Path(target) if Path(target).is_absolute() else current.parent / target
        pending = list(followed.parts) + pending
        current = Path(pending.pop(0))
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


def through_link(path: Path) -> bool:
    """Whether *path* is a link or junction, or goes through one on its way; follows nothing.

    The one exception: on macOS ``/tmp``, ``/var`` and ``/etc`` lead into
    ``/private``, the system's own links, so they do not count on the way (as
    the file itself they do). A junction right below a Windows drive counts: a
    user may make one there. Call it only once *path* is known to be local.
    """
    parts = Path(local_form(str(path))).parts
    if not parts:
        return False
    current = Path(parts[0])
    last = len(parts) - 1
    for depth, part in enumerate(parts[1:], 1):
        current = current / part
        if depth == 1 and depth < last and part.lower() in _ROOT_ALIASES:
            continue
        if is_link(current):
            return True
    return False


def resolved(path: Path) -> Optional[Path]:
    """Where *path* leads once links are followed, in its local form; None for a network path, one a
    link leads to the network, or one that cannot be resolved. Nothing is opened before then."""
    if remote(path):
        return None
    try:
        real = Path(local_form(os.path.realpath(path)))
    except (OSError, ValueError):
        return None
    return None if network_path(str(real)) else real


def reason(exc: BaseException, *paths: Any) -> str:
    """What *exc* says, without a local folder: the system's message for an ``OSError`` without the file
    names it carries, any other error's text with each of *paths* cut to its last name; no control characters."""
    if isinstance(exc, OSError) and exc.strerror:
        text = exc.strerror
    else:
        text = str(exc)
        forms: Dict[str, str] = {}
        for item in paths:
            # Windows tools may write a path with either slash, and \\?\C:\x as C:\x; a path quoted
            # with repr (as shutil's errors are) has its backslashes doubled and other characters escaped.
            for spelling in dict.fromkeys((str(item), local_form(str(item)))):
                name = re.split(r"[\\/]", spelling.rstrip("\\/"))[-1] or "..."
                slashed = spelling.replace("\\", "/")
                for form in (spelling, slashed, repr(spelling)[1:-1], repr(slashed)[1:-1]):
                    if len(form) > 1:
                        forms[form] = name
        for form in sorted(forms, key=len, reverse=True):
            text = text.replace(form, forms[form])
    return _CONTROL_TEXT.sub(" ", text).strip() or type(exc).__name__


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

    *value* is an absolute path to a local image file. Both it and *folder*
    (the model's) are resolved before they are compared, so two names for one
    folder (``/tmp`` and ``/private/tmp``, ``\\\\?\\C:\\`` and ``C:\\``) do not
    matter. One that leads inside the folder is read; one that leads elsewhere
    must not go through a link or junction (:func:`through_link`): a link in
    the model's folder that leads out of it is one. Nothing is opened before
    the path is known to be local.
    """
    if not isinstance(value, str) or not value or "\x00" in value:
        return None
    given = Path(local_form(value))
    if not given.is_absolute() or given.suffix.lower() not in TEXTURE_SUFFIXES:
        return None
    real = resolved(given)
    if real is None or real.suffix.lower() not in TEXTURE_SUFFIXES:
        return None
    home = resolved(folder)
    if (home is None or not _within(real, home)) and through_link(given):
        return None
    try:
        return real if real.is_file() else None
    except OSError:
        return None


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
            damage = fbx_damage(model)
            if damage is not None:
                raise ModelFileError("model_unreadable", f"{model.name} {damage}")
        elif suffix == ".obj":
            _check_obj(model)
    except OSError as exc:
        raise ModelFileError("model_unreadable", f"{model.name} could not be read ({reason(exc)})") from None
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
    real, home = resolved(path), resolved(model.parent)
    if real is None or home is None or not _within(real, home):
        raise ModelFileError(
            "external_reference", f"{model.name} refers to {what} {written[:200]!r}, which leads outside its folder"
        )
    return real


def _single_keys(pairs: List[Tuple[str, Any]]) -> Dict[str, Any]:
    """A JSON object, refused when it gives a key twice: readers differ on which one counts."""
    document: Dict[str, Any] = {}
    for key, value in pairs:
        if key in document:
            raise ValueError(f"the key {key[:100]!r} is given twice")
        document[key] = value
    return document


def _check_glb(model: Path) -> Dict[str, Any]:
    cut_short = ModelFileError("model_unreadable", f"{model.name} is cut short")
    with model.open("rb") as stream:
        header = stream.read(20)
        if len(header) < 20:
            raise ModelFileError("model_unreadable", f"{model.name} is not a GLB file")
        magic, version, length, size, kind = struct.unpack("<4sIIII", header)
        if magic != _GLB_MAGIC or version != 2 or kind != _GLB_JSON:
            raise ModelFileError("model_unreadable", f"{model.name} is not a glTF 2.0 binary (GLB) file")
        # The header gives the whole file's length: Painter waits on a binary chunk that is not all there.
        if length < 20 + size or os.fstat(stream.fileno()).st_size < length:
            raise cut_short
        if size > _MAX_GLTF_JSON_BYTES:
            raise ModelFileError("model_unreadable", f"{model.name} has an oversized JSON chunk")
        chunk = stream.read(size)
        if len(chunk) != size:
            raise cut_short
        # Each chunk after the JSON one ends inside that length too.
        at, chunks = 20 + size, 1
        while at + 8 <= length:
            chunks += 1
            head = _read_at(stream, at, 8)
            if len(head) < 8 or chunks > _MAX_GLB_CHUNKS:
                raise cut_short
            at += 8 + struct.unpack("<I", head[:4])[0]
            if at > length:
                raise cut_short
        # Fewer than 8 bytes left inside that length are a chunk header cut short.
        if at != length:
            raise cut_short
    try:
        document = json.loads(chunk.decode("utf-8"), object_pairs_hook=_single_keys)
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


def _without_comments(text: bytes) -> bytes:
    """ASCII FBX text with each line's ``;`` comment taken out; the line ends stay."""
    pieces = _LINE_END.split(text)
    return b"".join(piece if index % 2 else _uncommented(piece) for index, piece in enumerate(pieces))


def _fbx_paths_at(stream: BinaryIO, at: int, key: bytes) -> List[bytes]:
    """The paths the FBX gives where *key* starts at *at*, read as binary and as ASCII.

    In a binary FBX a node name follows its length byte and comes before its
    string property, and a property is a run of string properties (name, type,
    flag, label, value). In an ASCII FBX a line ends at LF, CRLF or a lone CR
    and is read without its comment; a key in a comment, or ending a longer
    name (``Original|FileName``), gives no path; the path may follow on a later
    line. A line of text longer than what is read is refused rather than left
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
    window = before + after
    line_start = max(window.rfind(b"\n", 0, len(before)), window.rfind(b"\r", 0, len(before))) + 1
    ends = [index for index in (window.find(b"\n", len(before)), window.find(b"\r", len(before))) if index >= 0]
    line_end = min(ends) if ends else -1
    line = window[line_start : len(window) if line_end < 0 else line_end]
    cut = (begin > 0 and not line_start) or (line_end < 0 and len(after) == 2 * _MAX_PATH_BYTES)
    if value is None and cut and not _CONTROL.search(line):
        raise ModelFileError("model_unreadable", "a line of the FBX is too long to check for texture paths")
    # A key in a comment or in another quoted string gives no path. The key of a property line
    # (XRefUrl, charptr) is itself quoted; FileName and the like are not.
    quoted = key in _FBX_BINARY_BEFORE
    lead = window[line_start : len(before)]
    not_a_key = _uncommented(lead) != lead or lead.count(b'"') % 2 != quoted
    if value is None and not not_a_key and not _FBX_LONGER_NAME.search(lead):
        text = _without_comments(b'"' * quoted + after)[quoted:]
        spread = _FBX_ASCII_AFTER.match(text)
        if spread is not None:
            paths.append(next(group for group in spread.groups() if group is not None))
        elif len(after) == 2 * _MAX_PATH_BYTES and _FBX_ASCII_KEY_ONLY.fullmatch(text):
            raise ModelFileError("model_unreadable", "a texture path of the FBX is too far from its key to check")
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


# How a binary FBX starts: this, 0x1A, the byte order (0 little-endian) and a 4-byte version.
_FBX_BINARY = b"Kaydara FBX Binary  \x00"
_FBX_HEAD_BYTES = 27
# An FBX in text: a quoted string or a comment (what they hold does not count), or a brace.
_FBX_BRACE = re.compile(rb'"[^"]*"|;[^\r\n]*|([{}])')


def fbx_damage(model: Path) -> Optional[str]:
    """Why *model* is no whole FBX, or None.

    Only what the format rules out counts: a file that is empty or neither a binary nor a text FBX, a
    binary FBX whose list of top-level nodes does not end inside the file, or a text FBX with a brace
    left open. None is no proof that the model can be read.
    """
    size = model.stat().st_size
    with model.open("rb") as stream:
        head = stream.read(_MAX_PATH_BYTES)
        if not head.strip():
            return "is empty"
        if head.startswith(_FBX_BINARY):
            position = _FBX_HEAD_BYTES
            if size <= position:
                return "is cut short"
            if head[22]:
                return None
            (version,) = struct.unpack("<I", head[23:27])
            width = 8 if version >= 7500 else 4
            while True:
                # A node starts with where it ends, two more numbers and a length; one of zeros closes the list.
                record = _read_at(stream, position, 3 * width + 1)
                if len(record) <= 3 * width:
                    return "is cut short"
                end = int.from_bytes(record[:width], "little")
                if end == 0:
                    return None
                if end <= position or end > size:
                    return "is cut short or damaged"
                position = end
        if _CONTROL.search(head):
            return "is not an FBX file"
        # Counting every brace is quick; telling those in strings and comments apart is not.
        stream.seek(0)
        opened = closed = 0
        for piece in iter(lambda: stream.read(_CHUNK), b""):
            opened += piece.count(b"{")
            closed += piece.count(b"}")
        if opened and opened == closed:
            return None
        stream.seek(0)
        braces = [match.group(1) for match in _FBX_BRACE.finditer(stream.read()) if match.group(1)]
    if not braces:
        return "is not an FBX file"
    return "is cut short" if braces.count(b"{") > braces.count(b"}") else None


def lacks(model: Path, document: Optional[Dict[str, Any]]) -> Optional[str]:
    """What Painter would miss in *model*; *document* is a GLB's JSON.

    ``mesh`` when no mesh has faces, ``uv`` when none of those has texture coordinates, ``some uv`` when one of
    them has none, else None (also for an FBX that cannot be followed).
    """
    if document is not None:
        meshes: Optional[List[bool]] = _glb_meshes(document)
    else:
        meshes = _obj_meshes(model) if model.suffix.lower() == ".obj" else _fbx_meshes(model)
    if meshes is None:
        return None
    if not meshes:
        return "mesh"
    if all(meshes):
        return None
    return "some uv" if any(meshes) else "uv"


def _glb_meshes(document: Dict[str, Any]) -> List[bool]:
    """For each part of a GLB with faces, whether it has texture coordinates (the first set, the one Painter
    reads). A mesh no node of the scene uses does not count."""

    def items(key: str) -> List[Any]:
        value = document.get(key)
        return value if isinstance(value, list) else []

    def item(key: str, index: Any) -> Dict[str, Any]:
        found = items(key)[index] if isinstance(index, int) and 0 <= index < len(items(key)) else None
        return found if isinstance(found, dict) else {}

    scenes = items("scenes")
    if scenes:
        roots = item("scenes", document.get("scene", 0)).get("nodes")
        waiting = list(roots) if isinstance(roots, list) else []
    else:
        waiting = list(range(len(items("nodes"))))
    seen: Set[int] = set()
    used: Set[int] = set()
    while waiting:
        index = waiting.pop()
        if not isinstance(index, int) or index in seen:
            continue
        seen.add(index)
        node = item("nodes", index)
        if isinstance(node.get("mesh"), int):
            used.add(node["mesh"])
        if isinstance(node.get("children"), list):
            waiting.extend(node["children"])
    parts: List[bool] = []
    # A selected scene with no meshes must stay empty, even when other scenes have geometry.
    if not scenes and not used:
        used.update(range(len(items("meshes"))))
    for index in used:
        primitives = item("meshes", index).get("primitives")
        for primitive in primitives if isinstance(primitives, list) else []:
            attributes = primitive.get("attributes") if isinstance(primitive, dict) else None
            # Painter drops points and lines.
            if not isinstance(attributes, dict) or primitive.get("mode", 4) not in (4, 5, 6):
                continue
            count = item("accessors", primitive.get("indices", attributes.get("POSITION"))).get("count")
            if not isinstance(count, int) or count >= 3:
                parts.append("TEXCOORD_0" in attributes)
    return parts


# The statements of an OBJ that matter here: what starts another mesh (an object, a group or a material), a face,
# a face with texture coordinates (1/1), and such a coordinate. Each is looked for from the end of the line before,
# in lines that all end in \n: finding one of two characters takes several times longer.
_OBJ_PART = re.compile(rb"\n[ \t]*(o|g|usemtl)(?:[ \t]+([^\n]*))?(?=\n|\Z)")
_OBJ_FACE = re.compile(rb"\n[ \t]*f(?:[ \t]+[^\s]+){3}")
_OBJ_FACE_UV = re.compile(rb"\n[ \t]*f[ \t][^\n]*?\d/-?\d")
_OBJ_UV = re.compile(rb"\n[ \t]*vt[ \t]")
# An OBJ statement goes on in the next line after a backslash.
_CONTINUED = re.compile(rb"\\(?:\r\n|\r|\n)")


def _obj_meshes(model: Path) -> List[bool]:
    """For each mesh of an OBJ with faces, whether one of them has texture coordinates (a reader fills in the
    others of that mesh)."""
    meshes: Dict[Tuple[bytes, bytes], bool] = {}
    name = material = b""
    declared = False
    with model.open("rb") as stream:
        for lines in _whole_lines(stream):
            lines = b"\n" + (_CONTINUED.sub(b" ", lines) if b"\\" in lines else lines).replace(b"\r", b"\n")
            declared = declared or _OBJ_UV.search(lines) is not None
            begin = 0
            for part in [*_OBJ_PART.finditer(lines), None]:
                end = len(lines) if part is None else part.start()
                mesh = (name, material)
                if not meshes.get(mesh):
                    if _OBJ_FACE_UV.search(lines, begin, end):
                        meshes[mesh] = True
                    elif mesh not in meshes and _OBJ_FACE.search(lines, begin, end):
                        meshes[mesh] = False
                if part is not None:
                    begin = part.end()
                    called = (part.group(2) or b"").strip()
                    if part.group(1) == b"usemtl":
                        material = called
                    else:
                        name = called
    return [declared and uv for uv in meshes.values()]


# In an FBX in text: an object that may be a mesh (Model in FBX 6), its faces (their number, or the first of
# them in FBX 6) and its texture coordinates.
_FBX_PART = re.compile(rb"\n[ \t]*(Geometry|Model|PolygonVertexIndex|LayerElementUV)[ \t]*:[ \t]*(\*?-?\d+)?")
# The same two wherever they are: an FBX may have several of these on one line.
_FBX_KEYS = (re.compile(rb"PolygonVertexIndex[ \t]*:"), re.compile(rb"LayerElementUV[ \t]*:"))


def _fbx_meshes(model: Path) -> Optional[List[bool]]:
    """For each mesh of an FBX with faces, whether it has texture coordinates; None when that cannot be told."""
    with model.open("rb") as stream:
        head = stream.read(_FBX_HEAD_BYTES)
        if head.startswith(_FBX_BINARY):
            if len(head) < _FBX_HEAD_BYTES or head[22]:
                return None
            (version,) = struct.unpack("<I", head[23:27])
            try:
                return _fbx_binary_meshes(stream, model.stat().st_size, 8 if version >= 7500 else 4)
            except ValueError:
                return None
        stream.seek(0)
        meshes: List[bool] = []
        faces = uv = False
        for lines in _whole_lines(stream):
            found = [part.groups() for part in _FBX_PART.finditer(b"\n" + lines.replace(b"\r", b"\n"))]
            keys = sum(key in (b"PolygonVertexIndex", b"LayerElementUV") for key, _ in found)
            if keys != sum(len(key.findall(lines)) for key in _FBX_KEYS):
                return None
            for key, value in found:
                if key == b"PolygonVertexIndex":
                    if value is None:
                        return None
                    faces = value != b"*0"
                elif key == b"LayerElementUV":
                    uv = True
                else:
                    if faces:
                        meshes.append(uv)
                    faces = uv = False
        return [*meshes, uv] if faces else meshes


def _fbx_binary_meshes(stream: BinaryIO, size: int, width: int) -> List[bool]:
    meshes = []
    for name, _values, begin, end in _fbx_records(stream, _FBX_HEAD_BYTES, size, width):
        if name != b"Objects":
            continue
        for kind, _values, first, last in _fbx_records(stream, begin, end, width):
            if kind not in (b"Geometry", b"Model"):
                continue
            parts = {part: values for part, values, _, _ in _fbx_records(stream, first, last, width)}
            faces = parts.get(b"PolygonVertexIndex", b"")
            # An array starts with its type and length; FBX 6 has one value per corner instead.
            if faces and not (faces[:1] in b"il" and faces[1:5] == b"\0\0\0\0"):
                meshes.append(b"LayerElementUV" in parts)
    return meshes


def _fbx_records(stream: BinaryIO, at: int, end: int, width: int) -> Iterator[Tuple[bytes, bytes, int, int]]:
    """The nodes of a binary FBX from *at* to *end*: the name, how the values start, and where the nodes inside it
    start and end."""
    size = 3 * width + 1
    while at + size <= end:
        head = _read_at(stream, at, size)
        last, length = (int.from_bytes(head[n * width : (n + 1) * width], "little") for n in (0, 2))
        if last == 0:
            return
        begin = at + size + head[-1] + length
        if begin > last or last > end:
            raise ValueError("a node of the FBX ends outside the one it is in")
        yield stream.read(head[-1]), stream.read(min(length, 5)), begin, last
        at = last


def _whole_lines(stream: BinaryIO) -> Iterator[bytes]:
    """The file in pieces that end where a line does, and not at a backslash that carries the line on."""
    carry = b""
    while True:
        chunk = stream.read(_CHUNK)
        lines = carry + chunk
        if not chunk:
            if lines:
                yield lines
            return
        cut = max(lines.rfind(b"\n"), lines.rfind(b"\r")) + 1
        if not cut or lines[max(0, cut - 3) : cut].rstrip(b"\r\n").endswith(b"\\"):
            carry = lines
            continue
        yield lines[:cut]
        carry = lines[cut:]


def _obj_libraries(model: Path) -> List[str]:
    """The text after each ``mtllib`` of an OBJ, read in pieces; lines ending in a backslash are read
    every way a reader may read them (see :func:`_carried_libraries`)."""
    found: Dict[str, None] = {}
    carry = b""
    statements = 0

    def add(text: str, statement: bool) -> None:
        # Each mtllib line counts; the readings of lines carried on count once each.
        nonlocal statements
        statements += statement
        found[text.strip()] = None
        if statements > _MAX_OBJ_LIBRARIES or len(found) > _MAX_OBJ_LIBRARIES:
            raise ModelFileError(
                "model_unreadable", f"{model.name} names more than {_MAX_OBJ_LIBRARIES} material libraries"
            )

    with model.open("rb") as stream:
        while True:
            chunk = stream.read(_CHUNK)
            data = carry + chunk
            cut = max(data.rfind(b"\n"), data.rfind(b"\r")) + 1 if chunk else len(data)
            lines, carry = data[:cut], data[cut:]
            texts, held = _carried_libraries(lines, model.name, whole=not chunk)
            if chunk and _ends_parting(lines):
                # The next piece may go on with an mtllib these last lines part.
                start = _open_run_start(lines)
                if start is None:
                    raise _too_far(model.name)
                held = start if held is None else min(held, start)
            # Lines kept for the next piece are read with it.
            for match in _OBJ_LIBRARY.finditer(lines, 0, len(lines) if held is None else held):
                add(match.group(1).decode("utf-8", "replace"), True)
            for text in texts:
                add(text, False)
            if held is not None:
                # An mtllib carried on past this piece is read again with the next one, whole.
                carry = data[held:]
                if len(carry) > _MAX_OBJ_LINE:
                    raise _too_far(model.name)
            elif len(carry) > _MAX_OBJ_LINE:
                rest = carry.lstrip(b" \t")
                if len(rest) <= _MAX_OBJ_LINE:
                    # Spaces before a statement say nothing: what follows them may still be mtllib.
                    carry = rest
                elif _OBJ_LIBRARY_START.match(rest):
                    raise ModelFileError("model_unreadable", f"{model.name} has an mtllib line too long to check")
                else:
                    # The rest of this line cannot start an mtllib line.
                    carry = b"-"
            if not chunk:
                return list(found)


def _too_far(where: str) -> ModelFileError:
    return ModelFileError(
        "model_unreadable", f"{where} carries an mtllib statement on further than this connector checks"
    )


def _line_end(data: bytes, at: int) -> int:
    """Where the line just before *at* (the start of the next line) stops, without its line end."""
    end = at - 1
    return end - 1 if data[end] == 0x0A and end > 0 and data[end - 1] == 0x0D else end


def _ends_parting(lines: bytes) -> bool:
    """Whether the last line of *lines* (which ends at a line end) is, before the backslash it ends in,
    only spaces and letters of ``mtllib``: a reader that joins lines may read an mtllib through it."""
    if not lines:
        return False
    end = _line_end(lines, len(lines))
    while end > 0 and lines[end - 1] in b" \t":
        end -= 1
    if not (end > 0 and lines[end - 1] == 0x5C):
        return False
    end -= 1
    letters = end
    while letters > 0 and end - letters < 7 and lines[letters - 1] in b"mtlibMTLIB":
        letters -= 1
    before = letters
    while before > 0 and lines[before - 1] in b" \t":
        before -= 1
    return lines[letters:end].lower() in b"mtllib" and (before == 0 or lines[before - 1] in b"\r\n")


def _open_run_start(lines: bytes) -> Optional[int]:
    """Where the lines that end *lines* in a backslash start; None when they are more than
    :data:`_MAX_CARRIED_LINES` lines or :data:`_MAX_OBJ_LINE` bytes."""
    at, lowest = len(lines), max(0, len(lines) - _MAX_OBJ_LINE)
    for _ in range(_MAX_CARRIED_LINES + 1):
        if at == 0:
            return 0
        end = _line_end(lines, at)
        if not _ends_carried(lines, end):
            return at
        start = max(lines.rfind(b"\n", lowest, end), lines.rfind(b"\r", lowest, end)) + 1
        if not start and lowest:
            return None
        at = start
    return None


def _ends_carried(data: bytes, end: int) -> bool:
    """Whether the line of *data* that ends at *end* (its line end, or the end of the text) ends in a backslash."""
    while end > 0 and data[end - 1] in b" \t":
        end -= 1
    return end > 0 and data[end - 1] == 0x5C


def _carried_libraries(lines: bytes, where: str, whole: bool) -> Tuple[List[str], Optional[int]]:
    """(the text after each ``mtllib`` that lines a backslash carries on may give, where the first one
    that carries on past *lines* starts, or None).

    *lines* ends at a line end unless it is the *whole* rest of the file. A
    reader may start a statement at any line, so the lines from the one where
    ``mtllib`` starts (its letters may be parted by such line ends) are read
    every way :func:`_statements` gives; lines before it add only spaces, or
    make it no mtllib statement. A reader that takes each line as it is reads
    what :data:`_OBJ_LIBRARY` finds. One carried on over more than
    :data:`_MAX_CARRIED_LINES` lines or :data:`_MAX_OBJ_LINE` bytes is refused.
    """
    texts: List[str] = []
    if not _CARRIED_END.search(lines):
        return texts, None
    too_far = _too_far(where)
    done = set()
    for found in _OBJ_LIBRARY_PARTED.finditer(lines):
        lowest = max(0, found.start() - _MAX_OBJ_LINE)
        start = max(lines.rfind(b"\n", lowest, found.start()), lines.rfind(b"\r", lowest, found.start())) + 1
        if start in done:
            continue
        # Its lines, up to the first that does not end in a backslash.
        stop, count = found.end(), 1
        while True:
            highest = min(len(lines), start + _MAX_OBJ_LINE + 2)
            ends = [
                index for index in (lines.find(b"\n", stop, highest), lines.find(b"\r", stop, highest)) if index >= 0
            ]
            if not ends:
                if highest < len(lines):
                    raise too_far
                stop = len(lines)
                break
            stop = min(ends)
            if not _ends_carried(lines, stop):
                break
            stop += 2 if lines[stop : stop + 2] == b"\r\n" else 1
            count += 1
            if count > _MAX_CARRIED_LINES:
                raise too_far
            if stop == len(lines) and not whole:
                return texts, start
        if (not start and lowest) or stop - start > _MAX_OBJ_LINE:
            raise too_far
        done.add(start)
        if len(done) > _MAX_OBJ_LIBRARIES:
            raise ModelFileError("model_unreadable", f"{where} has more mtllib statements than this connector checks")
        for statement in _statements(lines[start:stop].decode("utf-8", "replace"), where):
            match = _OBJ_STATEMENT.match(statement)
            if match is not None:
                texts.append(match.group(1))
    return texts, None


def _statements(text: str, where: str) -> Iterator[str]:
    """Each statement a reader may take from *text*.

    Readers differ on a line that ends in a backslash: one carries the
    statement on to the next line, with a space or with nothing between,
    another takes each line as it is, and one may carry some statements on but
    not others (a comment). So each line is a statement as it is, and where
    lines end in a backslash, each of them joined to the lines it carries on
    into, both ways, is one too. Lines carried on over more than
    :data:`_MAX_CARRIED_LINES` lines or :data:`_MAX_OBJ_LINE` characters are
    refused.
    """
    run: List[str] = []
    size = 0
    for line in _MTL_LINE_END.split(text):
        yield line
        bare = line.rstrip(" \t")
        carried = bare.endswith("\\")
        run.append(bare[:-1] if carried else line)
        size += len(line)
        if carried:
            if len(run) > _MAX_CARRIED_LINES or size > _MAX_OBJ_LINE:
                raise ModelFileError(
                    "model_unreadable", f"{where} carries a statement on over more lines than this connector checks"
                )
            continue
        yield from _joined(run)
        run, size = [], 0
    yield from _joined(run)


def _joined(run: List[str]) -> Iterator[str]:
    """Each line of *run* joined to those after it, with a space and with nothing between."""
    for start in range(len(run) - 1):
        for joint in (" ", ""):
            yield joint.join(run[start:])


def _names(text: str, where: str) -> List[str]:
    """Each word of a statement, and the text from each word to the end of the line.

    A line may list several names, a name may hold spaces, and options may
    come before it (``map_Kd -s 1 1 1 my texture.png``).
    """
    text = text.strip()
    starts = [match.start() for match in re.finditer(r"\S+", text)]
    if len(starts) > _MAX_WORDS:
        raise ModelFileError("model_unreadable", f"{where} has a statement with too many words to check")
    names = [text[start:].strip('"') for start in starts] + [word.strip('"') for word in text.split()]
    return list(dict.fromkeys(name for name in names if name))


def _check_obj(model: Path) -> None:
    """Refuse an OBJ whose material libraries leave its folder or name an image on another host."""
    for line in _obj_libraries(model):
        for name in _names(line, model.name):
            # A lone backslash only carries the statement on: the names it carries on to are read with
            # the lines joined.
            if not name or name == "\\":
                continue
            library = _beside(model, name, "the material library")
            # Whatever its name: the OBJ reader reads the file mtllib gives.
            if library.is_file():
                _check_mtl(model, library)


def _check_mtl(model: Path, library: Path) -> None:
    if library.stat().st_size > _MAX_MTL_BYTES:
        raise ModelFileError("model_unreadable", f"{library.name}, which {model.name} reads, is too large to check")
    text = library.read_bytes().decode("utf-8", "replace")
    checked = set()
    for line in _statements(text, library.name):
        parts = line.split(None, 1)
        if len(parts) != 2:
            continue
        keyword = parts[0].lower()
        if not keyword.startswith("map_") and keyword not in _MTL_MAPS:
            continue
        for name in _names(parts[1], library.name):
            if name in checked:
                continue
            checked.add(name)
            if len(checked) > _MAX_MTL_NAMES:
                raise ModelFileError("model_unreadable", f"{library.name} names more files than this connector checks")
            if other_host(name) or reaches_network(name, [library.parent, model.parent]):
                raise ModelFileError(
                    "external_reference",
                    f"{library.name}, which {model.name} reads, names an image on another host: {name[:200]!r}",
                )
