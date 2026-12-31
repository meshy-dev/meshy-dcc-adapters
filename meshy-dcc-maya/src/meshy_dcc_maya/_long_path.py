"""Keep Maya on Windows from reading files whose path is too long for it.

There Maya crashes while it reads a model or a scene from a long path.
:func:`refusal` is the answer to that for any file but an FBX: the files that
an OBJ or a USD refers to are found from where it is, so it cannot be moved.

For an FBX, :func:`short_fbx` gives the importer a temporary copy on a short path
instead, next to copies of the loose textures the file refers to::

    with short_fbx(cmds, path) as source:
        cmds.file(source.path, i=True, type="FBX")
        problems = source.keep_textures()

On a path that is short enough, on other systems and for other formats
``source.path`` is the path as it was given and nothing is copied.
"""

from __future__ import annotations

import filecmp
import logging
import mmap
import ntpath
import os
import posixpath
import re
import shutil
import tempfile
from typing import Any, Dict, List, Optional, Set

from meshy_dcc_core.skill import skill_error

from meshy_dcc_maya._mutation import all_node_uuids, node_uuid

logger = logging.getLogger(__name__)

_NOT_KEPT = "A texture could not be kept in the project: {}: {}"

WINDOWS = os.name == "nt"

#: The longest FBX path Maya gets to read, as :func:`path_length` counts. Maya 2027
#: imports a file from a path of 247 characters and crashes on one of 249. This
#: leaves room for the names of the textures it unpacks next to the file.
MAX_FBX_PATH = 180

#: The longest path of any other file that Maya gets to read. It has crashed on
#: an OBJ and a USD at 251 characters.
MAX_FILE_PATH = 240

#: The longest path of a texture that a file node gets: what Windows allows without a prefix.
MAX_TEXTURE_PATH = 259

#: How much of the file's name the copy keeps.
_MAX_STEM = 64

#: Between the folders of a path, also where the text doubles its backslashes.
_SLASH = r"[\\/]+"
#: What split_takes and the importer get to work with, in the temporary folder.
_TAKE_COPY = r"meshy_dcc_takes_\w{8}(?:[\\/]+take_\d+_\w{8}(?:\.fbx)?)?"

#: The names of texture files in a binary and in an ASCII FBX file.
_FILE_NAMES = re.compile(
    rb"(?:\x10RelativeFilename|\x08File[Nn]ame)S(?P<length>.{4})"
    rb'|(?:RelativeFilename|File[Nn]ame)\s*:\s*"(?P<text>[^"\r\n]+)"',
    re.DOTALL,
)


class LongPathError(RuntimeError):
    """The FBX path is too long for Maya and there is no short copy. The message is fit for the user."""


def _length(text: str) -> int:
    return len(text.encode("utf-16-le", "surrogatepass")) // 2


def path_length(path: str) -> int:
    """The length of the absolute path in UTF-16 units, which is how Windows counts."""
    return _length(os.path.abspath(path))


def is_too_long(path: str) -> bool:
    """Whether Maya must not read an FBX file at *path*."""
    return WINDOWS and path_length(path) > MAX_FBX_PATH


def plain_path(path: str) -> str:
    r"""*path* with forward slashes and without the ``\\?\`` prefix."""
    path = path.replace("\\", "/")
    if path[:8].upper() == "//?/UNC/":
        return "//" + path[8:]
    return path[4:] if path.startswith("//?/") else path


def extended_path(path: str) -> str:
    r"""The absolute Windows *path* with the ``\\?\`` prefix, which lifts the limit on its length."""
    path = ntpath.abspath(plain_path(path))
    return "\\\\?\\UNC" + path[1:] if path.startswith("\\\\") else "\\\\?\\" + path


def openable(path: str) -> str:
    """*path* in a form that Python in Maya can open however long it is."""
    return extended_path(path) if os.name == "nt" and is_too_long(path) else path


def is_file(path: str, file_type: str = "FBX") -> bool:
    """Whether there is a file at *path*. Only for an FBX does it matter that Python can open longer paths than Maya."""
    return os.path.isfile(openable(path) if file_type == "FBX" else path)


def refusal(file: str, file_type: str = "", advice: str = "", **context: Any) -> Optional[Dict[str, Any]]:
    """The error for a model or scene *file* that Maya must not read, or nothing. An FBX has :func:`short_fbx`.

    No path at all is not too long: the caller reports the missing file.
    """
    if not WINDOWS or not file or file_type == "FBX" or path_length(plain_path(file)) <= MAX_FILE_PATH:
        return None
    return skill_error(
        "The file's path is too long for Maya. Move the file, with the files it refers to, to a shorter path.",
        "path_too_long",
        possible_solutions=[advice or "Keep the whole path within {} characters".format(MAX_FILE_PATH)],
        **context,
    )


def project_path(cmds: Any, path: str) -> str:
    """The absolute path of a file that Maya looks for in the project when *path* is relative.

    Other systems than Windows have no limit to check it against, so there Maya is not asked.
    """
    if not WINDOWS:
        return path
    path = os.path.expandvars(path)
    return path if os.path.isabs(path) else str(cmds.workspace(expandName=path))


def check_temporary_folder(*names: str) -> None:
    """Raise when Maya could not read an FBX file at *names* in the temporary folder."""
    if is_too_long(os.path.join(tempfile.gettempdir(), *names)):
        raise LongPathError("The path of the temporary folder is too long for Maya to import an FBX file from it")


def _in_temporary_folder(pattern: str) -> str:
    """Matches the path of *pattern* in the temporary folder, whichever way that is written.

    The slashes, the case and a prefix can differ, and Windows also knows folders by a short name without spaces.
    """
    folder = tempfile.gettempdir()
    known = [
        "".join(re.escape(part) + _SLASH for part in re.split(_SLASH, name) if part)
        for name in (folder, os.path.realpath(folder))
    ]
    prefix = r"(?:[\\/]{2,}[?.][\\/]+(?:UNC[\\/]+)?)?"
    short = r"(?:[a-z]:)?[\\/]+(?:[^\\/\s\"'<>|:*?]+[\\/]+)*"
    return r"(?:{0}[\\/]*(?:{1})|{0}{2}|){3}(?!\w)".format(prefix, "|".join(known), short, pattern)


def texture_dir(cmds: Any, name: str) -> str:
    """``<project>/sourceimages/<name>``: where an import keeps its textures."""
    root = cmds.workspace(query=True, rootDirectory=True) or ""
    rule = cmds.workspace(fileRuleEntry="sourceImages") or "sourceimages"
    return os.path.join(root, rule, re.sub(r"[^A-Za-z0-9_.-]", "_", name))


def copy_out(source: str, target_dir: str, limit: Optional[int] = None) -> str:
    """Copy *source* into *target_dir*, reusing an identical copy, and return the copy's path.

    An error, before anything is made, when that path is longer than *limit*.
    """
    if not os.path.isfile(openable(source)):
        raise FileNotFoundError("no file at {}".format(source))
    stem, suffix = os.path.splitext(os.path.basename(source))
    target = os.path.join(target_dir, stem + suffix)
    index = 1
    while True:
        if limit is not None and path_length(target) > limit:
            raise OSError("the path would be too long in {}".format(target_dir))
        if not os.path.exists(target):
            break
        if filecmp.cmp(openable(source), target, shallow=False):
            return target
        target = os.path.join(target_dir, "{}_{}{}".format(stem, index, suffix))
        index += 1
    if not os.path.isdir(target_dir):
        os.makedirs(target_dir)
    shutil.copy2(openable(source), target)
    return target


def short_fbx(cmds: Any, path: str, file_type: str = "FBX") -> "FbxSource":
    """The file at *path* for Maya to import, copied to a short path when Maya needs that.

    Raises :class:`LongPathError`, with nothing left behind, when it cannot be copied.
    """
    source = FbxSource(cmds, path)
    if file_type == "FBX" and is_too_long(path):
        try:
            source._copy()
        except BaseException:
            source.close()
            raise
    return source


class FbxSource:
    """What :func:`short_fbx` returns. Close it, or use it in a ``with`` statement."""

    def __init__(self, cmds: Any, path: str) -> None:
        #: What to give Maya.
        self.path = path
        #: The longest path for a texture, when there is a copy.
        self.texture_limit: Optional[int] = None
        self._cmds = cmds
        self._given = path
        self._original = plain_path(os.path.abspath(path))
        self._folder = ""
        #: From the folder of the original to the one that the temporary folder stands for.
        self._up: List[str] = []
        #: The nodes the scene had when the copy was made.
        self._nodes: Optional[Set[str]] = None
        #: The original of each loose texture, by the path of its copy in the folder.
        self._beside: Dict[str, str] = {}

    def __enter__(self) -> "FbxSource":
        return self

    def __exit__(self, _type: Any, error: Optional[BaseException], _traceback: Any) -> None:
        self.blame_original(error)
        self.close()

    def close(self) -> None:
        """Delete the copy."""
        if self._folder:
            shutil.rmtree(self._folder, ignore_errors=True)
            if os.path.exists(self._folder):
                logger.warning("Could not delete the temporary copy of an FBX file")

    def _copy(self) -> None:
        self._nodes = set(all_node_uuids())
        try:
            self._folder = tempfile.mkdtemp(prefix="meshy_")
            beside = _textures_beside(self._original)
            # As many folders down as the file's references go up.
            down = ["d"] * max([name.split("/").count("..") for name in beside] or [0])
            self._up = [".."] * len(down)
            stem, suffix = os.path.splitext(os.path.basename(self._original))
            room = min(_MAX_STEM, MAX_FBX_PATH - path_length(os.path.join(self._folder, *down, suffix)))
            while _length(stem) > max(room, 0):
                stem = stem[:-1]
            if not stem:
                raise LongPathError(
                    "The FBX file's path is too long for Maya, and so is the path of the temporary folder"
                )
            target = os.path.join(self._folder, *down, stem + suffix)
            os.makedirs(os.path.dirname(target), exist_ok=True)
            shutil.copyfile(openable(self._original), target)
            for name, original in beside.items():
                inside = posixpath.normpath("/".join([*down, name]))
                copy = os.path.join(self._folder, inside)
                os.makedirs(openable(os.path.dirname(copy)), exist_ok=True)
                shutil.copyfile(openable(original), openable(copy))
                self._beside[inside.lower()] = original
        except OSError as exc:
            raise LongPathError(
                "The FBX file's path is too long for Maya, and it could not be copied to the temporary folder: {}. "
                "Move the file to a shorter path or free up space, then import it again.".format(
                    exc.strerror or type(exc).__name__
                )
            ) from exc
        self.path = target.replace("\\", "/")
        self.texture_limit = MAX_TEXTURE_PATH

    def keep_textures(self, name: str = "") -> List[str]:
        """Point new file nodes away from the temporary files; return what went wrong.

        They end up where they would without the copy: a loose texture is used
        from where it is, and what the importer unpacked goes next to the FBX
        file. Where that path is too long or the folder cannot be written, they
        go to the project's folder for the textures of *name*, or of the file.
        """
        if self._nodes is None:
            return []
        try:
            nodes = self._cmds.ls(type="file") or []
        except RuntimeError:
            return ["Maya could not list the imported textures"]
        problems = []
        for node in nodes:
            try:
                if node_uuid(self._cmds, node) in self._nodes:
                    continue
                plug = node + ".fileTextureName"
                path = self._cmds.getAttr(plug)
                if not path or not self._is_temporary(path):
                    continue
                # Where it would be without the copy, which is about to go.
                kept = self._loose(path) or os.path.join(self._unpacked(), os.path.basename(path)).replace("\\", "/")
                try:
                    kept = self._kept(path, name)
                finally:
                    self._cmds.setAttr(plug, kept, type="string")
            except Exception as exc:  # noqa: BLE001 - reported, the import itself succeeded
                problems.append(_NOT_KEPT.format(node, self.original_names(str(exc))))
        return problems

    def keep_long(self, path: str, name: str, problems: List[str]) -> str:
        """*path* for a file node, or its copy in the project when it is too long; add what went wrong to *problems*."""
        if self.texture_limit is None:
            return path
        path = plain_path(path)
        if path_length(path) > self.texture_limit:
            try:
                return copy_out(path, texture_dir(self._cmds, name), self.texture_limit).replace("\\", "/")
            except OSError as exc:
                problems.append(_NOT_KEPT.format(os.path.basename(path), exc))
        return path

    def _is_temporary(self, path: str) -> bool:
        parts = re.split(_SLASH, path.lower())
        if os.path.basename(self._folder).lower() in parts:
            return True
        # The importer can also unpack to a folder right in the system's temporary one.
        if len(parts) < 3 or parts[-2] != self._stem().lower() + ".fbm":
            return False
        folders = [os.path.dirname(os.path.dirname(path)), tempfile.gettempdir()]
        return len({os.path.normcase(os.path.realpath(folder)) for folder in folders}) == 1

    def _stem(self) -> str:
        return os.path.splitext(os.path.basename(self.path))[0]

    def _kept(self, path: str, name: str) -> str:
        """Copy the temporary texture at *path* to the first place where it fits, unless it is a copy itself."""
        places = [self._unpacked(), texture_dir(self._cmds, name or self._stem())]
        # The importer may have unpacked another one over the copy.
        original = self._loose(path)
        if original and filecmp.cmp(openable(path), openable(original), shallow=False):
            if path_length(original) <= MAX_TEXTURE_PATH:
                return original
            places.reverse()
        try:
            return copy_out(path, places[0], self.texture_limit).replace("\\", "/")
        except OSError as exc:
            logger.info("Could not keep a texture where it belongs: %s", type(exc).__name__)
        return copy_out(path, places[1], self.texture_limit).replace("\\", "/")

    def _unpacked(self) -> str:
        """Where the importer would put the textures inside the file if it read the original."""
        return os.path.splitext(self._original)[0] + ".fbm"

    def _loose(self, path: str) -> Optional[str]:
        """The original of the copy of a loose texture."""
        inside = path.lower().replace("\\", "/").rpartition(os.path.basename(self._folder).lower() + "/")[2]
        return self._beside.get(posixpath.normpath(inside))

    def original_names(self, text: str) -> str:
        """*text* with the paths of the caller's files in place of those of temporary copies."""
        names = [(_TAKE_COPY, self._given)]
        if self._folder:
            folder, above = os.path.dirname(self.path), os.path.join(os.path.dirname(self._original), *self._up)
            names += [
                (self._inside(self.path), self._given),
                (self._inside(os.path.join(folder, self._stem() + ".fbm")), self._unpacked()),
                (self._inside(folder), os.path.dirname(self._original)),
                (self._inside(self._folder), plain_path(os.path.normpath(above))),
            ]
        for pattern, original in names:
            text = re.sub(_in_temporary_folder(pattern), lambda _match: original, text, flags=re.IGNORECASE)
        return text

    def _inside(self, path: str) -> str:
        """Matches *path* from the folder of the copy on."""
        parts = re.split(_SLASH, path)
        return _SLASH.join(map(re.escape, parts[parts.index(os.path.basename(self._folder)) :]))

    def blame_original(self, error: Optional[BaseException]) -> None:
        """Let *error*, and those that led to it, name the caller's file."""
        seen: List[BaseException] = []
        while error is not None and error not in seen:
            seen.append(error)
            error.args = tuple(self.original_names(arg) if isinstance(arg, str) else arg for arg in error.args)
            for name in ("strerror", "filename", "filename2"):
                if isinstance(getattr(error, name, None), str):
                    setattr(error, name, self.original_names(getattr(error, name)))
            error = error.__cause__ or error.__context__


def _textures_beside(path: str) -> Dict[str, str]:
    """The loose files the FBX file at *path* refers to: where they are, by the path relative to it."""
    found = {}
    with open(openable(path), "rb") as file:
        if not os.fstat(file.fileno()).st_size:
            return {}
        with mmap.mmap(file.fileno(), 0, access=mmap.ACCESS_READ) as data:
            names = set()
            for match in _FILE_NAMES.finditer(data):
                text = match.group("text")
                if text is None:
                    text = data[match.end() : match.end() + min(int.from_bytes(match.group("length"), "little"), 1024)]
                names.add(text.decode("utf-8", "replace").replace("\\", "/"))
    for name in names:
        # Maya also looks for the bare name next to the file.
        for relative in {name, posixpath.basename(name)}:
            if not relative or "\0" in relative or ntpath.splitdrive(relative)[0] or relative.startswith("/"):
                continue
            relative = posixpath.normpath(relative)
            original = plain_path(os.path.normpath(os.path.join(os.path.dirname(path), relative)))
            if original != path and os.path.isfile(openable(original)):
                found[relative] = original
    return found
