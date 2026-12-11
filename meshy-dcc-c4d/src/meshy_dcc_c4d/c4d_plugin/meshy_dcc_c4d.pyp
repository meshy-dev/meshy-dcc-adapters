"""Meshy DCC bridge for the Cinema 4D GUI.

Cinema 4D loads this file from a plugin folder. It only uses the Python
standard library and the ``c4d`` module (and Cinema 4D's ``maxon`` module, when
a merge brings a node material), so one file serves every release from R23 on.

What it does, all inside the running Cinema 4D:

1. After Cinema 4D has started, binds an ephemeral ``127.0.0.1`` port, makes a
   random token and starts the Meshy DCC sidecar (``meshy-dcc-c4d serve --mode
   gui-bridge``) named in ``sidecar.json`` next to this file. The sidecar
   registers this Cinema 4D with Meshy DCC Core; the plugin restarts it if it
   exits and stops it when Cinema 4D quits.
2. Answers the sidecar's newline-delimited JSON requests. Only the methods in
   ``METHODS`` exist; every request must carry the token. A request is queued
   and ``c4d.SpecialEventAdd`` wakes ``CoreMessage`` on Cinema 4D's main
   thread, which runs it. A request whose deadline passed before the main
   thread got to it is dropped, never run late.
3. ``scene.import`` merges a file into the active document without importer
   dialogs, keeps the document's frame rate and time settings, finds the new
   top-level objects, materials and layers by comparing the document before
   and after, and makes them one undo step. A merge that fails or adds no
   object is taken back out: whatever it left is removed and no undo step is
   made. A texture of a new material whose file was kept in the merged file's
   folder is pointed at that file (see ``_relink_kept_textures``).

The plugin never evaluates source text and never touches a file outside the
folder of the one it was asked to merge.
"""

import collections
import hmac
import json
import os
import re
import secrets
import socket
import subprocess
import sys
import tempfile
import threading
import time

import c4d
from c4d import documents, plugins

# Maxon reserves 1000001-1000010 for development. Replace this with the
# registered plugin id before a public release.
PLUGIN_ID = 1000001
PLUGIN_NAME = "Meshy DCC Bridge"
PLUGIN_VERSION = "0.1.0"
PROTOCOL = 1

SIDECAR_FILE = "sidecar.json"
MAX_MESSAGE_BYTES = 1024 * 1024
# Requests being answered, once their token checked out.
MAX_CONNECTIONS = 8
# Connections whose request line is still being read. When all are taken the
# oldest is dropped for the new one, so connections that never send a request
# cannot keep the sidecar out.
MAX_UNVERIFIED = 16
# The whole request line has to arrive within this, however slowly it trickles.
READ_TIMEOUT_SECS = 5.0
# Meshy DCC Core gives a scene import call 120 s; no request may wait longer.
MAX_REQUEST_SECS = 115.0
MAX_SIDECAR_RESTARTS = 5
RESTART_WINDOW_SECS = 600.0
SIDECAR_STOP_SECS = 5.0
METHODS = ("bridge.health", "scene.inspect", "scene.import", "session.quit")
# Command id of File > Quit.
QUIT_COMMAND = 12104
_DISABLED = ("0", "off", "false", "no", "disabled")
_NOT_GUI_NAMES = ("agent", "commandline", "team render", "teamrender", "c4dpy")
_NOT_GUI_TYPES = (
    "VERSIONTYPE_COMMANDLINE",
    "VERSIONTYPE_TEAMRENDER_CLIENT",
    "VERSIONTYPE_TEAMRENDER_SERVER",
    "VERSIONTYPE_CINEWARE",
    "VERSIONTYPE_C4DPY",
)
_MAX_LISTED = 2000
# The folders beside a model that the sidecar keeps pictures from, with ``<model>.fbm``.
_TEXTURE_FOLDERS = ("textures", "texture", "tex", "images", "maps")
# The pictures the sidecar keeps; a texture is only ever pointed at one of these.
_PICTURES = (
    ".bmp", ".dds", ".exr", ".gif", ".hdr", ".jpeg", ".jpg",
    ".png", ".psd", ".tga", ".tif", ".tiff", ".webp",
)


class BridgeFailure(Exception):
    """A refusal or failure reported to the sidecar with a stable code."""

    def __init__(self, code, message, data=None):
        Exception.__init__(self, message)
        self.code = code
        self.message = message
        self.data = data or {}


# Per Cinema 4D process: the sidecar's output, and the plugin's own lines. They
# are separate files because the sidecar's inherited handle does not append on
# Windows and would write over the plugin's lines.
SIDECAR_LOG_FILE = os.path.join(tempfile.gettempdir(), "meshy-dcc-c4d-%d.log" % os.getpid())
LOG_FILE = os.path.join(tempfile.gettempdir(), "meshy-dcc-c4d-%d-plugin.log" % os.getpid())


def _log(message):
    print("[Meshy DCC] %s" % message)
    try:
        with open(LOG_FILE, "a", encoding="utf-8") as handle:
            handle.write("%s [plugin] %s\n" % (time.strftime("%Y-%m-%dT%H:%M:%S"), message))
    except (OSError, ValueError):
        pass


# ---------------------------------------------------------------------------
# Host detection
# ---------------------------------------------------------------------------


def runs_in_gui():
    """Whether this is the interactive Cinema 4D, not c4dpy, Commandline or Team Render."""
    if os.environ.get("MESHY_DCC_C4D_PLUGIN", "").strip().lower() in _DISABLED:
        return False
    try:
        application = str(c4d.storage.GeGetStartupApplication() or "")
    except Exception:  # noqa: BLE001 - an unknown host is not the GUI
        return False
    name = os.path.basename(application.rstrip("/\\")).lower()
    if not name.startswith("cinema 4d") or any(part in name for part in _NOT_GUI_NAMES):
        return False
    try:
        version_type = c4d.GeGetVersionType()
    except Exception:  # noqa: BLE001
        return True
    for constant in _NOT_GUI_TYPES:
        if hasattr(c4d, constant) and version_type == getattr(c4d, constant):
            return False
    return True


# ---------------------------------------------------------------------------
# Main-thread work
# ---------------------------------------------------------------------------


def _siblings(first):
    items = []
    node = first
    while node is not None and len(items) < 100000:
        items.append(node)
        node = node.GetNext()
    return items


def _top_objects(doc):
    return _siblings(doc.GetFirstObject())


def _materials(doc):
    return _siblings(doc.GetFirstMaterial())


def _layers(doc):
    root = doc.GetLayerObjectRoot()
    return _siblings(root.GetDown()) if root is not None else []


def _contains(items, candidate):
    """Identity membership: Cinema 4D hands out a new wrapper per lookup, so ``==`` compares the
    objects underneath and ``id()`` would not."""
    for item in items:
        if item == candidate:
            return True
    return False


def _new(before, after):
    return [item for item in after if not _contains(before, item)]


def _is_empty(obj):
    """Whether *obj* and everything below it carry nothing: only nulls and point objects without
    points (what an importer leaves for a file it could not read), and no animation."""
    nodes = _hierarchy(obj)
    if len(nodes) >= 100000 or _count_tracks(nodes):
        return False
    for node in nodes:
        if node.GetType() == getattr(c4d, "Onull", 5140):
            continue
        points = getattr(node, "GetPointCount", None)
        try:
            if points is None or points():
                return False
        except Exception:  # noqa: BLE001 - unknown objects count as content
            return False
    return True


def _hierarchy(obj):
    """*obj* and everything below it, bounded."""
    nodes = [obj]
    stack = [obj.GetDown()]
    while stack and len(nodes) < 100000:
        node = stack.pop()
        while node is not None and len(nodes) < 100000:
            nodes.append(node)
            down = node.GetDown()
            if down is not None:
                stack.append(down)
            node = node.GetNext()
    return nodes


def _count_tracks(nodes):
    """Animation tracks on *nodes*: how much animation an import brought."""
    count = 0
    for node in nodes:
        tracks = getattr(node, "GetCTracks", None)
        if tracks is not None:
            try:
                count += len(tracks() or [])
            except Exception:  # noqa: BLE001 - a count only
                pass
    return count


def _object_info(obj):
    nodes = _hierarchy(obj)
    return {
        "name": obj.GetName(),
        "type": obj.GetTypeName(),
        "descendants": len(nodes) - 1,
        "tracks": _count_tracks(nodes),
    }


def _document_state(doc):
    """The document settings an import must leave as they were."""
    state = {"fps": int(doc.GetFps())}
    for key, getter in (
        ("min_time", "GetMinTime"),
        ("max_time", "GetMaxTime"),
        ("loop_min_time", "GetLoopMinTime"),
        ("loop_max_time", "GetLoopMaxTime"),
        ("time", "GetTime"),
    ):
        method = getattr(doc, getter, None)
        if method is not None:
            state[key] = method()
    return state


def _time_text(value, fps):
    try:
        return "frame %s" % value.GetFrame(fps)
    except Exception:  # noqa: BLE001
        return str(value)


def _restore_document_state(doc, before):
    """Put back what the importer changed; return what had changed."""
    after = _document_state(doc)
    fps = before["fps"]
    changed = []
    if after["fps"] != fps:
        doc.SetFps(fps)
        changed.append({"setting": "fps", "importer_set": after["fps"], "kept": fps})
    for key, setter in (
        ("min_time", "SetMinTime"),
        ("max_time", "SetMaxTime"),
        ("loop_min_time", "SetLoopMinTime"),
        ("loop_max_time", "SetLoopMaxTime"),
        ("time", "SetTime"),
    ):
        if key not in before or key not in after:
            continue
        if before[key] != after[key]:
            getattr(doc, setter)(before[key])
            changed.append(
                {
                    "setting": key,
                    "importer_set": _time_text(after[key], after["fps"]),
                    "kept": _time_text(before[key], fps),
                }
            )
    return changed


def _texture_assets(doc, materials=None):
    """Every texture file the document uses, classic and node materials alike.

    ``GetAllAssetsNew`` runs without dialogs; each entry says whether the file
    exists. With *materials*, only the textures of those materials.
    """
    assets = []
    try:
        documents.GetAllAssetsNew(
            doc, False, "", getattr(c4d, "ASSETDATA_FLAG_TEXTURESONLY", 0), assets
        )
    except Exception as error:  # noqa: BLE001 - only a report
        _log("texture list unavailable: %s" % error)
        return []
    textures = []
    # All of them: an import compares the lists before and after; only the report is trimmed.
    for item in assets:
        owner = item.get("owner")
        if materials is not None and (owner is None or _material_of(owner, materials) is None):
            continue
        name = str(item.get("assetname") or item.get("filename") or "")
        filename = str(item.get("filename") or "")
        entry = {"owner": owner.GetName() if owner is not None else "", "file": name}
        if item.get("exists") and filename:
            # "ramdisk://..." is a texture held in memory (embedded in a glTF file).
            entry["resolved"] = filename if "://" in filename else os.path.abspath(filename)
        textures.append(entry)
    return textures


def _material_of(owner, materials):
    """The material among *materials* that *owner* (a material or one of its shaders) is in."""
    if _contains(materials, owner):
        return owner
    main = getattr(owner, "GetMain", None)
    try:
        material = main() if main is not None else None
    except Exception:  # noqa: BLE001 - not part of a material
        return None
    return material if material is not None and _contains(materials, material) else None


def _within_folder(path, folder):
    root = os.path.normcase(os.path.normpath(folder))
    return os.path.normcase(os.path.normpath(path)).startswith(root + os.sep)


def _kept_pictures(folder):
    """Lower-case file name -> the only picture of that name in *folder*, or None if several."""
    found = {}
    seen = 0
    for current, folders, files in os.walk(folder):
        folders.sort()
        for name in sorted(files):
            seen += 1
            if seen > 4096:
                return found
            if os.path.splitext(name)[1].lower() in _PICTURES:
                key = name.lower()
                found[key] = None if key in found else os.path.join(current, name)
    return found


def _kept_texture(folder, name, stem, pictures):
    """The file in *folder* that the texture name *name* stands for, or None.

    *folder* holds only what was copied for one import. Tried in order: the
    name as written when it is relative, its file name, its file name in the
    texture folders and ``<stem>.fbm``, then the only picture of that name
    anywhere in *folder* (*pictures*, from ``_kept_pictures``). Only a picture
    in *folder* is a match, so a network name is matched by its file name
    alone; a URL is not looked up.
    """
    written = str(name or "").strip().replace("\\", "/")
    if not written or "\x00" in written or "://" in written:
        return None
    if os.path.splitext(written)[1].lower() not in _PICTURES:
        return None
    base = written.rsplit("/", 1)[-1]
    tries = []
    if not written.startswith("/") and not re.match(r"^[A-Za-z]:", written):
        tries.append(written)
    if base:
        tries.append(base)
        tries.extend(sub + "/" + base for sub in _TEXTURE_FOLDERS + (stem + ".fbm",))
    for relative in tries:
        candidate = os.path.normpath(os.path.join(folder, relative))
        if _within_folder(candidate, folder) and os.path.isfile(candidate):
            return candidate
    return pictures.get(base.lower()) if base else None


def _relink_kept_textures(doc, materials, folder, stem):
    """Point the textures of the new *materials* at the files kept in *folder*.

    Cinema 4D's FBX importer keeps a texture name as the file wrote it, often
    a bare ``albedo.png``. An unsaved document has no folder to find it in. A
    saved one finds it anywhere under its ``tex`` folder, so two imports of
    files with the same name would share one picture. So a texture of these
    materials whose file is in *folder* is pointed at that file: by a path
    from the document's folder when *folder* is inside it (it moves with the
    project), else by its absolute path. A node material (what the FBX
    importer makes in the GUI, a Redshift one by default) is changed at the
    port that holds the file (``_set_node_texture``). An absolute name Cinema
    4D finds and a texture held in memory are left as they are. Returns how
    many were changed.
    """
    assets = []
    try:
        documents.GetAllAssetsNew(
            doc, False, "", getattr(c4d, "ASSETDATA_FLAG_TEXTURESONLY", 0), assets
        )
    except Exception as error:  # noqa: BLE001 - the import stands without it
        _log("texture list unavailable for relinking: %s" % error)
        return 0
    home = str(doc.GetDocumentPath() or "")
    pictures = _kept_pictures(folder)
    changed = 0
    for item in assets:
        owner = item.get("owner")
        param = item.get("paramId")
        if owner is None or (param is None and not item.get("nodePath")):
            continue
        if _material_of(owner, materials) is None:
            continue
        name = str(item.get("assetname") or "")
        if "://" in name or "://" in str(item.get("filename") or ""):
            continue
        absolute = name.replace("\\", "/").startswith("/") or re.match(r"^[A-Za-z]:[\\/]", name)
        if absolute and item.get("exists"):
            continue
        kept = _kept_texture(folder, name, stem, pictures)
        if kept is None:
            continue
        if home and _within_folder(kept, home):
            kept = os.path.relpath(kept, home).replace(os.sep, "/")
        if kept == name:
            continue
        try:
            if item.get("nodePath"):
                if not _set_node_texture(item, name, kept):
                    continue
            else:
                owner[param] = kept
            changed += 1
        except Exception as error:  # noqa: BLE001 - leave that texture as it was
            _log("could not point %s at %s: %s" % (owner.GetName(), kept, error))
    return changed


def _file_ports(port, depth=2):
    """The ports under *port*, two levels down: Redshift keeps the file at ``tex0/path``."""
    for child in port.GetChildren():
        yield child
        if depth > 1:
            for grandchild in _file_ports(child, depth - 1):
                yield grandchild


def _url_text(value):
    """A file URL as Cinema 4D lists it: ``relative:///a.png`` is ``a.png``."""
    text = str(value).replace("\\", "/")
    rest = text.partition(":///")[2]
    return rest or text


def _set_node_texture(item, name, kept):
    """Point the node-material texture *item* lists as *name* at *kept*; True when it did.

    The asset list names the node, not its port: the input port holding
    *name* is set, or else the only one holding a file of that name. One
    graph transaction with no undo entry of its own, so the import stays one
    undo step: undoing it takes the material away, redoing it brings the
    material back relinked. A Cinema 4D that cannot leave out that entry
    keeps the texture as it was.
    """
    import maxon  # noqa: PLC0415 - node materials only; a missing module is logged by the caller

    nodes = getattr(maxon, "nodes", None)
    undo = getattr(getattr(nodes, "UNDO_MODE", None), "NONE", None)
    if undo is None:
        raise RuntimeError("this Cinema 4D cannot change a node material without an undo entry")
    graph = item["owner"].GetNodeMaterialReference().GetGraph(item["nodeSpace"])
    node = graph.GetNode(maxon.NodePath(item["nodePath"]))
    written = name.replace("\\", "/").lower()
    base = written.rsplit("/", 1)[-1]
    exact, named = [], []
    for port in _file_ports(node.GetInputs()):
        try:
            value = port.GetPortValue()
        except AttributeError:
            raise
        except Exception:  # noqa: BLE001 - a port with no value of its own, as a bundle
            continue
        if not isinstance(value, maxon.Url):
            continue
        text = _url_text(value).lower()
        if text == written:
            exact.append(port)
        elif text.rsplit("/", 1)[-1] == base:
            named.append(port)
    ports = exact or (named if len(named) == 1 else [])
    if not ports:
        return False
    data = maxon.DataDictionary()
    data.Set(nodes.UndoMode, undo)
    with graph.BeginTransaction(data) as transaction:
        for port in ports:
            port.SetPortValue(maxon.Url(kept))
        transaction.Commit()
    return True


def _texture_key(item):
    return item["owner"], item["file"], item.get("resolved")


def _texture_report(textures, before=()):
    """Split *textures* not in *before* into found and missing files.

    *before* is a multiset: a second material of the same name using the same
    file is new, and so are its textures.
    """
    seen = collections.Counter(_texture_key(item) for item in before)
    new = []
    for item in textures:
        key = _texture_key(item)
        if seen[key]:
            seen[key] -= 1
        else:
            new.append(item)
    used = [item for item in new if "resolved" in item]
    missing = [item for item in new if "resolved" not in item]
    return used[:_MAX_LISTED], missing[:_MAX_LISTED]


def _document_info(doc):
    return {
        "name": str(doc.GetDocumentName() or ""),
        "folder": str(doc.GetDocumentPath() or ""),
        "changed": bool(doc.GetChanged()),
        "fps": int(doc.GetFps()),
    }


def _open_documents():
    items = []
    doc = documents.GetFirstDocument()
    while doc is not None and len(items) < 256:
        items.append(doc)
        doc = doc.GetNext()
    return items


def health(_params):
    doc = documents.GetActiveDocument()
    return {
        "protocol": PROTOCOL,
        "plugin_version": PLUGIN_VERSION,
        "plugin_id": PLUGIN_ID,
        "cinema4d_version": int(c4d.GetC4DVersion()),
        "python_version": sys.version.split()[0],
        "pid": os.getpid(),
        "document": _document_info(doc) if doc is not None else None,
        "open_documents": len(_open_documents()),
    }


def inspect_scene(_params):
    doc = documents.GetActiveDocument()
    if doc is None:
        raise BridgeFailure("no_document", "Cinema 4D has no active document")
    objects = [_object_info(obj) for obj in _top_objects(doc)[:_MAX_LISTED]]
    materials = _materials(doc)
    used, missing = _texture_report(_texture_assets(doc))
    return {
        "document": _document_info(doc),
        "objects": objects,
        "object_count": len(_top_objects(doc)),
        "materials": [material.GetName() for material in materials[:_MAX_LISTED]],
        "layers": [layer.GetName() for layer in _layers(doc)[:_MAX_LISTED]],
        "textures": used,
        "missing_textures": missing,
    }


def _remove(items):
    """Take *items* back out of the document."""
    for item in items:
        try:
            item.Remove()
        except Exception as error:  # noqa: BLE001 - remove what can be removed
            _log("could not remove %s after a failed merge: %s" % (item.GetName(), error))


def import_file(params):
    path = params.get("path")
    if not isinstance(path, str) or not os.path.isabs(path) or not os.path.isfile(path):
        raise BridgeFailure("invalid_path", "path must be an absolute path to an existing file")
    doc = documents.GetActiveDocument()
    if doc is None:
        raise BridgeFailure("no_document", "Cinema 4D has no active document")
    flags = c4d.SCENEFILTER_OBJECTS | c4d.SCENEFILTER_MERGESCENE | c4d.SCENEFILTER_NOUNDO
    if params.get("materials", True):
        flags |= c4d.SCENEFILTER_MATERIALS
    objects_before = _top_objects(doc)
    materials_before = _materials(doc)
    layers_before = _layers(doc)
    state_before = _document_state(doc)
    textures_before = _texture_assets(doc)
    started = time.monotonic()
    # No SCENEFILTER_DIALOGSALLOWED: importers run with their saved settings and never ask.
    merged = bool(documents.MergeDocument(doc, path, flags, None))
    duration = time.monotonic() - started
    new_objects = _new(objects_before, _top_objects(doc))
    new_materials = _new(materials_before, _materials(doc))
    new_layers = _new(layers_before, _layers(doc))
    restored = _restore_document_state(doc, state_before)
    added = new_objects + new_materials + new_layers
    # all() of no objects is true; the glTF importer adds an empty scene root
    # even when the file holds nothing.
    if not merged or all(_is_empty(obj) for obj in new_objects):
        # Nothing half-imported stays behind: objects, stray materials and layers go, no undo step.
        _remove(added)
        c4d.EventAdd()
        data = {"restored_settings": restored, "removed": len(added)}
        if not merged:
            raise BridgeFailure(
                "merge_failed",
                "Cinema 4D could not merge %s; its importer may be missing or the file "
                "unreadable" % os.path.basename(path),
                data,
            )
        raise BridgeFailure(
            "nothing_imported",
            "Cinema 4D merged %s but it added no object" % os.path.basename(path),
            data,
        )
    # Before the undo step, so redoing the import brings the relinked textures back.
    relinked = _relink_kept_textures(
        doc,
        new_materials,
        os.path.dirname(os.path.abspath(path)),
        os.path.splitext(os.path.basename(path))[0],
    )
    # The merge ran without undo; these entries make the whole import one undo step.
    doc.StartUndo()
    try:
        for item in added:
            doc.AddUndo(c4d.UNDOTYPE_NEWOBJ, item)
    finally:
        doc.EndUndo()
    c4d.EventAdd()
    used, missing = _texture_report(_texture_assets(doc), textures_before)
    return {
        "merged": merged,
        "objects": [_object_info(obj) for obj in new_objects[:_MAX_LISTED]],
        "materials": [material.GetName() for material in new_materials[:_MAX_LISTED]],
        "layers": [layer.GetName() for layer in new_layers[:_MAX_LISTED]],
        "undo_step": True,
        "restored_settings": restored,
        "textures": used,
        "missing_textures": missing,
        "relinked_textures": relinked,
        "merge_secs": round(duration, 3),
        "document": _document_info(doc),
    }


def _creator_id(item):
    """The id Cinema 4D's own MCP server names *item* by: its ``MAXON_CREATOR_ID``, in hex."""
    try:
        value = item.FindUniqueID(c4d.MAXON_CREATOR_ID)
    except Exception:  # noqa: BLE001 - an item without one is never a match
        return None
    return bytes(value).hex() if value is not None else None


def _by_creator_id(items, ids):
    """The items among *items* with the ids *ids*, in that order; an id not found is left out."""
    wanted = [str(value).lower() for value in ids]
    looked_for = set(wanted)
    found = {}
    for item in items:
        key = _creator_id(item)
        if key in looked_for and key not in found:
            found[key] = item
    return [found[key] for key in wanted if key in found]


def _delete(doc, items):
    """Delete *items* as one undo step, after a merge that made its own."""
    if not items:
        return
    doc.StartUndo()
    try:
        for item in items:
            doc.AddUndo(c4d.UNDOTYPE_DELETEOBJ, item)
            item.Remove()
    finally:
        doc.EndUndo()


def follow_merge(params):
    """Finish a merge that Cinema 4D's own MCP server made.

    Its ``merge_scene_file`` tool merges a file and answers with the new
    top-level objects and materials, named by the id ``_creator_id`` reads.
    It does not look at textures. Run through that server's ``exec_python``
    (the connector's ``gui/maxon_mcp.py`` sends this file's scene functions),
    this does what ``import_file`` does after its own merge: a merge that
    added only empty objects is deleted again (``nothing_imported``), the
    textures of the new materials are pointed at the kept copies, and the new
    objects and textures are reported. ``keep_materials: false`` deletes the
    new materials. Deleting is its own undo step, since the merge made one.
    """
    path = params.get("path")
    if not isinstance(path, str) or not os.path.isabs(path):
        raise BridgeFailure("invalid_path", "path must be an absolute path")
    doc = documents.GetActiveDocument()
    if doc is None:
        raise BridgeFailure("no_document", "Cinema 4D has no active document")
    object_ids = [str(value) for value in params.get("object_ids") or []]
    material_ids = [str(value) for value in params.get("material_ids") or []]
    if len(object_ids) > _MAX_LISTED or len(material_ids) > _MAX_LISTED:
        # Checking only some of them could take a merge with content for an empty one.
        raise BridgeFailure(
            "too_many",
            "The merge added %d objects and %d materials, more than the %d this checks"
            % (len(object_ids), len(material_ids), _MAX_LISTED),
        )
    new_objects = _by_creator_id(_top_objects(doc), object_ids)
    new_materials = _by_creator_id(_materials(doc), material_ids)
    if len(new_objects) != len(object_ids):
        raise BridgeFailure(
            "not_found",
            "%d of the %d merged objects are not at the top of the active document"
            % (len(object_ids) - len(new_objects), len(object_ids)),
        )
    if len(new_materials) != len(material_ids):
        # One left behind would stay in the scene after an empty merge or keep_materials: false.
        raise BridgeFailure(
            "not_found",
            "%d of the %d merged materials are not in the active document"
            % (len(material_ids) - len(new_materials), len(material_ids)),
        )
    if all(_is_empty(obj) for obj in new_objects):
        _delete(doc, new_objects + new_materials)
        c4d.EventAdd()
        raise BridgeFailure(
            "nothing_imported",
            "Cinema 4D merged %s but it added no object" % os.path.basename(path),
            {"removed": len(new_objects) + len(new_materials)},
        )
    removed_materials = 0
    if params.get("keep_materials") is False:
        _delete(doc, new_materials)
        removed_materials, new_materials = len(new_materials), []
    relinked = _relink_kept_textures(
        doc,
        new_materials,
        os.path.dirname(os.path.abspath(path)),
        os.path.splitext(os.path.basename(path))[0],
    )
    c4d.EventAdd()
    used, missing = _texture_report(_texture_assets(doc, new_materials))
    objects = []
    for obj in new_objects:
        info = _object_info(obj)
        info["id"] = _creator_id(obj)
        objects.append(info)
    names = collections.Counter(obj.GetName() for obj in _top_objects(doc))
    return {
        "objects": objects,
        "name_clashes": sorted({info["name"] for info in objects if names[info["name"]] > 1}),
        "materials": [material.GetName() for material in new_materials],
        "removed_materials": removed_materials,
        "textures": used,
        "missing_textures": missing,
        "relinked_textures": relinked,
        "document": _document_info(doc),
    }


def _changed_documents():
    return [doc for doc in _open_documents() if doc.GetChanged()]


def _document_names(docs):
    return [str(doc.GetDocumentName() or "") for doc in docs][:64]


def _discard_changes():
    """Close every modified document without saving and return their names.

    A blank document is opened and made active first. Killing the active
    document makes Cinema 4D open a new one from its startup scene, and that one
    can already count as modified (seen on Cinema 4D 2027), so quitting would
    still ask to save.
    """
    changed = _changed_documents()
    if not changed:
        return []
    names = _document_names(changed)
    blank = documents.BaseDocument()
    documents.InsertBaseDocument(blank)
    documents.SetActiveDocument(blank)
    for doc in changed:
        documents.KillDocument(doc)
    c4d.EventAdd()
    return names


def request_quit(params):
    changed = _changed_documents()
    if changed and params.get("discard_unsaved") is not True:
        raise BridgeFailure(
            "unsaved_changes",
            "Cinema 4D has unsaved changes",
            {"documents": _document_names(changed)},
        )
    discarded = _discard_changes()
    still = _changed_documents()
    if still:
        raise BridgeFailure(
            "discard_failed",
            "Cinema 4D still has unsaved changes after discarding them",
            {"documents": _document_names(still)},
        )
    if discarded:
        _log("discarded unsaved changes in %s" % ", ".join(discarded))
    return {"quitting": True, "discarded": discarded}


HANDLERS = {
    "bridge.health": health,
    "scene.inspect": inspect_scene,
    "scene.import": import_file,
    "session.quit": request_quit,
}


# ---------------------------------------------------------------------------
# Bridge: loopback listener, main-thread queue, sidecar
# ---------------------------------------------------------------------------


class _Pending(object):
    def __init__(self, method, params, deadline):
        self.method = method
        self.params = params
        self.deadline = deadline
        self.done = threading.Event()
        self.state = "queued"
        self.result = None
        self.error = None


def _read_line(connection, deadline=None):
    """One request line of at most ``MAX_MESSAGE_BYTES``, all of it before *deadline*.

    The deadline covers the whole line, so a connection that sends a byte now
    and then cannot hold one of the few connection slots.
    """
    if deadline is None:
        deadline = time.monotonic() + READ_TIMEOUT_SECS
    data = bytearray()
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise socket.timeout("the request did not arrive in time")
        connection.settimeout(remaining)
        chunk = connection.recv(65536)
        if not chunk:
            return bytes(data)
        newline = chunk.find(b"\n")
        if newline >= 0:
            chunk = chunk[:newline]
        if len(data) + len(chunk) > MAX_MESSAGE_BYTES:
            raise ValueError("request exceeds 1 MiB")
        data.extend(chunk)
        if newline >= 0:
            return bytes(data)


def _drop(connection):
    """Wake the thread reading *connection* (it gets end of input) and let it close."""
    try:
        connection.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass


def sidecar_argv(plugin_dir):
    """The sidecar command the installer recorded in ``sidecar.json``."""
    path = os.path.join(plugin_dir, SIDECAR_FILE)
    with open(path, "r", encoding="utf-8") as stream:
        payload = json.load(stream)
    argv = payload.get("argv") if isinstance(payload, dict) else None
    if (
        not isinstance(argv, list)
        or not argv
        or len(argv) > 32
        or not all(isinstance(item, str) and item for item in argv)
    ):
        raise ValueError("%s is invalid; reinstall the plugin" % SIDECAR_FILE)
    if not os.path.isabs(argv[0]) or not os.path.isfile(argv[0]):
        raise ValueError("%s names a missing program; reinstall the plugin" % SIDECAR_FILE)
    return argv


def sidecar_environment(base, port, token, version):
    """Cinema 4D's environment minus its Python settings, plus the bridge address."""
    environment = {
        key: value for key, value in base.items() if not key.upper().startswith("PYTHON")
    }
    environment.update(
        {
            "MESHY_DCC_C4D_BRIDGE_HOST": "127.0.0.1",
            "MESHY_DCC_C4D_BRIDGE_PORT": str(port),
            "MESHY_DCC_C4D_BRIDGE_TOKEN": token,
            "MESHY_DCC_C4D_HOST_PID": str(os.getpid()),
            "MESHY_DCC_C4D_HOST_VERSION": version,
            "MESHY_DCC_C4D_PLUGIN_VERSION": PLUGIN_VERSION,
        }
    )
    return environment


def host_version_label(build):
    """``2027.1.0`` from ``2027100``; ``R25.117`` from ``25117``."""
    build = int(build)
    if build >= 2000000:
        return "%d.%d.%d" % (build // 1000, (build % 1000) // 100, build % 100)
    return "R%d.%03d" % (build // 1000, build % 1000)


class Bridge(object):
    def __init__(self, plugin_dir):
        self.plugin_dir = plugin_dir
        self.token = secrets.token_hex(32)
        self.lock = threading.Lock()
        self.queue = []
        self.stopping = threading.Event()
        self.slots = threading.BoundedSemaphore(MAX_CONNECTIONS)
        # Connections still sending their request line, oldest first.
        self.unverified = []
        self.unverified_lock = threading.Lock()
        self.listener = None
        self.port = None
        self.process = None
        self.lifeline = None
        self.log_path = SIDECAR_LOG_FILE
        self.restarts = []
        self.quit_after_reply = None
        self.sidecar_lock = threading.Lock()
        # Read on the main thread in start(); the watcher thread restarts the
        # sidecar without calling into Cinema 4D.
        self.host_version = None

    # -- lifecycle ----------------------------------------------------------

    def start(self):
        self.host_version = host_version_label(c4d.GetC4DVersion())
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        listener.bind(("127.0.0.1", 0))
        listener.listen(MAX_UNVERIFIED)
        listener.settimeout(0.5)
        self.listener = listener
        self.port = listener.getsockname()[1]
        threading.Thread(target=self._accept_loop, name="meshy-dcc-accept", daemon=True).start()
        self._launch_sidecar()
        threading.Thread(target=self._watch_sidecar, name="meshy-dcc-watch", daemon=True).start()
        _log("bridge listening on 127.0.0.1:%d" % self.port)

    def stop(self):
        self.stopping.set()
        self._stop_sidecar()
        listener, self.listener = self.listener, None
        if listener is not None:
            try:
                listener.close()
            except OSError:
                pass
        with self.lock:
            pending, self.queue = self.queue, []
            for item in pending:
                if item.state == "queued":
                    item.state = "dropped"
                    item.error = BridgeFailure("host_stopping", "Cinema 4D is shutting down")
                item.done.set()

    # -- sidecar ------------------------------------------------------------

    def _launch_sidecar(self):
        argv = sidecar_argv(self.plugin_dir)
        version = self.host_version or "unknown"
        environment = sidecar_environment(dict(os.environ), self.port, self.token, version)
        options = {
            "stdin": subprocess.PIPE,
            "stdout": None,
            "stderr": subprocess.STDOUT,
            "env": environment,
            "close_fds": True,
        }
        if os.name == "nt":
            options["creationflags"] = 0x08000000  # CREATE_NO_WINDOW
        log = open(self.log_path, "ab")
        options["stdout"] = log
        try:
            self.process = subprocess.Popen(argv + ["serve", "--mode", "gui-bridge"], **options)
        finally:
            log.close()
        _log("sidecar started (pid %d), log %s" % (self.process.pid, self.log_path))

    def _watch_sidecar(self):
        while not self.stopping.wait(2.0):
            with self.sidecar_lock:
                # stop() sets stopping before it takes this lock: no restart after it.
                if self.stopping.is_set():
                    return
                self._restart_exited_sidecar()

    def _restart_exited_sidecar(self):
        process = self.process
        if process is None or process.poll() is None:
            return
        _close_stdin(process)
        now = time.monotonic()
        self.restarts = [item for item in self.restarts if now - item < RESTART_WINDOW_SECS]
        if len(self.restarts) >= MAX_SIDECAR_RESTARTS:
            _log("sidecar keeps exiting (code %s); see %s" % (process.returncode, self.log_path))
            self.process = None
            return
        self.restarts.append(now)
        _log("sidecar exited with code %s; restarting" % process.returncode)
        try:
            self._launch_sidecar()
        except Exception as error:  # noqa: BLE001 - keep Cinema 4D running
            _log("could not restart the sidecar: %s" % error)
            self.process = None

    def _stop_sidecar(self):
        with self.sidecar_lock:
            process, self.process = self.process, None
        if process is None:
            return
        # Closing stdin asks the sidecar to unregister and exit.
        _close_stdin(process)
        deadline = time.monotonic() + SIDECAR_STOP_SECS
        while process.poll() is None and time.monotonic() < deadline:
            time.sleep(0.05)
        if process.poll() is None:
            process.kill()
            try:
                process.wait(timeout=1.0)
            except (subprocess.TimeoutExpired, OSError):
                pass

    # -- network side -------------------------------------------------------

    def _accept_loop(self):
        while not self.stopping.is_set():
            listener = self.listener
            if listener is None:
                return
            try:
                connection, _address = listener.accept()
            except socket.timeout:
                continue
            except OSError:
                return
            self._admit(connection)
            threading.Thread(
                target=self._serve, args=(connection,), name="meshy-dcc-request", daemon=True
            ).start()

    def _serve(self, connection):
        request_id = None
        quit_requested = None
        answering = False
        try:
            line = _read_line(connection)
            if not self._verified(connection):
                # Dropped for a newer connection while its line arrived.
                raise BridgeFailure("busy", "Too many connections; try again")
            envelope = json.loads(line.decode("utf-8"))
            if not isinstance(envelope, dict):
                raise ValueError("request must be an object")
            request_id = envelope.get("id")
            token = envelope.get("token")
            # Bytes: compare_digest refuses str with characters outside ASCII.
            if not isinstance(token, str) or not hmac.compare_digest(
                token.encode("utf-8"), self.token.encode("utf-8")
            ):
                raise PermissionError("invalid token")
            answering = self.slots.acquire(False)
            if not answering:
                raise BridgeFailure("busy", "Cinema 4D is answering other requests; try again")
            method = envelope.get("method")
            params = envelope.get("params")
            if method not in METHODS or not isinstance(params, dict):
                raise ValueError("unknown method or parameters")
            deadline = time.monotonic() + MAX_REQUEST_SECS
            deadline_ms = envelope.get("deadline_unix_ms")
            if isinstance(deadline_ms, (int, float)) and not isinstance(deadline_ms, bool):
                deadline = min(deadline, time.monotonic() + (deadline_ms / 1000.0 - time.time()))
            pending = _Pending(method, params, deadline)
            with self.lock:
                if self.stopping.is_set():
                    raise BridgeFailure("host_stopping", "Cinema 4D is shutting down")
                self.queue.append(pending)
            c4d.SpecialEventAdd(PLUGIN_ID)
            pending.done.wait(max(0.0, deadline - time.monotonic()))
            with self.lock:
                if pending.state == "queued":
                    # The main thread skips it now; it never runs late.
                    pending.state = "expired"
                state, result, error = pending.state, pending.result, pending.error
            if state in ("expired", "running"):
                # "timeout": never ran. "timeout_running": still running, outcome unknown.
                code = "timeout" if state == "expired" else "timeout_running"
                response = {
                    "error": {
                        "code": code,
                        "message": "Cinema 4D did not answer %s before the deadline" % method,
                    }
                }
            elif error is not None:
                response = {
                    "error": {
                        "code": getattr(error, "code", "host_error"),
                        "message": getattr(error, "message", str(error)),
                        "data": getattr(error, "data", {}),
                    }
                }
            else:
                response = {"result": result}
                if method == "session.quit":
                    quit_requested = pending.params.get("discard_unsaved") is True
        except PermissionError:
            response = {"error": {"code": "unauthorized", "message": "invalid token"}}
        except BridgeFailure as error:
            response = {
                "error": {"code": error.code, "message": error.message, "data": error.data}
            }
        except Exception as error:  # noqa: BLE001 - every request gets an answer
            response = {"error": {"code": "bad_request", "message": str(error)[:500]}}
        try:
            response["jsonrpc"] = "2.0"
            response["id"] = request_id
            connection.sendall(_answer(response) + b"\n")
        except Exception:  # noqa: BLE001
            pass
        finally:
            self._verified(connection)
            try:
                connection.close()
            except OSError:
                pass
            if answering:
                self.slots.release()
        if quit_requested is not None:
            # Quit only after the answer has left.
            with self.lock:
                self.quit_after_reply = quit_requested
            c4d.SpecialEventAdd(PLUGIN_ID)

    def _admit(self, connection):
        """*connection* waits for its request line; the oldest waiting one is dropped for it."""
        with self.unverified_lock:
            if len(self.unverified) >= MAX_UNVERIFIED:
                _drop(self.unverified.pop(0))
            self.unverified.append(connection)

    def _verified(self, connection):
        """*connection* no longer waits for its request line; ``False`` once it was dropped."""
        with self.unverified_lock:
            if connection not in self.unverified:
                return False
            self.unverified.remove(connection)
            return True

    # -- main thread --------------------------------------------------------

    def drain(self):
        """Run queued requests; called from ``CoreMessage`` on the main thread."""
        while True:
            with self.lock:
                if not self.queue:
                    break
                pending = self.queue.pop(0)
                if pending.state != "queued":
                    continue
                if time.monotonic() >= pending.deadline:
                    pending.state = "expired"
                    pending.done.set()
                    continue
                pending.state = "running"
            try:
                pending.result = HANDLERS[pending.method](pending.params)
            except BridgeFailure as error:
                pending.error = error
            except Exception as error:  # noqa: BLE001 - reported to the caller
                pending.error = BridgeFailure(
                    "host_error", "%s: %s" % (type(error).__name__, error)
                )
            with self.lock:
                # Under the lock, so the waiting side never sees "done" without the result.
                pending.state = "done"
                pending.done.set()
        with self.lock:
            discard, self.quit_after_reply = self.quit_after_reply, None
        if discard is not None:
            self._quit(discard)

    def _quit(self, discard):
        # A document can change between the answer and this event.
        if discard:
            _discard_changes()
        if _changed_documents():
            _log("quit cancelled: a document has unsaved changes")
            return
        _log("quitting Cinema 4D")
        # The bridge stays up until C4DPL_ENDACTIVITY: if the quit is cancelled
        # (a render, another plugin's prompt), Cinema 4D keeps a working bridge.
        c4d.CallCommand(QUIT_COMMAND)


def _encode(response):
    return json.dumps(response, separators=(",", ":"), default=str).encode("utf-8")


def _answer(response):
    """The answer line; the result's longest lists are halved (``truncated``) until it fits."""
    payload = _encode(response)
    result = response.get("result")
    while len(payload) > MAX_MESSAGE_BYTES and isinstance(result, dict):
        lists = [(len(value), key) for key, value in result.items() if isinstance(value, list)]
        lists = [item for item in lists if item[0]]
        if not lists:
            break
        _length, key = max(lists)
        result[key] = result[key][: len(result[key]) // 2]
        result["truncated"] = True
        payload = _encode(response)
    return payload


def _close_stdin(process):
    stdin = getattr(process, "stdin", None)
    if stdin is None:
        return
    try:
        stdin.close()
    except (OSError, ValueError):
        pass


_BRIDGE = None


class MeshyDccBridgeMessage(plugins.MessageData):
    def CoreMessage(self, id, bc):  # noqa: A002, N802 - Cinema 4D's signature
        if id == PLUGIN_ID and _BRIDGE is not None:
            _BRIDGE.drain()
        return True


def _start_bridge():
    global _BRIDGE
    if _BRIDGE is not None or not runs_in_gui():
        return
    bridge = Bridge(os.path.dirname(os.path.abspath(__file__)))
    try:
        bridge.start()
    except Exception as error:  # noqa: BLE001 - Cinema 4D must keep starting
        _log("bridge not started: %s" % error)
        bridge.stop()
        return
    _BRIDGE = bridge


def _stop_bridge():
    global _BRIDGE
    bridge, _BRIDGE = _BRIDGE, None
    if bridge is not None:
        bridge.stop()


def PluginMessage(id, data):  # noqa: A002, N802 - Cinema 4D's entry point
    if id == c4d.C4DPL_PROGRAM_STARTED:
        _start_bridge()
        return True
    if id in (c4d.C4DPL_ENDACTIVITY, getattr(c4d, "C4DPL_ENDPROGRAM", -1)):
        _stop_bridge()
        return True
    return False


if __name__ == "__main__":
    plugins.RegisterMessagePlugin(
        id=PLUGIN_ID, str=PLUGIN_NAME, info=0, dat=MeshyDccBridgeMessage()
    )
