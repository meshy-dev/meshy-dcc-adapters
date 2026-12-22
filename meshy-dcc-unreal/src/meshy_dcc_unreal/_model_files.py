"""The files a model reads beside it, and which of them may be copied into the project.

A model names the files it reads: an FBX its textures and the ``<name>.fbm``
folder of embedded media, an OBJ its ``.mtl`` libraries and the images they
name, a GLB its buffers and images. A scene import request lists more
textures. None of these names is trusted:

- nothing on a network share, or behind a link to one, is opened: on Windows,
  opening such a path already authenticates to the remote host;
- a path a model writes must be relative, without ``..``, a drive or a URL;
- a file in the model's folder must stay inside that folder once links are
  followed, and a listed texture elsewhere must not be a link or junction,
  nor go through one on its way (only the folders macOS keeps as links right
  below the root, such as ``/tmp``, do not count); where a file and the
  folder lead are compared once both are resolved;
- a texture is an image file; no link in the ``.fbm`` folder, or the folder
  itself when it is one, is followed;
- an FBX that gives a path on another host (a network share, a device path or
  a URL), or a local path through a link to a network share, is refused: the
  importer would open it. Every path in the file is read, in pieces.

A file that may not be copied is left out and reported; nothing replaces a
file already planned. Messages name files, never the folders they are in.
"""

from __future__ import annotations

import os
import posixpath
import re
import stat
import struct
import sys
from pathlib import Path, PurePosixPath
from typing import Any, BinaryIO, Dict, Iterable, Iterator, List, Optional, Sequence, Set, Tuple

from meshy_dcc_core.asset_import import ImportWarning, ImportWarningCode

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
# Image files an FBX may name that are never copied; a missing one is still reported.
_OTHER_IMAGES = frozenset((".psd", ".gif"))
MAX_FILES = 1000
# Characters Windows cannot use in a file or folder name.
_UNSAFE = re.compile(r'[\x00-\x1f<>:"/\\|?*]+')
# Names Windows keeps for devices, with or without an extension.
_RESERVED = re.compile(r"^(con|prn|aux|nul|com[0-9]|lpt[0-9])(\..*)?$", re.IGNORECASE)
# A Windows reparse point that stands for another path (a junction, a symbolic link)
# has this bit in its tag; a cloud placeholder such as a OneDrive file does not.
_NAME_SURROGATE = 0x20000000
_FBX_MAGIC = b"Kaydara FBX Binary  \x00"
_FBX_NAMES = (b"FileName", b"Filename", b"RelativeFilename")
_MAX_FBX_NODES = 2_000_000
_MAX_FBX_DEPTH = 64
_MAX_NAME_BYTES = 4096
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
# The FBX is read in pieces, never memory mapped: a file cut short meanwhile
# makes a mapping crash the process instead of raising.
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


class ModelFileError(Exception):
    """A refused model: ``code`` is ``external_reference`` or ``model_unreadable``."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def file_name(text: str, fallback: str) -> str:
    """A file or folder name Unity, Godot and every OS accept, with its extension kept."""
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


def leads_out(folder: Path, path: Path) -> bool:
    """Whether *path*, named below *folder*, leads to a network path or out of *folder* once links are followed."""
    real, home = resolved(path), resolved(folder)
    return real is None or home is None or not _within(real, home)


def placed(
    folder: Path, source: Path, suffixes: Optional[frozenset], anywhere: bool = False
) -> Optional[Tuple[Path, PurePosixPath]]:
    """(the file to copy, its path in the copy folder) for *source*, or None when it is not copied.

    Nothing is opened before the path is known to be local. *source* and
    *folder* (the model's) are resolved before they are compared, so two
    names for one folder (``/tmp`` and ``/private/tmp``, ``\\\\?\\C:\\`` and
    ``C:\\``) do not matter. A file that leads inside the folder keeps its
    place there, as named. A file that leads elsewhere, which only a listed
    texture may (*anywhere*), goes next to the model copy and must not go
    through a link or junction (:func:`through_link`): a link in the model's
    folder that leads out of it is one.
    """
    text = str(source)
    if "\x00" in text:
        return None
    source = Path(local_form(text))
    if not source.is_absolute():
        return None
    if suffixes is not None and source.suffix.lower() not in suffixes:
        return None
    real = resolved(source)
    if real is None or (suffixes is not None and real.suffix.lower() not in suffixes):
        return None
    home = resolved(folder)
    lexical = Path(os.path.normpath(source))
    lexical_folder = Path(os.path.normpath(local_form(str(folder))))
    if home is not None and _within(real, home):
        named_inside = _within(lexical, lexical_folder)
        relative = lexical.relative_to(lexical_folder) if named_inside else real.relative_to(home)
    elif anywhere and not through_link(source):
        relative = Path(lexical.name)
    else:
        return None
    try:
        if not relative.parts or not real.is_file():
            return None
    except OSError:
        return None
    return real, PurePosixPath(*relative.parts)


# ── the copy plan ─────────────────────────────────────────────────────────────


class CopyPlan:
    """The files to copy next to a model copy, each at its own path in the copy folder.

    *taken* are the names already used (the model copy). A file keeps the path
    the model reads it by, an FBX's ``<stem>.fbm`` folder included.
    """

    def __init__(self, folder: Path, taken: Iterable[str]) -> None:
        self.folder = folder
        self.files: Dict[str, Tuple[Path, PurePosixPath]] = {}
        self._sources: Dict[Path, PurePosixPath] = {}
        self._given: Set[Path] = set()
        self._taken = {name.lower() for name in taken}

    def add(
        self,
        source: Path,
        suffixes: Optional[frozenset],
        anywhere: bool = False,
        tag: Optional[str] = None,
    ) -> Optional[PurePosixPath]:
        """Plan to copy *source*: its path in the copy folder, or None when it is not copied.

        A file the model names keeps its place and its name, as the model reads
        it by that name, and is left out when another file has it. A listed
        texture (*tag*, its role) gets a name every OS accepts, with the role
        added when the name is taken.
        """
        spot = placed(self.folder, source, suffixes, anywhere)
        if spot is None:
            return None
        real, relative = spot
        if real in self._sources:
            self._given.add(Path(os.path.normpath(source)))
            return self._sources[real]
        if len(self.files) >= MAX_FILES:
            return None
        parts = list(relative.parts)
        if tag is not None:
            parts = [file_name(part, "texture") for part in parts]
        candidate = PurePosixPath(*parts)
        number = 1
        while self._used(candidate):
            if tag is None:
                return None
            # A role is a word added to a file name; it never adds a folder.
            label = re.sub(r"[^\w-]+", "_", tag).strip("_") or "texture"
            label = label if number == 1 else f"{label}_{number}"
            candidate = candidate.with_name(f"{PurePosixPath(parts[-1]).stem}_{label}{candidate.suffix}")
            number += 1
        self.files[str(candidate).lower()] = (real, candidate)
        self._sources[real] = candidate
        self._given.add(Path(os.path.normpath(source)))
        return candidate

    def took(self, source: Path) -> bool:
        """Whether *source* (as given, before links are followed) is copied."""
        return Path(os.path.normpath(source)) in self._given

    def _used(self, candidate: PurePosixPath) -> bool:
        key = str(candidate).lower()
        return key in self._taken or key in self.files

    def entries(self) -> List[Tuple[Path, PurePosixPath]]:
        return sorted(self.files.values(), key=lambda item: str(item[1]))

    def names(self) -> Set[str]:
        """The file names planned, lowercase, without their folders."""
        return {relative.name.lower() for _source, relative in self.files.values()}


def listed_textures(textures: Any, plan: CopyPlan) -> Tuple[Dict[str, PurePosixPath], List[str]]:
    """(role -> path in the copy folder, roles not copied) for ``descriptor.extra.textures``."""
    picked: Dict[str, PurePosixPath] = {}
    refused: List[str] = []
    if not isinstance(textures, dict):
        return picked, refused
    for role, value in textures.items():
        relative = None
        if isinstance(value, str) and value:
            relative = plan.add(Path(value), TEXTURE_SUFFIXES, anywhere=True, tag=str(role))
        if relative is None:
            refused.append(str(role))
        else:
            picked[str(role)] = relative
    return picked, refused


# ── FBX ───────────────────────────────────────────────────────────────────────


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


def fbm_entries(fbm: Path) -> Tuple[List[Path], List[Path]]:
    """(the files in an FBX's .fbm folder and its subfolders, the links there); follows no link."""
    files: List[Path] = []
    links: List[Path] = []
    pending = [fbm]
    while pending and len(files) < MAX_FILES:
        folder = pending.pop(0)
        try:
            with os.scandir(folder) as listing:
                entries = sorted(listing, key=lambda entry: entry.name)
        except OSError:
            continue
        for entry in entries:
            path = folder / entry.name
            if is_link(path):
                links.append(path)
            elif entry.is_dir(follow_symlinks=False):
                pending.append(path)
            else:
                files.append(path)
    return files, links


def _fbx_binary_names(stream: Any, size: int) -> Tuple[List[str], Set[str]]:
    """The file names a binary FBX stores, and the lowercase base names of those it embeds.

    A ``Video`` object with non-empty ``Content`` carries its image inside the file.
    """
    stream.seek(23)
    (version,) = struct.unpack("<I", stream.read(4))
    head = struct.Struct("<QQQB" if version >= 7500 else "<IIIB")
    names: Dict[str, None] = {}
    embedded: Set[str] = set()
    count = 0

    def value(kind: bytes) -> Any:
        if kind == b"S":
            (length,) = struct.unpack("<I", stream.read(4))
            return stream.read(min(length, _MAX_NAME_BYTES)).decode("utf-8", "replace")
        if kind == b"R":
            (length,) = struct.unpack("<I", stream.read(4))
            return length
        return None

    def walk(start: int, end: int, depth: int) -> List[Tuple[bytes, Any]]:
        nonlocal count
        found: List[Tuple[bytes, Any]] = []
        position = start
        while position + head.size <= end:
            stream.seek(position)
            end_offset, properties, length, name_length = head.unpack(stream.read(head.size))
            if end_offset == 0:
                break
            name = stream.read(name_length)
            children = position + head.size + name_length + length
            if end_offset <= position or end_offset > end or children > end_offset:
                raise ValueError("malformed FBX node")
            count += 1
            if count > _MAX_FBX_NODES:
                raise ValueError("too many FBX nodes")
            item = None
            if properties and (name in _FBX_NAMES or name == b"Content"):
                item = value(stream.read(1))
                if isinstance(item, str) and item and name in _FBX_NAMES:
                    names[item] = None
            if children < end_offset and depth < _MAX_FBX_DEPTH:
                inner = walk(children, end_offset, depth + 1)
                if any(key == b"Content" and isinstance(data, int) and data for key, data in inner):
                    for key, data in inner:
                        if key in _FBX_NAMES and isinstance(data, str) and data:
                            embedded.add(data.replace("\\", "/").rsplit("/", 1)[-1].lower())
            found.append((name, item))
            position = end_offset
        return found

    walk(27, size, 0)
    return list(names), embedded


def fbx_texture_names(model: Path) -> Tuple[List[str], Optional[Set[str]]]:
    """The file names an FBX stores, and the base names (lowercase) of the images it embeds.

    The second value is None when that cannot be told (an ASCII FBX with
    embedded content, or a file that does not parse).
    """
    try:
        size = model.stat().st_size
        with model.open("rb") as stream:
            if stream.read(len(_FBX_MAGIC)) == _FBX_MAGIC:
                return _fbx_binary_names(stream, size)
            # The paths check_fbx reads, a path on the line after its key included.
            names = dict.fromkeys(raw.decode("utf-8", "replace") for raw in _fbx_paths(stream) if raw)
            stream.seek(0)
            embeds = any(raw.lstrip().startswith(b"Content:") for raw in stream)
            return list(names), (None if embeds else set())
    except (OSError, ValueError, struct.error, RecursionError, ModelFileError):
        return [], None


def fbx_companions(model: Path, plan: CopyPlan) -> Tuple[List[str], List[str]]:
    """Plan an FBX's ``.fbm`` media and the images it names beside it.

    Returns (the images it names that are neither beside it nor embedded, the
    links in the ``.fbm`` folder left out).
    """
    folder = model.parent
    fbm = folder / f"{model.stem}.fbm"
    links: List[Path] = []
    if not remote(fbm) and not is_link(fbm) and fbm.is_dir():
        files, links = fbm_entries(fbm)
        for path in files:
            plan.add(path, TEXTURE_SUFFIXES)
    names, embedded = fbx_texture_names(model)
    missing: Dict[str, None] = {}
    for name in names[:MAX_FILES]:
        bare = name.replace("\\", "/").rsplit("/", 1)[-1]
        if PurePosixPath(bare).suffix.lower() not in TEXTURE_SUFFIXES | _OTHER_IMAGES:
            # An FBX also stores other file names, such as the take of an animation.
            continue
        written = reference(name)
        candidates = [folder / written] if written is not None else []
        bare_path = reference(bare)
        if bare_path is not None:
            candidates += [folder / bare_path, fbm / bare_path]
        if any(plan.add(candidate, TEXTURE_SUFFIXES) is not None for candidate in candidates):
            continue
        if embedded is not None and bare and bare.lower() not in embedded:
            missing[bare] = None
    # A link the FBX names was copied above when it stays inside the model's folder.
    skipped = [link.relative_to(folder).as_posix() for link in links if not plan.took(link)]
    # An image another candidate brought along is not missing.
    copied = plan.names()
    return [name for name in missing if name.lower() not in copied], skipped


def missing_warnings(
    model_name: str, missing: List[str], refused: List[str], skipped: List[str]
) -> List[ImportWarning]:
    """``missing_textures`` warnings for the files that were not copied."""

    def listing(items: List[str]) -> str:
        return ", ".join(items[:20]) + (" ..." if len(items) > 20 else "")

    warnings = []
    if missing:
        warnings.append(
            ImportWarning(
                code=ImportWarningCode.MISSING_TEXTURES,
                message=f"{model_name} names files that are not local files beside it, "
                f"so they were not copied: {listing(missing)}",
            )
        )
    if refused:
        warnings.append(
            ImportWarning(
                code=ImportWarningCode.MISSING_TEXTURES,
                message=f"descriptor.extra.textures {listing(refused)} not copied: only a local "
                "image file is copied, never one on a network share or a link that leaves "
                "the model's folder",
            )
        )
    if skipped:
        warnings.append(
            ImportWarning(
                code=ImportWarningCode.MISSING_TEXTURES,
                message=f"{len(skipped)} link(s) in the .fbm folder were not followed, so what "
                f"they lead to was not copied: {listing(skipped)}",
            )
        )
    return warnings


# ── paths an FBX gives the importer ──────────────────────────────────────────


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


def check_fbx(model: Path) -> None:
    """Refuse an FBX that gives a path on another host, or a local one through a link to a network
    share; every path in the file is read.

    Raises :class:`ModelFileError`; a file that cannot be read is ``model_unreadable``.
    """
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
    except OSError as exc:
        raise ModelFileError("model_unreadable", f"{model.name} could not be read ({reason(exc)})") from None


# After the magic of a binary FBX come 0x1A, the byte order (0 little-endian) and a 4-byte version.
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
        if head.startswith(_FBX_MAGIC):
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
