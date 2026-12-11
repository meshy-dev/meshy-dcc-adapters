"""The files a model reads beside it, and which of them may be copied into the project.

A model names the files it reads: an FBX its textures and the ``<name>.fbm``
folder of embedded media, an OBJ its ``.mtl`` libraries and the images they
name, a GLB its buffers and images. A scene import request lists more
textures. None of these names is trusted:

- nothing on a network share, or behind a link to one, is opened: on Windows,
  opening such a path already authenticates to the remote host;
- a path a model writes must be relative, without ``..``, a drive or a URL;
- a file in the model's folder must stay inside that folder once links are
  followed, and a listed texture elsewhere must not be a link;
- a texture is an image file; no link in the ``.fbm`` folder, or the folder
  itself when it is one, is followed.

A file that may not be copied is left out and reported; nothing replaces a
file already planned.
"""

from __future__ import annotations

import os
import re
import stat
import struct
from pathlib import Path, PurePosixPath
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple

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
_FBX_ASCII_NAME = re.compile(r'^\s*(?:FileName|Filename|RelativeFilename)\s*:\s*"(.*)"')
_MAX_FBX_NODES = 2_000_000
_MAX_FBX_DEPTH = 64
_MAX_NAME_BYTES = 4096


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
    import ctypes

    drive_remote = 4
    return ctypes.windll.kernel32.GetDriveTypeW(match.group(1) + "\\") == drive_remote


def network_path(path: str) -> bool:
    """UNC (``\\\\server\\share``, ``//server/share``, ``\\\\?\\UNC\\``), device paths, or a mapped
    network drive. Mapped drives are recognised on Windows only."""
    text = path.strip()
    # The extended form of a local drive path (\\?\C:\...) is still local.
    extended = re.match(r"^[\\/]{2}[?.][\\/]([A-Za-z]:[\\/].*)$", text, re.DOTALL)
    if extended:
        text = extended.group(1)
    if text[:2] in ("\\\\", "//", "\\/", "/\\"):
        return True
    return _remote_drive(text)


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


def reference(text: str) -> Optional[PurePosixPath]:
    """A path a model file writes, as a path below the model's folder.

    None when it may lead anywhere else: absolute, a drive or URL scheme, or a
    ``..`` part. A backslash counts as a separator, as Windows tools write one.
    """
    written = text.strip().replace("\\", "/")
    if (
        not written
        or "\x00" in written
        or written.startswith("/")
        or re.match(r"^[A-Za-z][A-Za-z0-9+.-]*:", written)
    ):
        return None
    parts = [part for part in written.split("/") if part not in ("", ".")]
    if not parts or ".." in parts:
        return None
    return PurePosixPath(*parts)


def _within(path: Path, folder: Path) -> bool:
    return path == folder or folder in path.parents


def placed(
    folder: Path, source: Path, suffixes: Optional[frozenset], anywhere: bool = False
) -> Optional[Tuple[Path, PurePosixPath]]:
    """(the file to copy, its path in the copy folder) for *source*, or None when it is not copied.

    Nothing is opened before the path is known to be local. A file in the
    model's folder keeps its place there and must still be inside the folder
    once links are followed. A file elsewhere, which only a listed texture may
    be (*anywhere*), goes next to the model copy and must not be a link.
    """
    text = str(source)
    if "\x00" in text or not source.is_absolute():
        return None
    if suffixes is not None and source.suffix.lower() not in suffixes:
        return None
    if remote(source):
        return None
    try:
        real = Path(os.path.realpath(source))
    except (OSError, ValueError):
        return None
    if network_path(str(real)) or (suffixes is not None and real.suffix.lower() not in suffixes):
        return None
    lexical = Path(os.path.normpath(source))
    lexical_folder = Path(os.path.normpath(folder))
    real_folder = Path(os.path.realpath(folder))
    if _within(lexical, lexical_folder):
        if not _within(real, real_folder):
            return None
        relative = lexical.relative_to(lexical_folder)
    elif _within(real, real_folder):
        relative = real.relative_to(real_folder)
    elif anywhere and not os.path.islink(lexical):
        relative = Path(lexical.name)
    else:
        return None
    if not relative.parts or not real.is_file():
        return None
    return real, PurePosixPath(*relative.parts)


# ── the copy plan ─────────────────────────────────────────────────────────────


class CopyPlan:
    """The files to copy next to a model copy, each at its own path in the copy folder.

    *taken* are the names already used (the model copy); *rename* maps a first
    folder name of the source (an FBX's ``<stem>.fbm``) to its name in the copy.
    """

    def __init__(
        self, folder: Path, taken: Iterable[str], rename: Optional[Dict[str, str]] = None
    ) -> None:
        self.folder = folder
        self.files: Dict[str, Tuple[Path, PurePosixPath]] = {}
        self._sources: Dict[Path, PurePosixPath] = {}
        self._given: Set[Path] = set()
        self._taken = {name.lower() for name in taken}
        self._rename = {key.lower(): value for key, value in (rename or {}).items()}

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
        if len(parts) > 1 and relative.parts[0].lower() in self._rename:
            parts[0] = self._rename[relative.parts[0].lower()]
        candidate = PurePosixPath(*parts)
        number = 1
        while self._used(candidate):
            if tag is None:
                return None
            # A role is a word added to a file name; it never adds a folder.
            label = re.sub(r"[^\w-]+", "_", tag).strip("_") or "texture"
            label = label if number == 1 else f"{label}_{number}"
            candidate = candidate.with_name(
                f"{PurePosixPath(parts[-1]).stem}_{label}{candidate.suffix}"
            )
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
            stream.seek(0)
            names: Dict[str, None] = {}
            embeds = False
            for raw in stream:
                line = raw.decode("utf-8", "replace")
                match = _FBX_ASCII_NAME.match(line)
                if match and match.group(1):
                    names[match.group(1)] = None
                elif line.lstrip().startswith("Content:"):
                    embeds = True
            return list(names), (None if embeds else set())
    except (OSError, ValueError, struct.error, RecursionError):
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
