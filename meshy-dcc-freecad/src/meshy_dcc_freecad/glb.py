"""Read the triangles of a GLB (binary glTF) file.

Plain stdlib: the adapter imports it to refuse a file early, and the driver
loads it by path inside FreeCAD.
"""

import base64
import json
import math
import struct

# Primitive modes, by number. FreeCAD's glTF reader takes triangles only.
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
_MALFORMED = (AttributeError, LookupError, TypeError, ValueError, struct.error)

# Transforms are 3x4 matrices, row by row. This one turns glTF's metres and
# Y-up into FreeCAD's millimetres and Z-up.
_TO_FREECAD = (1000.0, 0.0, 0.0, 0.0, 0.0, 0.0, -1000.0, 0.0, 0.0, 1000.0, 0.0, 0.0)


def check(path):
    """Raise ``ValueError`` for a GLB whose scene FreeCAD cannot read in full.

    FreeCAD skips what it cannot read with no more than a console warning.
    """
    with open(path, "rb") as stream:
        try:
            header = stream.read(20)
            unreadable = _unreadable(json.loads(stream.read(_json_size(header))))
        except _MALFORMED as exc:
            raise ValueError("Cannot read the GLB file %s: %r" % (path, exc)) from exc
    if unreadable:
        raise ValueError(
            "The GLB file holds %s, which FreeCAD cannot read; remove it, or export the model "
            "again as plain, uncompressed triangles" % unreadable
        )


def read_surface(path):
    """Return the scene's triangles, their area, and whether FreeCAD can place every part.

    Triangles are in millimetres, Z-up, in the pose the file opens in.
    """
    with open(path, "rb") as stream:
        content = stream.read()
    try:
        size = _json_size(content[:20])
        document = json.loads(content[20 : 20 + size])
        buffers = [
            base64.b64decode(buffer["uri"].partition(",")[2])
            if "uri" in buffer
            else memoryview(content)[20 + size + 8 :]
            for buffer in document["buffers"]
        ]
        nodes = list(_nodes(document))
        placeable = all(flag for _index, node, _transform, flag in nodes if "mesh" in node)
        transforms = {index: transform for index, _node, transform, _flag in nodes}
        triangles = []
        for _index, node, transform, _flag in nodes:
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
                triangles.extend(_triangles(document, buffers, primitive, points, mirrored))
    except _MALFORMED as exc:
        raise ValueError("Cannot read the GLB file %s: %r" % (path, exc)) from exc
    return triangles, area(triangles), placeable


def area(triangles):
    total = []
    for (ax, ay, az), (bx, by, bz), (cx, cy, cz) in triangles:
        ux, uy, uz, vx, vy, vz = bx - ax, by - ay, bz - az, cx - ax, cy - ay, cz - az
        x, y, z = uy * vz - uz * vy, uz * vx - ux * vz, ux * vy - uy * vx
        total.append(math.sqrt(x * x + y * y + z * z))
    return math.fsum(total) / 2


def _json_size(header):
    if header[:4] != b"glTF" or header[16:] != b"JSON":
        raise ValueError("not a GLB 2.0 file")
    return struct.unpack_from("<I", header, 12)[0]


def _unreadable(document):
    """What FreeCAD cannot read in the scene it imports, or ``None``."""
    for name in document.get("extensionsRequired", []):
        if name in ("EXT_meshopt_compression", "KHR_meshopt_compression"):
            return name
    if any(not buffer.get("uri", "data:").startswith("data:") for buffer in document["buffers"]):
        return "geometry stored in another file"
    for _index, node, transform, _placeable in _nodes(document):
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
            positions = [document["accessors"][primitive["attributes"]["POSITION"]]]
            for _weight, index in _morphs(primitive, _morph_weights(document, node)):
                positions.append(document["accessors"][index])
            if any(accessor["componentType"] != 5126 for accessor in positions):
                return "quantized vertex positions"
            others = [
                index
                for name, index in primitive["attributes"].items()
                if name.startswith(("JOINTS_", "WEIGHTS_"))
            ]
            if "indices" in primitive:
                others.append(primitive["indices"])
            skin = document["skins"][node["skin"]] if "skin" in node else {}
            if "inverseBindMatrices" in skin:
                others.append(skin["inverseBindMatrices"])
            if any("sparse" in item for item in positions) or any(
                "sparse" in document["accessors"][index] for index in others
            ):
                return "sparse geometry"
    return None


def _nodes(document):
    """Yield every node's index, the node, its transform, and whether FreeCAD can place it.

    Like FreeCAD, this takes the default scene, or the first one when none is named.
    """
    roots = document["scenes"][document.get("scene", 0)].get("nodes", [])
    waiting = [(index, _TO_FREECAD, True) for index in reversed(roots)]
    seen = set()
    while waiting:
        index, parent, placeable = waiting.pop()
        if index in seen:
            continue
        seen.add(index)
        node = document["nodes"][index]
        transform = _multiply(parent, _local_transform(node))
        placeable = placeable and _is_unscaled(node)
        posed = "skin" in node or any(_morph_weights(document, node))
        yield index, node, transform, placeable and not posed
        for child in reversed(node.get("children", [])):
            waiting.append((child, transform, placeable))


def _is_unscaled(node):
    """Whether FreeCAD can place a node as it is.

    It moves a shape only by a transform whose scale factor is exactly 1. Its
    reader takes a scale this close for 1, but works the factor out for a
    matrix, where the rounding of any rotation is enough to miss 1.
    """
    if "matrix" in node:
        m = node["matrix"]
        return list(m[0:3]) + list(m[4:7]) + list(m[8:11]) == [1, 0, 0, 0, 1, 0, 0, 0, 1]
    return all(abs(factor - 1) <= 1e-7 for factor in node.get("scale", ()))


def _local_transform(node):
    if "matrix" in node:
        m = node["matrix"]
        return tuple(m[column * 4 + row] for row in range(3) for column in range(4))
    x, y, z, w = node.get("rotation", (0, 0, 0, 1))
    sx, sy, sz = node.get("scale", (1, 1, 1))
    tx, ty, tz = node.get("translation", (0, 0, 0))
    s = 2 / (x * x + y * y + z * z + w * w)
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
    if "mesh" not in node:
        return ()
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
        points = [
            (x + weight * dx, y + weight * dy, z + weight * dz)
            for (x, y, z), (dx, dy, dz) in zip(points, _values(document, buffers, index, "3f"))
        ]
    return points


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
            _values(document, buffers, joints, "4" + _format(document, joints)),
            _values(document, buffers, weights, "4" + _format(document, weights)),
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


def _triangles(document, buffers, primitive, points, mirrored):
    if "indices" in primitive:
        index = primitive["indices"]
        order = [n for (n,) in _values(document, buffers, index, _format(document, index))]
    else:
        order = range(len(points))
    corners = iter(order)
    return [
        # A mirrored triangle would face inwards.
        (points[a], points[c], points[b]) if mirrored[a] else (points[a], points[b], points[c])
        for a, b, c in zip(corners, corners, corners)
    ]


def _format(document, index):
    return _FORMATS[document["accessors"][index]["componentType"]]


def _values(document, buffers, index, layout):
    accessor = document["accessors"][index]
    view = document["bufferViews"][accessor["bufferView"]]
    start = view.get("byteOffset", 0) + accessor.get("byteOffset", 0)
    item = struct.Struct("<" + layout)
    stride = view.get("byteStride", item.size)
    buffer = buffers[view["buffer"]]
    return [item.unpack_from(buffer, start + n * stride) for n in range(accessor["count"])]
