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
