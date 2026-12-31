"""Import FBX files whose path is too long for Maya on Windows.

There Maya crashes while it imports an FBX file with textures from a long
path. :func:`short_fbx` gives the importer a temporary copy on a short path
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

from meshy_dcc_maya._mutation import all_node_uuids, node_uuid

logger = logging.getLogger(__name__)

WINDOWS = os.name == "nt"

#: The longest FBX path Maya gets to read, as :func:`path_length` counts. Maya 2027
#: imports a file from a path of 247 characters and crashes on one of 249. This
#: leaves room for the names of the textures it unpacks next to the file.
MAX_FBX_PATH = 180

#: The longest path of a texture that a file node gets: what Windows allows without a prefix.
MAX_TEXTURE_PATH = 259

#: How much of the file's name the copy keeps.
_MAX_STEM = 64

#: The names of texture files in a binary and in an ASCII FBX file.
_FILE_NAMES = re.compile(
    rb"(?:\x10RelativeFilename|\x08File[Nn]ame)S(?P<length>.{4})"
    rb'|(?:RelativeFilename|File[Nn]ame)\s*:\s*"(?P<text>[^"\r\n]+)"',
    re.DOTALL,
)


class LongPathError(RuntimeError):
    """The FBX path is too long for Maya and there is no short copy. The message is fit for the user."""


def _length(text: str) -> int:
    # Windows counts UTF-16 units. Whether Maya counts those or UTF-8 bytes is not known.
    return max(len(text.encode("utf-16-le", "surrogatepass")) // 2, len(text.encode("utf-8", "surrogatepass")))


def path_length(path: str) -> int:
    """The length of the absolute path in UTF-16 units or UTF-8 bytes, whichever is more."""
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


def check_temporary_folder(*names: str) -> None:
    """Raise when Maya could not read an FBX file at *names* in the temporary folder."""
    if is_too_long(os.path.join(tempfile.gettempdir(), *names)):
        raise LongPathError("The path of the temporary folder is too long for Maya to import an FBX file from it")


def texture_dir(cmds: Any, name: str) -> str:
    """``<project>/sourceimages/<name>``: where an import keeps its textures."""
    root = cmds.workspace(query=True, rootDirectory=True) or ""
    rule = cmds.workspace(fileRuleEntry="sourceImages") or "sourceimages"
    return os.path.join(root, rule, re.sub(r"[^A-Za-z0-9_.-]", "_", name))


def copy_out(source: str, target_dir: str) -> str:
    """Copy *source* into *target_dir*, reusing an identical copy, and return the copy's path."""
    if not os.path.isfile(openable(source)):
        raise FileNotFoundError("no file at {}".format(source))
    if not os.path.isdir(target_dir):
        os.makedirs(target_dir)
    stem, suffix = os.path.splitext(os.path.basename(source))
    target = os.path.join(target_dir, stem + suffix)
    index = 1
    while os.path.exists(target):
        if filecmp.cmp(openable(source), target, shallow=False):
            return target
        target = os.path.join(target_dir, "{}_{}{}".format(stem, index, suffix))
        index += 1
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
        self._cmds = cmds
        self._original = plain_path(os.path.abspath(path))
        self._folder = ""
        #: The nodes the scene had when the copy was made.
        self._nodes: Optional[Set[str]] = None
        #: The original of each loose texture, by the path of its copy in the folder.
        self._beside: Dict[str, str] = {}

    def __enter__(self) -> "FbxSource":
        return self

    def __exit__(self, *_exc: Any) -> None:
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
                if path and self._is_temporary(path):
                    self._cmds.setAttr(plug, self._kept(path, name), type="string")
            except Exception as exc:  # noqa: BLE001 - reported, the import itself succeeded
                problems.append("A texture could not be kept in the project: {}: {}".format(node, exc))
        return problems

    def keep_long(self, path: str, name: str) -> str:
        """*path*, or its copy in the project when it is as long as what Maya cannot read."""
        try:
            return self._in_project(path, name) if self._folder and path_length(path) > MAX_TEXTURE_PATH else path
        except OSError as exc:
            logger.warning("Could not copy a texture to the project: %s", type(exc).__name__)
            return path

    def _is_temporary(self, path: str) -> bool:
        parts = re.split(r"[\\/]+", path)
        if os.path.basename(self._folder) in parts:
            return True
        # The importer can also unpack to a folder right in the system's temporary one.
        if len(parts) < 3 or parts[-2].lower() != self._stem().lower() + ".fbm":
            return False
        folders = [os.path.dirname(os.path.dirname(path)), tempfile.gettempdir()]
        return len({os.path.normcase(os.path.realpath(folder)) for folder in folders}) == 1

    def _stem(self) -> str:
        return os.path.splitext(os.path.basename(self.path))[0]

    def _kept(self, path: str, name: str) -> str:
        inside = path.replace("\\", "/").rpartition(os.path.basename(self._folder) + "/")[2]
        original = self._beside.get(posixpath.normpath(inside).lower())
        places = [os.path.splitext(self._original)[0] + ".fbm", texture_dir(self._cmds, name or self._stem())]
        # The importer may have unpacked another one over the copy.
        if original and filecmp.cmp(openable(path), openable(original), shallow=False):
            if path_length(original) <= MAX_TEXTURE_PATH:
                return original
            places.reverse()
        # Room for the number that a texture gets when there is another one of its name.
        fits = path_length(os.path.join(places[0], os.path.basename(path))) <= MAX_TEXTURE_PATH - 4
        try:
            if fits:
                return copy_out(path, places[0]).replace("\\", "/")
        except OSError as exc:
            logger.info("Could not keep a texture where it belongs: %s", type(exc).__name__)
        return copy_out(path, places[1]).replace("\\", "/")

    def _in_project(self, path: str, name: str) -> str:
        return copy_out(path, texture_dir(self._cmds, name or self._stem())).replace("\\", "/")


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
