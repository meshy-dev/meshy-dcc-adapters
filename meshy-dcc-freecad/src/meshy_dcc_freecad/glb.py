"""Read the triangles of a GLB (binary glTF) file.

Plain stdlib: the adapter imports it to refuse a file early, and the driver
loads it by path inside FreeCAD.
"""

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
_INDEX_FORMATS = {5121: "<B", 5123: "<H", 5125: "<I"}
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
    """Return the scene's triangles, their area, and whether no node is scaled.

    Triangles are in millimetres, Z-up, with every node's transform applied.
    """
    with open(path, "rb") as stream:
        content = stream.read()
    try:
        size = _json_size(content[:20])
        document = json.loads(content[20 : 20 + size])
        binary = memoryview(content)[20 + size + 8 :]
        triangles = []
        unscaled = True
        for node, transform, placeable in _mesh_nodes(document):
            unscaled = unscaled and placeable
            for primitive in document["meshes"][node["mesh"]]["primitives"]:
                triangles.extend(_triangles(document, binary, primitive, transform))
    except _MALFORMED as exc:
        raise ValueError("Cannot read the GLB file %s: %r" % (path, exc)) from exc
    return triangles, area(triangles), unscaled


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
    if any("uri" in buffer for buffer in document.get("buffers", [])):
        return "geometry stored outside its binary part"
    for node, transform, _placeable in _mesh_nodes(document):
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
            positions = document["accessors"][primitive["attributes"]["POSITION"]]
            if positions["componentType"] != 5126:
                return "quantized vertex positions"
            if "sparse" in positions or (
                "indices" in primitive and "sparse" in document["accessors"][primitive["indices"]]
            ):
                return "sparse vertex positions or triangles"
    return None


def _mesh_nodes(document):
    """Yield every node with a mesh, its transform, and whether FreeCAD can place it.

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
        if "mesh" in node:
            yield node, transform, placeable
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


def _triangles(document, binary, primitive, transform):
    a, b, c, d, e, f, g, h, i, j, k, l = transform  # noqa: E741
    points = [
        (a * x + b * y + c * z + d, e * x + f * y + g * z + h, i * x + j * y + k * z + l)
        for x, y, z in _values(document, binary, primitive["attributes"]["POSITION"], "<3f")
    ]
    if "indices" in primitive:
        index = primitive["indices"]
        layout = _INDEX_FORMATS[document["accessors"][index]["componentType"]]
        points = [points[n] for (n,) in _values(document, binary, index, layout)]
    corners = iter(points)
    if _determinant(transform) < 0:  # a mirrored part would face inwards
        return [(p, r, q) for p, q, r in zip(corners, corners, corners)]
    return list(zip(corners, corners, corners))


def _values(document, binary, index, layout):
    accessor = document["accessors"][index]
    view = document["bufferViews"][accessor["bufferView"]]
    start = view.get("byteOffset", 0) + accessor.get("byteOffset", 0)
    item = struct.Struct(layout)
    stride = view.get("byteStride", item.size)
    return [item.unpack_from(binary, start + n * stride) for n in range(accessor["count"])]
