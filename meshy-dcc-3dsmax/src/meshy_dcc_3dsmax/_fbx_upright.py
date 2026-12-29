"""Stand an imported FBX upright in 3ds Max, and check the result against the file.

3ds Max converts a Y-up FBX to its own Z-up only when the file holds a single
take; one with several takes arrives lying down whatever ``UpAxis`` says. So a
Y-up file is imported as it is stored and its top nodes are turned here.

Whether a model stands upright is read from the nodes, never guessed from the
shape of the model. The file gives each node a world rotation, and with it the
direction of the file's up axis as that node sees it. Reading the same
direction back through the node's transform in 3ds Max shows where the file's
up axis points in the scene; a sound import gives +Z for every node. Bones move
with the take the importer picked, so the file's nodes are posed at time zero
for each take, and the pose the scene agrees with counts.
"""

from __future__ import annotations

import contextlib
import functools
import math
import os
import re
import statistics
import struct
import zlib
from collections import Counter
from typing import Any, Dict, Iterator, List, Optional, Sequence, Tuple

from meshy_dcc_core.asset_import import ImportWarning, ImportWarningCode

from meshy_dcc_3dsmax._fbx_time import (
    _BINARY_MAGIC,
    _FbxReadError,
    _iter_nodes,
    _read_properties,
    _skip_properties,
)

Vector = Tuple[float, ...]
Props = Dict[str, List[Any]]
Curve = Tuple[float, bool]  # Its value at time zero, and whether it changes at all.
Matrix = List[Vector]  # Three rows, applied to column vectors.

_IDENTITY: Matrix = [(1.0, 0.0, 0.0), (0.0, 1.0, 0.0), (0.0, 0.0, 1.0)]
_SCENE_UP = (0.0, 0.0, 1.0)
_LYING_UP = (0.0, 1.0, 0.0)  # Where a Y-up file's up axis points while nothing has turned it.
_COS_TOLERANCE = math.cos(math.radians(5.0))
#: Share of the nodes that must agree. 3ds Max may give a few helper bones axes of their own.
_AGREEMENT = 0.9
#: Cameras and lights look along other axes in 3ds Max than in FBX, so they prove nothing.
_CHECKED_KINDS = {"Mesh", "Null", "LimbNode", "Limb", "Root"}
#: Past the last key of any take, where a controller holds its last value.
_LATE_FRAME = 100000
#: Animation keys read per curve; more than nine hours at 30 fps.
_MAX_KEYS = 1000000
#: Key modes: a cubic curve, and one shaped by tension, continuity and bias instead of slopes.
_CUBIC, _TENSION = 0x8, 0x200
#: FBX rotation orders: the axes in the order they are applied.
_ROTATION_ORDERS = {1: (0, 2, 1), 2: (1, 2, 0), 3: (1, 0, 2), 4: (2, 0, 1), 5: (2, 1, 0)}


class _Model:
    def __init__(self, name: str, kind: str, props: Props) -> None:
        self.name, self.kind, self.props = name, kind, props
        self.parent = 0


class FbxScene:
    """The nodes of an FBX file, with the properties that differ from rest at time zero of every take with a name."""

    def __init__(
        self,
        up: Vector,
        models: Dict[int, _Model],
        poses: List[Dict[int, Props]],
        top_moves: bool,
        moves: bool,
        last_left_out: bool,
    ) -> None:
        self.up, self.models, self.poses, self.top_moves, self.moves = up, models, poses, top_moves, moves
        #: Whether the last take has no name, so that 3ds Max leaves it out.
        self.last_left_out = last_left_out
        self._rotations: Dict[int, Dict[int, Matrix]] = {}

    def rotations(self, pose: Dict[int, Props]) -> Dict[int, Matrix]:
        """World rotation of every node in one of :attr:`poses`, mirrored where the node's scale is negative."""
        if id(pose) in self._rotations:
            return self._rotations[id(pose)]
        world: Dict[int, Matrix] = {0: _IDENTITY}
        for start in self.models:
            chain, node = [], start
            while node not in world:
                if node in chain:
                    raise _FbxReadError("node {} is its own parent".format(node))
                chain.append(node)
                node = self.models[node].parent
            for node in reversed(chain):
                model = self.models[node]
                world[node] = _multiply(world[model.parent], _local_rotation(dict(model.props, **pose.get(node, {}))))
        self._rotations[id(pose)] = world
        return world


# ── reading the file ───────────────────────────────────────────────────────


def read_fbx_scene(file_path: Any) -> Optional[FbxScene]:
    """Read the nodes of a binary FBX (version 7.0 or newer); ``None`` when that is not possible."""
    try:
        path = os.path.abspath(os.path.expanduser(str(file_path)))
        status = os.stat(path)
        return _read_file(path, status.st_mtime_ns, status.st_size)
    except Exception:  # noqa: BLE001 - 3ds Max may still import a file this reader cannot follow
        return None


@functools.lru_cache(maxsize=1)  # Several steps of one import ask for the same file.
def _read_file(path: str, _changed: int, _size: int) -> Optional[FbxScene]:
    with open(path, "rb") as handle:
        if handle.read(21) != _BINARY_MAGIC:
            return None
        handle.read(2)
        version = struct.unpack("<I", handle.read(4))[0]
        return _read_scene(handle, version >= 7500) if version >= 7000 else None


def fbx_moves(file_path: Any) -> bool:
    """Whether anything in the file changes over time; assumed when the file cannot be read."""
    scene = read_fbx_scene(file_path)
    return scene is None or scene.moves


def _read_scene(handle: Any, wide: bool) -> Optional[FbxScene]:
    settings: Props = {}
    models: Dict[int, _Model] = {}
    curve_nodes: Dict[int, Props] = {}
    curves: Dict[int, Curve] = {}
    takes: List[int] = []
    last_left_out = False
    links: List[List[Any]] = []
    for section, (end, count) in _iter_nodes(handle, wide):
        if section == "GlobalSettings":
            _skip_properties(handle, count)
            settings = _property_table(handle, wide, end)
        elif section == "Objects":
            _skip_properties(handle, count)
            for kind, (object_end, object_count) in _iter_nodes(handle, wide, end):
                if kind not in ("Model", "AnimationStack", "AnimationCurveNode", "AnimationCurve"):
                    continue
                object_id, name, subtype = _read_properties(handle, object_count)[:3]
                if kind == "Model":
                    table = _property_table(handle, wide, object_end)
                    models[object_id] = _Model(name.split("\x00")[0], subtype, table)
                elif kind == "AnimationStack":
                    # As measured in 3ds Max 2027, the importer leaves out a take without a name.
                    last_left_out = not name.split("\x00")[0]
                    if not last_left_out:
                        takes.append(object_id)
                elif kind == "AnimationCurveNode":
                    curve_nodes[object_id] = _property_table(handle, wide, object_end)
                else:
                    curves[object_id] = _read_curve(handle, wide, object_end)
        elif section == "Connections":
            _skip_properties(handle, count)
            links = [_read_properties(handle, n) for name, (_, n) in _iter_nodes(handle, wide, end) if name == "C"]
    if not models:
        return None
    for _kind, child, parent in (link[:3] for link in links):
        if child in models and parent in models:
            models[child].parent = parent
    up_axis = settings.get("UpAxis", [1])[-1]
    if up_axis not in (0, 1, 2):
        raise _FbxReadError("up axis {}".format(up_axis))
    up = [0.0, 0.0, 0.0]
    up[int(up_axis)] = float(settings.get("UpAxisSign", [1])[-1])
    poses, top_moves = _read_poses(models, curve_nodes, curves, takes, links)
    moves = any(changes for _value, changes in curves.values())
    return FbxScene(tuple(up), models, poses, top_moves, moves, last_left_out)


def _read_poses(
    models: Dict[int, _Model],
    curve_nodes: Dict[int, Props],
    curves: Dict[int, Curve],
    takes: List[int],
    links: List[List[Any]],
) -> Tuple[List[Dict[int, Props]], bool]:
    """The rest pose, the pose at time zero of each take, and whether any top node moves in a take."""
    layer_take = {link[1]: link[2] for link in links if link[2] in takes}
    node_take: Dict[int, int] = {}
    targets: List[Tuple[int, int, str]] = []
    channels: Dict[int, Dict[int, int]] = {}
    for link in links:
        child, parent = link[1], link[2]
        if child in curve_nodes and parent in layer_take:
            node_take[child] = layer_take[parent]
        elif child in curve_nodes and parent in models and len(link) > 3:
            targets.append((child, parent, link[3]))
        elif child in curves and parent in curve_nodes and len(link) > 3 and link[3] in ("d|X", "d|Y", "d|Z"):
            channels.setdefault(parent, {})["XYZ".index(link[3][-1])] = child
    poses: Dict[int, Dict[int, Props]] = {take: {} for take in takes}
    top_moves = False
    for curve_node, model_id, prop in targets:
        if curve_node not in node_take or prop not in ("Lcl Translation", "Lcl Rotation", "Lcl Scaling"):
            continue
        keyed = channels.get(curve_node, {})
        if models[model_id].parent == 0:
            top_moves = top_moves or any(curves[curve][1] for curve in keyed.values())
        if prop != "Lcl Translation":
            values = list(_vector(models[model_id].props, prop, (1.0,) * 3 if prop == "Lcl Scaling" else (0.0,) * 3))
            for axis in range(3):
                fixed = curve_nodes[curve_node].get("d|" + "XYZ"[axis])
                if axis in keyed:
                    values[axis] = curves[keyed[axis]][0]
                elif fixed:
                    values[axis] = float(fixed[-1])
            # With several layers, the first one is the base.
            poses[node_take[curve_node]].setdefault(model_id, {}).setdefault(prop, values)
    return [{}] + [poses[take] for take in takes], top_moves


def _property_table(handle: Any, wide: bool, end: int) -> Props:
    """The values of a node's ``Properties70`` entries by name."""
    table: Props = {}
    for name, (node_end, count) in _iter_nodes(handle, wide, end):
        if name != "Properties70":
            continue
        _skip_properties(handle, count)
        for _entry, (_entry_end, entry_count) in _iter_nodes(handle, wide, node_end):
            entry = _read_properties(handle, entry_count)
            if len(entry) > 4:
                table[entry[0]] = entry[4:]
    return table


def _read_curve(handle: Any, wide: bool, end: int) -> Curve:
    times: Sequence[Any] = ()
    values: Sequence[Any] = ()
    numbers: Sequence[Any] = ()
    modes: Sequence[Any] = ()
    for name, _header in _iter_nodes(handle, wide, end):
        if name == "KeyTime":
            times = _read_array(handle)
        elif name == "KeyValueFloat":
            values = _read_array(handle)
        elif name == "KeyAttrDataFloat":
            numbers = _read_array(handle)
        elif name == "KeyAttrFlags":
            modes = _read_array(handle)
    if not times or len(times) != len(values):
        raise _FbxReadError("animation curve without matching times and values")
    # Equal keys may swing out between them. Each mode has four numbers, on a cubic curve the slopes on both sides first.
    swings = len(times) > 1 and any(
        mode & _CUBIC and not mode & _TENSION and any(abs(slope) > 1e-4 for slope in numbers[4 * i : 4 * i + 2])
        for i, mode in enumerate(modes)
    )
    moves = swings or _differ(min(values), max(values))
    return _value_at_zero(times, values, moves), moves


def _read_array(handle: Any) -> Sequence[Any]:
    code = handle.read(1).decode("ascii")
    count, encoding, size = struct.unpack("<III", handle.read(12))
    layout = "<{}{}".format(count, {"l": "q"}.get(code, code))
    if count > _MAX_KEYS:
        raise _FbxReadError("{} values in one animation curve".format(count))
    if not encoding and size != struct.calcsize(layout):
        raise _FbxReadError("animation curve of another length than declared")
    data = handle.read(size)
    if encoding:
        # A damaged or hostile file may unpack to far more than it declares.
        data = zlib.decompressobj().decompress(data, struct.calcsize(layout) + 1)
    if len(data) != struct.calcsize(layout):
        raise _FbxReadError("animation curve of another length than declared")
    return struct.unpack(layout, data)


def _value_at_zero(times: Sequence[int], values: Sequence[float], moves: bool) -> float:
    """The value at time zero, or NaN when the curve moves and only the interpolation between two keys would tell.

    NaN spreads to every node below, and nodes without a known rotation are not used as evidence.
    """
    after = next((i for i, time in enumerate(times) if time >= 0), len(times) - 1)
    if after == 0 or times[after] <= 0 or not moves:
        return values[after]
    return math.nan


def _differ(a: float, b: float) -> bool:
    return abs(a - b) > 1e-4 * max(1.0, abs(a), abs(b))


# ── rotations ──────────────────────────────────────────────────────────────


def _multiply(a: Matrix, b: Matrix) -> Matrix:
    columns = list(zip(*b))
    return [tuple(sum(x * y for x, y in zip(row, column)) for column in columns) for row in a]


def _euler(angles: Sequence[float], order: int = 0) -> Matrix:
    result = _IDENTITY
    for axis in _ROTATION_ORDERS.get(order, (0, 1, 2)):
        cos, sin = math.cos(math.radians(angles[axis])), math.sin(math.radians(angles[axis]))
        j, k = (axis + 1) % 3, (axis + 2) % 3
        turn = [list(row) for row in _IDENTITY]
        turn[j][j], turn[j][k], turn[k][j], turn[k][k] = cos, -sin, sin, cos
        result = _multiply([tuple(row) for row in turn], result)
    return result


def _vector(props: Props, name: str, default: Vector = (0.0, 0.0, 0.0)) -> Vector:
    return tuple(float(value) for value in props.get(name, default)[:3])


def _local_rotation(props: Props) -> Matrix:
    angles = _vector(props, "Lcl Rotation")
    if props.get("RotationActive", [0])[-1]:
        # FBX applies the rotation order and the pre- and post-rotation only when this is set.
        rotation = _euler(angles, int(props.get("RotationOrder", [0])[-1]))
        rotation = _multiply(_euler(_vector(props, "PreRotation")), rotation)
        undone = [tuple(column) for column in zip(*_euler(_vector(props, "PostRotation")))]
        rotation = _multiply(rotation, undone)
    else:
        rotation = _euler(angles)
    signs = [math.copysign(1.0, value) if value == value else value for value in _vector(props, "Lcl Scaling", (1.0, 1.0, 1.0))]
    return [tuple(value * sign for value, sign in zip(row, signs)) for row in rotation]


# ── the nodes in 3ds Max ───────────────────────────────────────────────────


@contextlib.contextmanager
def _at_frame(frame: int) -> Iterator[None]:
    """Read and write transforms at *frame* without adding keys when Auto Key is on."""
    import pymxs  # noqa: PLC0415 - only importable inside 3ds Max

    with contextlib.ExitStack() as stack:
        for name, value in (("animate", False), ("attime", frame)):
            context = getattr(pymxs, name, None)
            if callable(context):
                stack.enter_context(context(value))
        yield


def _rows(node: Any) -> List[Vector]:
    """The node's world transform: where its three axes point, then its position."""
    matrix = node.transform
    return [(float(r.x), float(r.y), float(r.z)) for r in (matrix.row1, matrix.row2, matrix.row3, matrix.row4)]


def _set_rows(runtime: Any, node: Any, rows: Sequence[Vector]) -> None:
    node.transform = runtime.matrix3(*[runtime.Point3(*row) for row in rows])


def _matching_nodes(nodes: Sequence[Any], scene: FbxScene) -> List[Tuple[int, Any]]:
    """Pair the file's nodes with the imported ones by name, leaving out any name that is not unique."""
    count = Counter(model.name for model in scene.models.values())
    named: Dict[str, List[Any]] = {}
    for node in nodes:
        name = str(node.name)
        named.setdefault(name, []).append(node)
        # The scene may already use the name, and 3ds Max then adds three digits to it.
        if name not in count and re.search(r"\d{3}$", name):
            named.setdefault(name[:-3], []).append(node)
    return [
        (model_id, named[model.name][0])
        for model_id, model in scene.models.items()
        if model.kind in _CHECKED_KINDS and count[model.name] == 1 and len(named.get(model.name, ())) == 1
    ]


def _possible_poses(scene: FbxScene, animated: bool) -> List[Dict[int, Props]]:
    """The poses of the file that 3ds Max may have left the nodes in, the likeliest last."""
    if animated and scene.last_left_out:
        return scene.poses  # Whether the nodes are then at rest or in a take before it was not measured.
    # The nodes follow a take, the last one so far as measured. Without animation 3ds Max 2027 leaves them as they
    # are at frame 0 of the last take (range_from_0 sees to the frame), and at rest only when there is no take.
    return (scene.poses[1:] if animated else scene.poses[1:][-1:]) or scene.poses


def _file_up_by_pose(
    nodes: Sequence[Any], scene: FbxScene, poses: Sequence[Dict[int, Props]]
) -> List[Tuple[Dict[int, Props], Vector]]:
    """Where the file's up axis points in the scene, for each of *poses* in which the nodes agree on it."""
    pairs = sorted(_matching_nodes(nodes, scene), key=lambda pair: scene.models[pair[0]].parent != 0)
    with _at_frame(0):
        placed = [(model_id, _rows(node)) for model_id, node in pairs]
    agreed: List[Tuple[Dict[int, Props], Vector]] = []
    for pose in reversed(poses):
        rotations = scene.rotations(pose)
        top, all_nodes = [], []
        for model_id, rows in placed:
            direction = _carried(rotations[model_id], rows, scene.up)
            if direction is not None:
                all_nodes.append(direction)
                if scene.models[model_id].parent == 0:
                    top.append(direction)
        if not all_nodes:
            return []
        # The median is one of the many when no top node was found and a few helper bones point elsewhere.
        found = top[0] if top else tuple(statistics.median(axis) for axis in zip(*all_nodes))
        agreeing = sum(_same(direction, found) for direction in all_nodes)
        if all(_same(direction, found) for direction in top) and agreeing >= _AGREEMENT * len(all_nodes):
            agreed.append((pose, found))
    return agreed


def _one_direction(agreed: Sequence[Vector]) -> Optional[Vector]:
    """The direction the poses give together, or ``None`` when they contradict each other or give none."""
    # A moving node on its own agrees with itself in any pose; only the right pose gives a clean axis.
    clean = [up for up in agreed if _same(up, _SCENE_UP) or _same(up, _LYING_UP)]
    if clean and not all(_same(up, clean[0]) for up in clean):
        return None  # Which take 3ds Max imported decides, and the nodes do not say.
    return next(iter(clean + list(agreed)), None)


def _carried(rotation: Matrix, rows: Sequence[Vector], up: Vector) -> Optional[Vector]:
    """Take *up* into the node's own axes with the file's rotation, and out again with the scene's."""
    own = [sum(rotation[k][axis] * up[k] for k in range(3)) for axis in range(3)]
    result = [0.0, 0.0, 0.0]
    for share, row in zip(own, rows):
        length = math.sqrt(sum(value * value for value in row))
        if length < 1e-9:
            return None
        result = [total + share * value / length for total, value in zip(result, row)]
    return None if any(math.isnan(value) for value in result) else tuple(result)


def _same(a: Vector, b: Vector) -> bool:
    return sum(x * y for x, y in zip(a, b)) >= _COS_TOLERANCE


def importer_up_axis(scene: Optional[FbxScene], *, adds_nodes: bool, animated: bool) -> str:
    """The ``UpAxis`` to import with: ``Y`` keeps a Y-up file as stored, for :func:`stand_up` to turn.

    3ds Max converts the rest itself: a file with another up axis, one this
    module cannot read, one merged into nodes that are already upright, and one
    whose top nodes move, since turning those would mean redoing their keys.
    """
    turnable = scene is not None and scene.up == _LYING_UP and adds_nodes and not (animated and scene.top_moves)
    return "Y" if turnable else "Z"


def stand_up(
    runtime: Any, nodes: Sequence[Any], scene: Optional[FbxScene], *, up_axis: str, animated: bool
) -> Optional[ImportWarning]:
    """Check that *nodes*, imported with *up_axis*, are upright, turning them first if they were left lying.

    Returns a warning when they are not upright, or when that could not be
    confirmed.
    """
    if scene is None:
        return not_confirmed("the positions stored in the FBX file could not be read")
    poses = _possible_poses(scene, animated)
    found = _file_up_by_pose(nodes, scene, poses)
    up = _one_direction([direction for _pose, direction in found])
    problem = "3ds Max did not convert the file's up axis"
    # With Y the importer converted nothing, so nodes that do not tell are lying down too.
    if up_axis == "Y" and (up is None or _same(up, _LYING_UP)):
        problem = _turn(runtime, nodes) or problem
        # For the same reason the nodes are in a pose that had them lying, and the others prove nothing.
        lying = [pose for pose, direction in found if _same(direction, _LYING_UP)]
        found = _file_up_by_pose(nodes, scene, lying or poses)
        up = _one_direction([direction for _pose, direction in found])
    if up is None:
        return not_confirmed("the imported nodes do not match the FBX file")
    if _same(up, _SCENE_UP):
        return None
    return ImportWarning(
        code=ImportWarningCode.UNSUPPORTED_FEATURE,
        message="The imported model is not upright: {}. Rotate it by hand".format(problem),
    )


def not_confirmed(reason: str) -> ImportWarning:
    return ImportWarning(
        code=ImportWarningCode.UNKNOWN,
        message="Could not confirm that the imported model is upright: {}. Check it in the viewport".format(reason),
    )


def _turn(runtime: Any, nodes: Sequence[Any]) -> Optional[str]:
    """Turn the top nodes 90 degrees about the world X axis; on failure put them back and say why."""
    handles = {int(node.handle) for node in nodes}
    top = [node for node in nodes if node.parent is None or int(node.parent.handle) not in handles]
    with _at_frame(0):
        before = [(node, _rows(node)) for node in top]
    wanted = [(node, [(x, -z, y) for x, y, z in rows]) for node, rows in before]
    problem = None
    try:
        with _at_frame(0):
            for node, rows in wanted:
                _set_rows(runtime, node, rows)
        for frame in (0, _LATE_FRAME):
            with _at_frame(frame):
                loose = [str(node.name) for node, rows in wanted if not _close(_rows(node), rows)]
            if loose:
                problem = "{} did not keep its new rotation".format(", ".join(loose[:3]))
                break
    except Exception as exc:  # noqa: BLE001 - pymxs raises host-specific errors
        problem = "it could not be rotated ({})".format(exc)
    if problem:
        with _at_frame(0):
            for node, rows in before:
                with contextlib.suppress(Exception):
                    _set_rows(runtime, node, rows)
    return problem


def _close(a: Sequence[Vector], b: Sequence[Vector]) -> bool:
    return all(abs(x - y) <= 1e-3 * max(1.0, abs(y)) for p, q in zip(a, b) for x, y in zip(p, q))
