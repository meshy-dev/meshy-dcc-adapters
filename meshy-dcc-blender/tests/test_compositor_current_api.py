"""Compositor behavior across Blender scene APIs."""

from types import SimpleNamespace

from tests.conftest import load_and_call
from tests.test_skills_compositor import (
    FakeNode,
    FakeNodeTree,
    FakeScene,
    FakeSocket,
    FakeSocketCollection,
    _bpy_with_scene,
    _call,
)


def _modern_bpy():
    scene = SimpleNamespace(name="Scene", compositing_node_group=None, render=SimpleNamespace(use_compositing=False))
    bpy = _bpy_with_scene(scene)
    bpy.app.version = (5, 0, 1)

    def new(name, tree_type):
        assert tree_type == "CompositorNodeTree"
        tree = FakeNodeTree()
        tree.name = name
        tree.interface = SimpleNamespace(items_tree=[])

        def new_socket(name, in_out, socket_type):
            socket = SimpleNamespace(name=name, identifier=name, in_out=in_out, socket_type=socket_type)
            tree.interface.items_tree.append(socket)
            return socket

        tree.interface.new_socket = new_socket
        old_new = tree.nodes.new

        def new_node(type):  # noqa: A002
            assert type != "CompositorNodeComposite"
            if type == "NodeGroupOutput":
                node = FakeNode(type, inputs=[(socket.name,) for socket in tree.interface.items_tree])
                node.is_active_output = True
                tree.nodes._nodes.append(node)
                return node
            return old_new(type)

        tree.nodes.new = new_node
        return tree

    bpy.data.node_groups.new.side_effect = new
    return bpy, scene


def test_default_setup_wires_legacy_and_current_render_outputs():
    legacy = _bpy_with_scene(FakeScene())
    legacy.app.version = (4, 5, 0)
    modern, scene = _modern_bpy()
    for bpy, output in ((legacy, "CompositorNodeComposite"), (modern, "NodeGroupOutput")):
        assert _call("setup_compositor_tree", bpy)["success"]
        result = load_and_call("blender-node-graph/scripts/get_compositor_node_tree.py", bpy)
        assert result["success"], result
        assert {node["bl_idname"] for node in result["context"]["nodes"]} == {"CompositorNodeRLayers", output}
        assert result["context"]["link_count"] == 1
    assert legacy.context.scene.use_nodes
    assert scene.render.use_compositing
    tree = scene.compositing_node_group
    assert tree.interface.items_tree[0].socket_type == "NodeSocketColor"

    original = next(iter(tree.links))
    target = original.to_socket
    target.identifier = tree.interface.items_tree[0].identifier = "Socket_0"
    shadow = FakeSocket("Socket_0")
    shadow.identifier = "Socket_1"
    shadow._node = original.to_node
    original.to_node.inputs = FakeSocketCollection([shadow, target])
    tree.links.remove(original)
    assert _call("setup_compositor_tree", modern)["success"]
    original = next(iter(tree.links))
    assert original.to_socket is target

    custom = tree.nodes.new("CompositorNodeBlur")
    tree.links.remove(original)
    link = tree.links.new(custom.outputs.get("Image"), original.to_socket)
    assert _call("setup_compositor_tree", modern)["success"]
    assert list(tree.links) == [link]

    for legacy, native in (("CompositorNodeMixRGB", "ShaderNodeMix"), ("CompositorNodeCurveVec", "ShaderNodeVectorCurve")):
        catalog = _call("list_compositor_node_types", modern, search=native)
        assert any(entry.get("legacy_id") == legacy for entry in catalog["context"]["node_types"])
        created = _call("create_compositor_node", modern, node_type=native)
        assert created["success"], created
        if native == "ShaderNodeMix":
            assert tree.nodes.get(created["context"]["node"]["name"]).data_type == "RGBA"


def test_current_toggle_preserves_tree_and_generic_readback():
    bpy, scene = _modern_bpy()
    tree = bpy.data.node_groups.new("Existing", "CompositorNodeTree")
    scene.compositing_node_group = tree
    scene.render.use_compositing = True

    assert _call("set_compositor_enabled", bpy, enabled=False)["success"]
    assert not scene.render.use_compositing
    assert scene.compositing_node_group is tree
    result = load_and_call(
        "blender-shader-nodes/scripts/list_nodes.py", bpy, node_tree_ref={"kind": "compositor"}
    )
    assert result["success"], result
    assert not scene.render.use_compositing
    graphs = load_and_call("blender-node-graph/scripts/list_all_node_graphs.py", bpy)
    assert [graph["kind"] for graph in graphs["context"]["node_graphs"]] == ["compositor"]


def test_current_shared_compositor_group_cannot_be_cleared_in_place():
    bpy, scene = _modern_bpy()
    tree = bpy.data.node_groups.new("Shared", "CompositorNodeTree")
    tree.users = 2
    node = tree.nodes.new("CompositorNodeRLayers")
    scene.compositing_node_group = tree
    ref = {"kind": "compositor"}
    sockets = load_and_call("blender-shader-nodes/scripts/list_node_sockets.py", bpy, node_tree_ref=ref, node_name=node.name)
    assert sockets["success"], sockets
    deleted = load_and_call("blender-shader-nodes/scripts/delete_node.py", bpy, node_tree_ref=ref, node_name=node.name)
    assert not deleted["success"], deleted

    result = _call("clear_compositor_tree", bpy)

    assert result["success"], result
    assert scene.compositing_node_group is not tree
    assert len(tree.nodes) == 1
    assert len(scene.compositing_node_group.nodes) == 0

    local = scene.compositing_node_group
    local.users = 0
    result = _call("clear_compositor_tree", bpy)
    assert result["success"], result
    assert local.use_fake_user


def _mix_socket(node, name, identifier, unavailable, value=0.0):
    socket = FakeSocket(name, value)
    socket.identifier = identifier
    socket.is_unavailable = unavailable
    socket._node = node
    return socket


def _with_color_mix_sockets(tree):
    """Make new ShaderNodeMix nodes carry Blender's full socket set in RGBA mode."""
    new_node = tree.nodes.new

    def new(type):  # noqa: A002
        node = new_node(type)
        if type == "ShaderNodeMix":
            inputs = [("Factor", "Factor_Float", False), ("Factor", "Factor_Vector", True)]
            for data_type, active in (("Float", False), ("Vector", False), ("Color", True), ("Rotation", False)):
                inputs += [("A", f"A_{data_type}", not active), ("B", f"B_{data_type}", not active)]
            node.inputs = FakeSocketCollection(_mix_socket(node, *entry) for entry in inputs)
            node.outputs = FakeSocketCollection(
                _mix_socket(node, "Result", f"Result_{data_type}", data_type != "Color")
                for data_type in ("Float", "Vector", "Color", "Rotation")
            )
        return node

    tree.nodes.new = new


def test_current_color_mix_lists_and_accepts_only_available_sockets():
    bpy, scene = _modern_bpy()
    assert _call("setup_compositor_tree", bpy)["success"]
    tree = scene.compositing_node_group
    _with_color_mix_sockets(tree)
    assert _call("create_compositor_node", bpy, node_type="blur", name="Blur")["success"]

    created = _call("create_compositor_node", bpy, node_type="mix color", name="Mix")

    assert created["success"], created
    node = created["context"]["node"]
    assert [item["identifier"] for item in node["inputs"]] == ["Factor_Float", "A_Color", "B_Color"]
    assert [item["identifier"] for item in node["outputs"]] == ["Result_Color"]
    listed = _call("get_compositor_node_value", bpy, node_name="Mix")
    assert [item["identifier"] for item in listed["context"]["inputs"]] == ["Factor_Float", "A_Color", "B_Color"]
    generic = load_and_call(
        "blender-shader-nodes/scripts/list_node_sockets.py", bpy, node_tree_ref={"kind": "compositor"}, node_name="Mix"
    )
    flagged = {item["identifier"]: item["is_unavailable"] for item in generic["context"]["inputs"]}
    assert flagged["A_Float"] is True and flagged["A_Color"] is False

    links_before = len(tree.links)
    ref = {"kind": "compositor"}
    for script, kwargs in (
        ("connect_compositor_nodes", {"from_node": "Blur", "from_socket": "Image", "to_node": "Mix", "to_socket": "A_Float"}),
        ("connect_compositor_nodes", {"from_node": "Mix", "from_socket": "Result_Float", "to_node": "Blur", "to_socket": "Image"}),
        ("set_compositor_node_value", {"node_name": "Mix", "socket": "Factor_Vector", "value": [1.0, 1.0, 1.0]}),
    ):
        rejected = _call(script, bpy, **kwargs)
        assert not rejected["success"], rejected
        assert "unavailable" in rejected["message"].lower(), rejected
    for script, kwargs in (
        ("connect_nodes", {"node_tree_ref": ref, "from_node": "Blur", "from_socket": "Image", "to_node": "Mix", "to_socket": "A_Float"}),
        ("set_node_input", {"node_tree_ref": ref, "node_name": "Mix", "socket": "A_Float", "value": 1.0}),
    ):
        rejected = load_and_call(f"blender-shader-nodes/scripts/{script}.py", bpy, **kwargs)
        assert not rejected["success"], rejected
        assert "unavailable" in rejected["message"].lower(), rejected
    assert len(tree.links) == links_before

    linked = _call(
        "connect_compositor_nodes", bpy, from_node="Blur", from_socket="Image", to_node="Mix", to_socket="A_Color"
    )
    assert linked["success"], linked
    assert linked["context"]["link"]["to_socket_identifier"] == "A_Color"
    by_name = _call("connect_compositor_nodes", bpy, from_node="Mix", from_socket="Result", to_node="Blur", to_socket="Image")
    assert by_name["context"]["link"]["from_socket_identifier"] == "Result_Color"
    factor = _call("set_compositor_node_value", bpy, node_name="Mix", socket="Factor", value=0.25)
    assert factor["success"], factor
    assert tree.nodes.get("Mix").inputs.get("Factor_Float").default_value == 0.25


def test_current_empty_template_enables_a_shared_group_without_editing_it():
    bpy, scene = _modern_bpy()
    tree = bpy.data.node_groups.new("Shared", "CompositorNodeTree")
    tree.users = 2
    scene.compositing_node_group = tree

    result = _call("setup_compositor_tree", bpy, template="empty")

    assert result["success"], result
    assert scene.compositing_node_group is tree
    assert scene.render.use_compositing
    assert len(tree.nodes) == 0 and len(tree.links) == 0 and tree.interface.items_tree == []


def test_current_in_place_writes_reject_shared_and_linked_groups():
    for owner in ("users", "library"):
        bpy, scene = _modern_bpy()
        tree = bpy.data.node_groups.new("Shared", "CompositorNodeTree")
        blur = tree.nodes.new("CompositorNodeBlur")
        viewer = tree.nodes.new("CompositorNodeViewer")
        scene.compositing_node_group = tree
        scene.render.use_compositing = True
        if owner == "users":
            tree.users = 2
        else:
            tree.library = SimpleNamespace(filepath="//shared.blend")
        snapshot = (list(tree.nodes), list(tree.links), list(tree.interface.items_tree), blur.inputs.get("Size X").default_value)

        for script, kwargs in (
            ("setup_compositor_tree", {}),
            ("create_compositor_node", {"node_type": "blur"}),
            ("delete_compositor_node", {"node_name": blur.name}),
            ("connect_compositor_nodes", {"from_node": blur.name, "from_socket": "Image", "to_node": viewer.name, "to_socket": "Image"}),
            ("set_compositor_node_value", {"node_name": blur.name, "socket": "Size X", "value": 4.0}),
        ):
            result = _call(script, bpy, **kwargs)
            assert not result["success"], (owner, script, result)
            expected = "multiple users" if owner == "users" else "linked/override"
            assert expected in str(result).lower(), (owner, script, result)

        assert scene.compositing_node_group is tree
        assert (list(tree.nodes), list(tree.links), list(tree.interface.items_tree), blur.inputs.get("Size X").default_value) == snapshot
