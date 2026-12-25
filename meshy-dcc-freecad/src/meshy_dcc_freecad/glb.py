"""Read the triangles of a GLB (binary glTF) file.

Plain stdlib: the adapter imports it to refuse a file early, and the driver
loads it by path inside FreeCAD.
"""

import base64
import json
import math
import struct
from array import array

# Primitive modes, by number. Only plain triangles are read.
_MODES = (
    "points",
    "lines",
    "a line loop",
    "a line strip",
    "triangles",
    "a triangle strip",
    "a triangle fan",
)
_FORMATS = {5121: "B", 5123: "H", 5125: "I", 5126: "f"}
_TYPES = {1: "SCALAR", 3: "VEC3", 4: "VEC4", 16: "MAT4"}
# Words in the names of required extensions that leave the shape alone. Quantized
# positions, the part of KHR_mesh_quantization that matters here, are refused on
# their own.
_HARMLESS_EXTENSIONS = ("material", "texture", "light", "animation", "xmp", "quantization")
_MALFORMED = (
    ArithmeticError,
    AttributeError,
    LookupError,
    TypeError,
    ValueError,
    struct.error,
)

# Transforms are 3x4 matrices, row by row. This one turns glTF's metres and
# Y-up into FreeCAD's millimetres and Z-up.
_TO_FREECAD = (1000.0, 0.0, 0.0, 0.0, 0.0, 0.0, -1000.0, 0.0, 0.0, 1000.0, 0.0, 0.0)
# FreeCAD takes two points this close (mm) for one, and drops a triangle that
# has both.
_SAME_POINT = 1e-6


def check(path):
    """Raise ``ValueError`` for a GLB that :func:`read_triangles` cannot read as it is meant."""
    with open(path, "rb") as stream:
        try:
            header = stream.read(20)
            unreadable = _unreadable(json.loads(stream.read(_json_size(header))))
        except _MALFORMED as exc:
            raise _damaged(path, exc) from exc
    if unreadable:
        raise ValueError(
            "The GLB file holds %s, which cannot be imported; remove it, or export the model "
            "again as plain, uncompressed triangles" % unreadable
        )


def read_triangles(path):
    """Return the triangles of the scene the file opens with, in the pose it opens in.

    They are in millimetres and Z-up. A triangle with two corners at one point
    has no surface and FreeCAD cannot hold it, so it is left out.
    """
    with open(path, "rb") as stream:
        content = stream.read()
    try:
        size = _json_size(content[:20])
        document = json.loads(content[20 : 20 + size])
        length = struct.unpack_from("<I", content, 8)[0]
        if length > len(content):
            raise ValueError("only %d of its %d bytes are there" % (len(content), length))
        buffers = [
            base64.b64decode(buffer["uri"].partition(",")[2])
            if "uri" in buffer
            else content[20 + size + 8 :]
            for buffer in document.get("buffers", ())
        ]
        nodes = list(_nodes(document))
        transforms = {index: transform for index, _node, transform in nodes}
        triangles = []
        for _index, node, transform in nodes:
            if "mesh" not in node:
                continue
            bones = _bones(document, buffers, node["skin"], transforms) if "skin" in node else None
            weights = _morph_weights(document, node)
            for primitive in document["meshes"][node["mesh"]]["primitives"]:
                points = _points(document, buffers, primitive, weights)
                if bones:
                    points, mirrored = _pose(document, buffers, primitive, points, bones)
                else:
                    mirrored = [_determinant(transform) < 0] * len(points)
                    points = _move(points, transform)
                points = _single_precision(points)
                triangles.extend(_triangles(document, buffers, primitive, points, mirrored))
    except _MALFORMED as exc:
        raise _damaged(path, exc) from exc
    return triangles


def area(triangles):
    total = []
    for (ax, ay, az), (bx, by, bz), (cx, cy, cz) in triangles:
        ux, uy, uz, vx, vy, vz = bx - ax, by - ay, bz - az, cx - ax, cy - ay, cz - az
        x, y, z = uy * vz - uz * vy, uz * vx - ux * vz, ux * vy - uy * vx
        total.append(math.sqrt(x * x + y * y + z * z))
    return math.fsum(total) / 2


def _damaged(path, reason):
    detail = reason if isinstance(reason, ValueError) else repr(reason)
    return ValueError("The GLB file %s is damaged or not a GLB 2.0 file: %s" % (path, detail))


def _json_size(header):
    if header[:4] != b"glTF" or header[16:] != b"JSON":
        raise ValueError("no GLB header")
    return struct.unpack_from("<I", header, 12)[0]


def _unreadable(document):
    """What the default scene holds that cannot be read as it is meant, or ``None``."""
    for name in document.get("extensionsRequired", []):
        if not any(word in name for word in _HARMLESS_EXTENSIONS):
            return name
    if any(
        not buffer.get("uri", "data:").startswith("data:") for buffer in document.get("buffers", ())
    ):
        return "geometry stored in another file"
    for _index, node, transform in _nodes(document):
        if "mesh" not in node:
            continue
        if "EXT_mesh_gpu_instancing" in node.get("extensions", {}):
            return "EXT_mesh_gpu_instancing"
        if _determinant(transform) == 0:
            return "a part scaled to zero"
        for primitive in document["meshes"][node["mesh"]]["primitives"]:
            mode = primitive.get("mode", 4)
            if mode != 4:
                return _MODES[mode]
            if "KHR_draco_mesh_compression" in primitive.get("extensions", {}):
                return "KHR_draco_mesh_compression"
            attributes = primitive["attributes"]
            positions = [attributes["POSITION"]]
            positions += [index for _, index in _morphs(primitive, _morph_weights(document, node))]
            if any(document["accessors"][index]["componentType"] != 5126 for index in positions):
                return "quantized vertex positions"
            used = list(positions)
            if "indices" in primitive:
                used.append(primitive["indices"])
            if "skin" in node:
                used += [
                    attributes[name] for name in attributes if name[:6] in ("JOINTS", "WEIGHT")
                ]
                skin = document["skins"][node["skin"]]
                if "inverseBindMatrices" in skin:
                    used.append(skin["inverseBindMatrices"])
            if any("sparse" in document["accessors"][index] for index in used):
                return "sparse geometry"
    return None


def _nodes(document):
    """Yield the index, the node and its transform for every node of the default scene."""
    roots = document["scenes"][document.get("scene", 0)].get("nodes", [])
    waiting = [(index, _TO_FREECAD) for index in reversed(roots)]
    seen = set()
    while waiting:
        index, parent = waiting.pop()
        if index in seen:
            raise ValueError("node %d is in the scene twice" % index)
        seen.add(index)
        node = document["nodes"][index]
        transform = _multiply(parent, _local_transform(node))
        yield index, node, transform
        waiting.extend((child, transform) for child in reversed(node.get("children", [])))


def _local_transform(node):
    if "matrix" in node:
        m = node["matrix"]
        return tuple(m[column * 4 + row] for row in range(3) for column in range(4))
    x, y, z, w = node.get("rotation", (0, 0, 0, 1))
    sx, sy, sz = node.get("scale", (1, 1, 1))
    tx, ty, tz = node.get("translation", (0, 0, 0))
    length = x * x + y * y + z * z + w * w
    if not length:
        raise ValueError("a rotation without a direction")
    s = 2 / length
    return (
        (1 - s * (y * y + z * z)) * sx,
        s * (x * y - z * w) * sy,
        s * (x * z + y * w) * sz,
        tx,
        s * (x * y + z * w) * sx,
        (1 - s * (x * x + z * z)) * sy,
        s * (y * z - x * w) * sz,
        ty,
        s * (x * z - y * w) * sx,
        s * (y * z + x * w) * sy,
        (1 - s * (x * x + y * y)) * sz,
        tz,
    )


def _multiply(a, b):
    return tuple(
        sum(a[row + k] * b[k * 4 + column] for k in range(3)) + (a[row + 3] if column == 3 else 0)
        for row in (0, 4, 8)
        for column in range(4)
    )


def _determinant(m):
    return (
        m[0] * (m[5] * m[10] - m[6] * m[9])
        - m[1] * (m[4] * m[10] - m[6] * m[8])
        + m[2] * (m[4] * m[9] - m[5] * m[8])
    )


def _morph_weights(document, node):
    """The weights of the mesh's morph targets in the pose the file opens in."""
    return node.get("weights", document["meshes"][node["mesh"]].get("weights", ()))


def _morphs(primitive, weights):
    """The weight and position offsets of every morph target in use."""
    return [
        (weight, target["POSITION"])
        for weight, target in zip(weights, primitive.get("targets", ()))
        if weight and "POSITION" in target
    ]


def _points(document, buffers, primitive, weights):
    points = _values(document, buffers, primitive["attributes"]["POSITION"], "3f")
    for weight, index in _morphs(primitive, weights):
        offsets = _per_vertex(points, _values(document, buffers, index, "3f"))
        points = [
            (x + weight * dx, y + weight * dy, z + weight * dz)
            for (x, y, z), (dx, dy, dz) in zip(points, offsets)
        ]
    return points


def _per_vertex(points, values):
    if len(values) != len(points):
        raise ValueError("%d values for %d vertices" % (len(values), len(points)))
    return values


def _move(points, transform):
    a, b, c, d, e, f, g, h, i, j, k, m = transform
    return [
        (a * x + b * y + c * z + d, e * x + f * y + g * z + h, i * x + j * y + k * z + m)
        for x, y, z in points
    ]


def _bones(document, buffers, index, transforms):
    """The transform each joint of a skin gives the mesh."""
    skin = document["skins"][index]
    bones = [transforms[joint] for joint in skin["joints"]]
    if "inverseBindMatrices" not in skin:
        return bones
    binds = _values(document, buffers, skin["inverseBindMatrices"], "16f")
    return [_multiply(bone, _local_transform({"matrix": m})) for bone, m in zip(bones, binds)]


def _pose(document, buffers, primitive, points, bones):
    """Place a skinned mesh, which follows its joints and not its own node.

    Rigged models often sit under a skeleton scaled to 0.01 that the joints undo.
    """
    attributes = primitive["attributes"]
    influences = [[] for _point in points]
    for group in range(len(attributes)):
        if "JOINTS_%d" % group not in attributes:
            break
        joints, weights = attributes["JOINTS_%d" % group], attributes["WEIGHTS_%d" % group]
        for found, names, shares in zip(
            influences,
            _per_vertex(
                points, _values(document, buffers, joints, "4" + _format(document, joints))
            ),
            _per_vertex(
                points, _values(document, buffers, weights, "4" + _format(document, weights))
            ),
        ):
            found.extend((share, name) for share, name in zip(shares, names) if share)
    blends = {}
    posed, mirrored = [], []
    for point, found in zip(points, influences):
        key = tuple(found) or ((1, 0),)  # no weights: follow the first joint
        if key not in blends:
            total = sum(share for share, _name in key)
            blend = tuple(
                sum(share * bones[name][n] for share, name in key) / total for n in range(12)
            )
            blends[key] = blend, _determinant(blend) < 0
        blend, flipped = blends[key]
        posed.extend(_move([point], blend))
        mirrored.append(flipped)
    return posed, mirrored


def _single_precision(points):
    """Round the points the way FreeCAD's mesh stores them."""
    flat = array("f", [value for point in points for value in point])
    if not all(map(math.isfinite, flat)):
        raise ValueError("a vertex position is not a finite number")
    values = iter(flat)
    return list(zip(values, values, values))


def _triangles(document, buffers, primitive, points, mirrored):
    if "indices" in primitive:
        index = primitive["indices"]
        order = [n for (n,) in _values(document, buffers, index, _format(document, index))]
        if order and max(order) >= len(points):
            raise ValueError("a triangle uses vertex %d of %d" % (max(order) + 1, len(points)))
    else:
        order = range(len(points))
    if len(order) % 3:
        raise ValueError("%d corners do not make whole triangles" % len(order))
    corners = iter(order)
    triangles = []
    for a, b, c in zip(corners, corners, corners):
        p, q, r = points[a], points[b], points[c]
        if _same_point(p, q) or _same_point(q, r) or _same_point(r, p):
            continue
        # A mirrored triangle would face inwards. The corners of a rigged one can
        # disagree, so most of them decide, whichever comes first.
        flip = mirrored[a] + mirrored[b] + mirrored[c] > 1
        triangles.append((p, r, q) if flip else (p, q, r))
    return triangles


def _same_point(p, q):
    return (
        abs(p[0] - q[0]) < _SAME_POINT
        and abs(p[1] - q[1]) < _SAME_POINT
        and abs(p[2] - q[2]) < _SAME_POINT
    )


def _format(document, index):
    return _FORMATS[document["accessors"][index]["componentType"]]


def _values(document, buffers, index, layout):
    accessor = document["accessors"][index]
    view = document["bufferViews"][accessor["bufferView"]]
    start = view.get("byteOffset", 0)
    data = memoryview(buffers[view["buffer"]])[start : start + view["byteLength"]]
    item = struct.Struct("<" + layout)
    expected = _TYPES[int(layout[:-1] or 1)]
    if accessor["type"] != expected:
        raise ValueError("an array holds %s instead of %s" % (accessor["type"], expected))
    stride = view.get("byteStride") or item.size
    offset = accessor.get("byteOffset", 0)
    return [item.unpack_from(data, offset + n * stride) for n in range(accessor["count"])]
