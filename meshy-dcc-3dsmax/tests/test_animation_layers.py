"""Every animation of an FBX arrives in 3ds Max as a layer of its own, and nothing else changes."""

from __future__ import annotations

import contextlib
import os
import struct
import sys
import types
from pathlib import Path

import pytest
import yaml
from fake_max_layers import BASE, LayerMax, read_models
from meshy_dcc_core.fbx_takes import FbxParseError, list_takes, split_takes
from test_fbx_upright import SCRIPT, SKILLS, STATIC, STEP, STILL, WAVE, Model, _write_fbx

from meshy_dcc_3dsmax import _animation_layers, _executor
from meshy_dcc_3dsmax._animation_layers import LayeredRig, LayerError, animation_copy, free_layer_name
from meshy_dcc_3dsmax._scene_import_capability import SCENE_IMPORT_CAPABILITY

SWITCH = str(SKILLS / "3dsmax-animation" / "action_switch_animation.py")
SPIN = [(0, (0, 0, 0)), (40, (0, 170, 0))]
NAMES = ["Run", "Walk", "奔跑 (1)/2"]


def rig(takes=(WAVE, STEP, SPIN), top=None, skinned=True, still_spine=False):
    spine = [[(0, (3, 0, 0)), (9, (3, 0, 0))]] * len(takes) if still_spine else list(takes[::-1])
    return [
        Model("Armature", kind="Null", t=(0, 0.5, 0), r=(-90, 0, 0), s=(100, 100, 100), takes=[top] * len(takes) if top else ()),
        Model("Body", kind="Mesh", r=(-90, 0, 0), s=(100, 100, 100), skinned=skinned),
        Model("Hips", "Armature", t=(0, 0, 1), r=(90, 0, 0), pre=(0, 0, 10), takes=list(takes)),
        Model("Spine", "Hips", t=(0, 0.1, 0), takes=spine),
        Model("Head", "Spine", t=(0, 0.2, 0), r=(0, 0, 12)),
    ]


@pytest.fixture
def make_host(monkeypatch, tmp_path):
    def make():
        runtime = LayerMax()
        runtime.images = str(tmp_path / "images")

        def context(name, attribute=None):
            @contextlib.contextmanager
            def enter(value, *_label):
                old = runtime.contexts.get(name)
                runtime.contexts[name] = value
                if attribute:
                    setattr(runtime, attribute, value)
                yield
                runtime.contexts[name] = old
                if attribute:
                    setattr(runtime, attribute, old or 0)

            return enter

        pymxs = types.SimpleNamespace(
            runtime=runtime, attime=context("attime", "now"), animate=context("animate"), undo=context("undo")
        )
        monkeypatch.setitem(sys.modules, "pymxs", pymxs)
        return runtime

    return make


@pytest.fixture
def host(make_host):
    return make_host()


@pytest.fixture(autouse=True)
def temporary_files(monkeypatch, tmp_path):
    """Whatever a test does, no temporary file may stay behind."""
    folder = tmp_path / "temp"
    folder.mkdir()
    monkeypatch.setattr("tempfile.tempdir", str(folder))
    yield folder
    assert list(folder.iterdir()) == []


@pytest.fixture
def send(tmp_path):
    def run(host, models=None, names=NAMES, extra=None, file=None, **request):
        models = models or rig()
        host.known = {"models": models}
        path = _write_fbx(tmp_path / "model.fbx", models, takes=len(names), names=names, fps=30, **(file or {}))
        if extra is None:
            extra = {"animation": True, "skeletal": True, "animation_names": list(names)}
        descriptor = {"asset_id": "Golem", "variants": [{"local_path": path, "format": "fbx"}], "extra": request.pop("more", {})}
        return _executor.run_skill_script(SCRIPT, {"descriptor": descriptor, "extra": extra, **request})

    return run


def switch(**params):
    return _executor.run_skill_script(SWITCH, params)


def ours(host, start=1):
    return {node.name: node for node in host.objects[start:]}


def poses(nodes, frames=(0, 4, 10, 33)):
    return {name: [node.world(frame) for frame in frames] for name, node in nodes.items()}


def close(got, wanted):
    assert set(got) == set(wanted)
    for name in wanted:
        for a, b in zip(got[name], wanted[name]):
            for row, expected in zip(a, b):
                assert row == pytest.approx(expected, abs=2e-3), name


@pytest.fixture
def alone(make_host, send):
    """What each animation looks like when 3ds Max imports a file with only that one."""

    def look(models=None, names=NAMES, frames=(0, 4, 10, 33), **request):
        looks = []
        for number, name in enumerate(names):
            single = []
            for model in models or rig():
                model = types.SimpleNamespace(**vars(model))
                model.takes = [model.takes[number]] if model.takes else ()
                single.append(model)
            other = make_host()
            result = send(other, single, [name], **request)
            assert result["success"] and "enableLayers" not in other.calls
            looks.append(poses(ours(other), frames))
        return looks

    return look


# ── one layer for each animation ───────────────────────────────────────────


@pytest.mark.parametrize("top", [None, STILL, [(0, (-90, 0, 0)), (20, (-90, 0, 50))]], ids=["still", "held", "moving"])
def test_each_animation_plays_like_a_file_that_holds_only_it(make_host, alone, send, top):
    models = rig(top=top)
    wanted = alone(models)
    host = make_host()

    result = send(host, models)

    assert result["success"], result
    extra = result["data"]["extra"]
    assert extra["imported_animations"] == NAMES
    assert extra["imported_animation_count"] == extra["expected_animation_count"] == 3
    assert result["data"]["warnings"] == []
    model = ours(host)
    assert list(model) == ["Armature", "Body", "Hips", "Spine", "Head"]
    assert sorted(result["data"]["imported_nodes"]) == sorted(model)
    # The first one is on after the import, and new keys go into it.
    close(poses(model), wanted[0])
    layers = [entry["layer"] for entry in extra["animation_layers"]]
    assert {host.AnimLayerManager.active[node.handle] for name, node in model.items() if name != "Body"} == {layers[0]}
    for number in (2, 0, 1):
        assert switch(animation=NAMES[number], handle=model["Head"].handle)["success"]
        close(poses(model), wanted[number])


def test_every_bone_has_every_layer_once_and_an_empty_base(host, send):
    send(host)

    for name, node in ours(host).items():
        if name == "Body":
            assert node.layers is None
            continue
        for track in node.layers:
            assert [layer for layer, _ in track] == [BASE, "Run", "Walk_2", "奔跑 (1)/2"]
            assert track[0][1] is None and all(controller for _, controller in track[1:])


def test_the_meshes_are_left_out_of_the_temporary_files(host, send):
    send(host)

    assert [names for _path, names, _params in host.imported] == [
        ["Armature", "Body", "Head", "Hips", "Spine"],
        *[["Armature", "Head", "Hips", "Spine"]] * 3,
    ]


def test_a_mesh_that_moves_by_itself_keeps_moving(make_host, alone, send):
    models = rig(skinned=False)
    models[1].takes = [WAVE, STEP, SPIN]
    wanted = alone(models)
    host = make_host()

    result = send(host, models)

    assert result["success"] and result["data"]["warnings"] == []
    for number, name in enumerate(NAMES):
        assert switch(animation=name, node_name="Head")["success"]
        close(poses(ours(host)), wanted[number])


def test_a_bone_without_curves_stays_where_the_file_has_it(make_host, alone, send):
    models = rig(still_spine=True)
    wanted = alone(models)
    host = make_host()
    send(host, models)

    for number, name in enumerate(NAMES):
        switch(animation=name, node_name="Head")
        close(poses(ours(host)), wanted[number])


def test_a_skinned_mesh_that_carries_the_skeleton_keeps_carrying_it(make_host, alone, send):
    models = [
        Model("Armature", kind="Null", r=(-90, 0, 0)),
        Model("Body", "Armature", kind="Mesh", t=(0, 1, 0), skinned=True, takes=[WAVE, STEP, SPIN]),
        Model("Hips", "Body", t=(0, 0, 1), takes=[STEP, SPIN, WAVE]),
        Model("Head", "Hips", t=(0, 0.2, 0)),
    ]
    wanted = alone(models)
    host = make_host()

    result = send(host, models)

    assert result["data"]["extra"]["imported_animations"] == NAMES
    assert "animation_problems" not in result["data"]["extra"]
    for number, name in enumerate(NAMES):
        assert switch(animation=name, node_name="Head")["success"]
        close(poses(ours(host)), wanted[number])


#: Moves only around frame 10, and none of the usual frames is near.
BRIEF = [(0, (0, 0, 0)), (9, (0, 0, 0)), (10, (0, 40, 0)), (11, (0, 0, 0)), (40, (0, 0, 0))]
#: Moves only between two keys, and is back after a whole turn.
TURN = [(0, (0, 0, 0)), (9, (0, 0, 0)), (12, (0, 360, 0)), (40, (0, 360, 0))]


def one_moving_bone(*takes):
    return [Model("Armature", kind="Null", r=(-90, 0, 0)), Model("Hips", "Armature", takes=list(takes))]


@pytest.mark.parametrize("take", [BRIEF, TURN], ids=["brief", "whole-turn"])
@pytest.mark.parametrize("count", [1, 2])
def test_a_short_movement_is_not_taken_for_none(host, send, take, count):
    result = send(host, one_moving_bone(*[take] * count), ["Blink", "Nod"][:count])

    assert result["data"]["extra"]["imported_animations"] == ["Blink", "Nod"][:count]
    assert result["data"]["warnings"] == []


def test_a_short_movement_that_does_not_reach_the_layer_is_noticed(host, send):
    write = host._write

    def still(nodes, sources, index):
        for source in sources:
            source.model = types.SimpleNamespace(**{**vars(source.model), "takes": ()})
        write(nodes, sources, index)

    host._write = still

    result = send(host, one_moving_bone(BRIEF, BRIEF), ["Blink", "Nod"])

    assert result["data"]["extra"]["imported_animations"] == []


def test_an_animation_that_also_changes_a_face_says_what_is_left_out(host, send):
    models = rig()
    models[1].morph = [(0, 100), (30, 30), (0, 0)]

    result = send(host, models)

    assert result["data"]["extra"]["imported_animations"] == NAMES
    ((code, message),) = [(w["code"], w["message"]) for w in result["data"]["warnings"]]
    assert code == "animation_stripped"
    assert message.startswith("1 of 3 animations") and "morph targets" in message


def test_an_animation_that_only_changes_a_face_is_missing(host, send):
    models = rig((WAVE, STILL, STEP))
    models[1].morph = [(0, 0), (0, 100), (0, 0)]

    result = send(host, models)

    assert result["data"]["extra"]["imported_animations"] == [NAMES[0], NAMES[2]]
    assert result["data"]["extra"]["animation_problems"] == ["the animation moves no nodes, and a layer holds nothing else"]
    assert [w["code"] for w in result["data"]["warnings"]] == ["missing_animations"]


def test_one_animation_that_only_changes_a_face_is_not_missing(host, send):
    models = rig([STILL])
    models[1].morph = [(0, 100)]

    result = send(host, models, ["Smile"])

    assert result["data"]["extra"]["imported_animations"] == ["Smile"]
    assert result["data"]["warnings"] == []


@pytest.mark.parametrize("ranges_in", ["AnimationStack", "Takes"])
def test_a_late_animation_starts_at_frame_0_wherever_the_file_says_so(make_host, alone, send, ranges_in):
    late = [[(frame + 15, angles) for frame, angles in take] for take in (WAVE, STEP)]
    wanted = alone(one_moving_bone(WAVE, STEP), ["Run", "Walk"])
    host = make_host()

    result = send(host, one_moving_bone(*late), ["Run", "Walk"], file={"ranges_in": ranges_in})

    assert result["data"]["extra"]["imported_animations"] == ["Run", "Walk"]
    for number, name in enumerate(["Run", "Walk"]):
        assert switch(animation=name)["success"]
        close(poses(ours(host)), wanted[number])


@pytest.mark.parametrize(
    "file",
    [{"version": 8000}, {"clock": 0}, {"clock": 127}, {"version": 8000, "clock": 127}],
    ids=["fbx-8", "new-clock", "old-clock", "fbx-8-old-clock"],
)
@pytest.mark.parametrize("count", [1, 2])
def test_a_short_movement_is_found_in_either_unit_of_time(host, send, file, count):
    late = [(frame + 15, angles) for frame, angles in BRIEF]

    result = send(host, one_moving_bone(*[late] * count), ["Blink", "Nod"][:count], file=file)

    assert result["data"]["extra"]["imported_animations"] == ["Blink", "Nod"][:count]
    assert result["data"]["warnings"] == []


# ── when 3ds Max behaves otherwise ─────────────────────────────────────────


def test_a_layer_that_reaches_only_the_nodes_it_was_added_to_is_added_to_the_rest(host, send):
    def only_these(manager, name, nodes):
        for node in nodes:
            manager.give(node, name)
        return True

    host.AnimLayerManager.weird = only_these

    result = send(host)

    assert result["data"]["extra"]["imported_animations"] == NAMES
    for name, node in ours(host).items():
        assert name == "Body" or [layer for layer, _ in node.layers[2]] == [BASE, "Run", "Walk_2", "奔跑 (1)/2"]


def test_a_layer_that_came_more_than_once_is_added_again(host, send):
    tries = []

    def twice_at_first(manager, name, nodes):
        tries.append(name)
        if tries.count(name) == 1:
            for node in manager.runtime.objects[1:]:
                for _copy in range(2 if node.layers else 0):
                    manager.give(node, name)
            return True
        return False

    host.AnimLayerManager.weird = twice_at_first

    result = send(host)

    assert result["data"]["extra"]["imported_animations"] == NAMES
    assert [layer for layer, _ in ours(host)["Head"].layers[0]] == [BASE, "Run", "Walk_2", "奔跑 (1)/2"]


def test_an_animation_whose_layer_cannot_be_added_is_reported_as_missing(host, send):
    def never_right(manager, name, nodes):
        if name != "Walk_2":
            return False
        manager.give(nodes[0], name)
        manager.give(nodes[0], name)
        return True

    host.AnimLayerManager.weird = never_right

    result = send(host)

    assert result["success"]
    assert result["data"]["extra"]["imported_animations"] == ["Run", "奔跑 (1)/2"]
    assert result["data"]["extra"]["animation_problems"] == ["3ds Max did not add the animation layer once to every bone"]
    assert [(w["code"], w["message"]) for w in result["data"]["warnings"]] == [
        ("missing_animations", "2 of 3 animations were imported")
    ]
    assert host.AnimLayerManager.names() == [BASE, "Walk", "Off", "Run", "奔跑 (1)/2"]


def test_without_any_layer_the_model_comes_alone_and_everything_is_missing(host, send):
    host.AnimLayerManager.weird = lambda *_: True  # addLayer does nothing.

    result = send(host)

    assert result["success"]
    assert result["data"]["extra"]["imported_animations"] == []
    assert [w["code"] for w in result["data"]["warnings"]] == ["missing_animations"]
    assert len(ours(host)) == 5
    assert all(node.layers is None for node in ours(host).values())
    assert host.AnimLayerManager.names() == [BASE, "Walk", "Off"]


def test_an_animation_that_3ds_max_leaves_out_is_missing_not_a_still_layer(host, send):
    host.quietly_static = lambda path: len(host.imported) > 3 and "take_003" in path

    result = send(host)

    assert result["data"]["extra"]["imported_animations"] == ["Run", "Walk"]
    assert result["data"]["extra"]["animation_problems"] == ["the bones of the animation are not where the file has them"]


def test_a_take_that_begins_at_rest_and_never_moves_is_missing_too(host, send):
    models = [
        Model("Armature", kind="Null", r=(-90, 0, 0)),
        Model("Hips", "Armature", takes=[[(0, (0, 0, 0)), (9, (30, 0, 0))], [(0, (0, 0, 0)), (9, (0, 50, 0))]]),
    ]
    host.quietly_static = lambda path: "take_002" in path

    result = send(host, models, ["Run", "Walk"])

    assert result["data"]["extra"]["imported_animations"] == ["Run"]
    assert result["data"]["extra"]["animation_problems"] == ["3ds Max imported the skeleton without its animation"]


def test_bones_that_do_not_follow_their_layer_are_noticed(host, send):
    write = host._write
    host._write = lambda nodes, sources, index: write(nodes, sources, index) if index != 3 else None

    result = send(host)

    # The next animation gets the same index once the layer is gone, so only the first arrives.
    assert result["data"]["extra"]["imported_animations"] == ["Run"]
    assert result["data"]["extra"]["animation_problems"] == ["the bones do not follow the animation in the new layer"]
    assert host.AnimLayerManager.names() == [BASE, "Walk", "Off", "Run"]


def test_a_bones_only_copy_that_does_not_work_is_replaced_by_the_whole_take(host, send):
    host.quietly_static = lambda path: path.endswith(".bones.fbx")

    result = send(host)

    assert "animation_problems" not in result["data"]["extra"]
    assert result["data"]["extra"]["imported_animations"] == NAMES
    assert result["data"]["warnings"] == []
    assert host.sceneMaterials == ["the user's", ours(host)["Body"].material]


# ── names ──────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("wanted", "taken", "name"),
    [
        ("Run", [], "Run"),
        ("Run", ["Run"], "Run_2"),
        ("Run", ["run", "RUN_2"], "Run_3"),
        ("", [], "Action"),
        (" \t\n", ["Action"], "Action_2"),
        ("Base Layer", [], "Base Layer_2"),
        ("a\nb\u2028c", [], "a b c"),
        ("跑步 100% \"x\" \\n", [], "跑步 100% \"x\" \\n"),
        ("x" * 300, [], "x" * 64),
        ("x" * 300, ["x" * 64], "x" * 62 + "_2"),
    ],
)
def test_a_layer_gets_the_animations_name_as_far_as_it_is_free(wanted, taken, name):
    assert free_layer_name(wanted, taken) == name


@pytest.mark.parametrize("names", [["", "x" * 300, "Walk"], ["Walk", "x" * 300, ""]], ids=["first", "last"])
def test_odd_names_come_back_as_the_file_has_them(host, send, names):
    result = send(host, names=names)

    assert result["data"]["extra"]["imported_animations"] == names
    assert result["data"]["warnings"] == []
    layers = {"": "Action", "Walk": "Walk_2"}
    assert host.AnimLayerManager.names()[3:] == [layers.get(name, name[:64]) for name in names]


def test_switching_reads_the_names_of_the_layers_once(host, send):
    # Reading them takes 0.7 seconds with 30 animations; once for each of those made a switch take 20.
    send(host, rig([WAVE, STEP, SPIN] * 4), ["Take {}".format(number) for number in range(12)])
    host.calls.clear()

    assert switch(animation="Take 7")["success"]

    assert host.calls.count("names") + host.calls.count("find") + host.calls.count("playing") == 3


def test_a_switch_that_the_bones_do_not_follow_is_an_error(host, send):
    send(host)
    bones, manager = [node for node in host.objects[1:] if node.layers], host.AnimLayerManager
    assert switch(animation="Walk_2")["success"]
    manager.deleteLayerNodes(manager.names().index("Run") + 1, bones)
    before = dict(manager.muted), dict(manager.active), host.animationRange.end

    result = switch(animation="奔跑 (1)/2")

    assert not result["success"]
    # What played before still does.
    assert (dict(manager.muted), dict(manager.active), host.animationRange.end) == before
    assert result["error"] == "animation_switch_failed"
    assert "some bones do not follow" in result["message"] and "Ctrl+Z" in result["message"] and "奔跑" not in str(result.get("message"))


@pytest.mark.parametrize("how", ["ignored", "raised"])
def test_a_switch_that_goes_wrong_halfway_is_taken_back(host, send, monkeypatch, how):
    send(host)
    manager = host.AnimLayerManager
    before = dict(manager.muted), dict(manager.active)
    if how == "ignored":
        monkeypatch.setattr(host, "_playing", lambda *_args: 0)
    else:
        activate, tries = manager.setLayerActiveNodes, []

        def fail_once(*args):
            tries.append(1)
            if len(tries) == 1:
                raise RuntimeError("no")
            activate(*args)

        monkeypatch.setattr(manager, "setLayerActiveNodes", fail_once)

    assert switch(animation="Walk")["status"] == "error"

    assert (dict(manager.muted), dict(manager.active)) == before


def test_only_layers_that_have_to_change_are_switched(host, send):
    manager, writes = host.AnimLayerManager, []
    mute = manager.setLayerMute
    manager.setLayerMute = lambda index, muted: writes.append((index, manager.getLayerMute(index), muted)) or mute(index, muted)
    names = ["Take {}".format(number) for number in range(12)]

    result = send(host, rig([WAVE, STEP, SPIN] * 4), names)
    imported, writes[:] = list(writes), []

    assert result["data"]["extra"]["imported_animations"] == names
    assert all(before != after for _index, before, after in imported) and len(imported) <= 2 * len(names)
    assert switch(animation="Take 7")["success"]
    assert [muted for _index, _before, muted in writes] == [True, False]


def test_animations_of_one_name_count_one_by_one(host, send, monkeypatch):
    models, names = rig([WAVE, STEP, SPIN]), ["Run", "Run", "Jump"]

    result = send(host, models, names)

    extra = result["data"]["extra"]
    assert result["data"]["warnings"] == []
    assert host.AnimLayerManager.names()[3:] == ["Run", "Run_2", "Jump"]
    assert extra["imported_animations"] == names
    assert extra["imported_animation_count"] == extra["expected_animation_count"] == 3

    add, calls = LayeredRig.add, []

    def second_fails(rig, *args, **kwargs):
        calls.append(1)
        if len(calls) in (2, 3):  # The second animation, which is tried twice.
            raise LayerError("no")
        return add(rig, *args, **kwargs)

    monkeypatch.setattr(LayeredRig, "add", second_fails)
    result = send(host, models, names)

    assert result["data"]["extra"]["imported_animations"] == ["Run", "Jump"]
    assert result["data"]["extra"]["imported_animation_count"] == 2
    assert [entry["message"] for entry in result["data"]["warnings"]] == ["2 of 3 animations were imported"]


def test_a_file_is_read_once_for_each_time_it_is_imported(host, send, monkeypatch):
    from meshy_dcc_3dsmax import _fbx_upright

    reads, read = [], _fbx_upright._read_scene
    monkeypatch.setattr(_fbx_upright, "_read_scene", lambda *args: reads.append(1) or read(*args))

    send(host)

    assert len(reads) == 1 + len(NAMES)


# ── the user's things ──────────────────────────────────────────────────────


def test_what_the_user_had_stays_as_it_was(host, send):
    before = host.state()

    send(host)

    after = host.state()
    for key in before:
        if key in ("nodes", "layers", "materials"):
            assert after[key][: len(before[key])] == before[key]
        elif key == "muted":
            assert {name: after[key][name] for name in before[key]} == before[key]
        else:
            assert after[key] == before[key], key
    assert True not in [contexts.get("animate") for _name, contexts in host.writes]


def test_the_same_model_twice_plays_on_its_own(make_host, alone, send):
    wanted = alone()
    host = make_host()
    assert send(host)["data"]["extra"]["imported_animations"] == NAMES
    first = ours(host)

    result = send(host)

    assert result["data"]["extra"]["imported_animations"] == NAMES
    second = ours(host, 6)
    close(poses(first), wanted[0])
    assert switch(animation=NAMES[2], handle=second["Hips"].handle)["success"]
    close(poses(first), wanted[0])
    close(poses(second), wanted[2])
    assert switch(animation="Walk_2")["success"]  # The layer name says which model.
    close(poses(first), wanted[1])
    close(poses(second), wanted[2])


@pytest.mark.parametrize("mode", ["off", "source", "union"])
def test_the_timeline_follows_the_same_rule_as_for_one_animation(make_host, tmp_path, mode):
    scene = make_host()
    old = (scene.frameRate, scene.animationRange.start, scene.animationRange.end)
    # The file says one second. The longest of the animations takes 40 frames at 30 fps, or 32 at 24.
    wanted = {"off": [old, old], "source": [(24, 0, 24), (24, 0, 32)], "union": [(24, min(old[1], 0), max(old[2], 24)), (24, min(old[1], 0), max(old[2], 32))]}
    ranges = []
    for count in (1, 3):
        host = make_host()
        models = rig((WAVE, STEP, SPIN)[:count])
        host.known = {"models": models}
        path = _write_fbx(tmp_path / "model.fbx", models, takes=count, names=NAMES[:count], fps=24)
        request = {"descriptor": {"asset_id": "Golem", "variants": [{"local_path": path}]}, "extra": {"animation": True, "timeline_mode": mode}}
        result = _executor.run_skill_script(SCRIPT, request)
        assert result["success"]
        ranges.append((host.frameRate, host.animationRange.start, host.animationRange.end))
        assert not [w for w in result["data"]["warnings"] if "not imported" in w["message"]]
    assert ranges == wanted[mode]


@pytest.mark.parametrize(("mode", "wanted"), [("source", (0, 10)), ("union", (-5, 12))])
def test_the_timeline_shows_animations_that_the_file_has_later(host, send, mode, wanted):
    host.animationRange = host.Interval(-5, 12)
    late = [(frame + 15, angles) for frame, angles in WAVE]

    result = send(host, one_moving_bone(late, late), ["Run", "Walk"], extra={"animation": True, "timeline_mode": mode})

    assert result["data"]["warnings"] == []
    assert (host.animationRange.start, host.animationRange.end) == wanted


def test_a_placement_moves_the_model_in_every_animation(make_host, alone, send):
    wanted = alone()
    host = make_host()

    result = send(host, placement={"translate": [10, 20, 30]})

    assert result["success"]
    model = ours(host)
    for number, name in enumerate(NAMES):
        switch(animation=name, node_name="Head")
        assert model["Armature"].world(7)[3] == pytest.approx((10, 20, 30))
        close({"Hips": [model["Hips"].world(4)[:3]]}, {"Hips": [wanted[number]["Hips"][1][:3]]})


# ── everything else imports as before ──────────────────────────────────────


@pytest.mark.parametrize(
    ("models", "names", "extra", "arrived"),
    [
        (rig([WAVE]), ["Run"], {"animation": True, "animation_names": ["Run"]}, ["Run"]),
        (rig(), NAMES, {"animation": False, "skeletal": True}, []),
        (rig(), NAMES, {}, None),
        (rig(), NAMES, {"include_animation": True}, None),
        (STATIC, [], {"animation": False}, []),
        (STATIC, [], {"animation": True, "animation_names": []}, []),
    ],
    ids=["one", "rig-only", "old", "old-with-animation", "static", "static-asked"],
)
def test_other_imports_get_no_layers(host, send, models, names, extra, arrived):
    result = send(host, models, names, extra)

    assert result["success"]
    left_out = [w for w in result["data"]["warnings"] if "include_animation=false" in w["message"]]
    assert result["data"]["warnings"] == left_out and bool(left_out) == (extra.get("skeletal") is True)
    assert result["data"]["extra"].get("imported_animations") == arrived
    assert not {"enableLayers", "addLayer", "setLayerMute"} & set(host.calls)
    assert len(host.imported) == 1
    assert "animation_layers" not in result["data"]["extra"]
    assert host.AnimLayerManager.names() == [BASE, "Walk", "Off"]


def test_animation_without_names_still_brings_all_of_them(host, send):
    result = send(host, extra={"animation": True})

    assert result["data"]["extra"]["imported_animations"] == NAMES


@pytest.mark.parametrize("names", ["Run", [1, 2], {"a": 1}, None])
def test_names_that_are_no_list_of_names_count_as_not_given(host, send, names):
    result = send(host, extra={"animation": True, "animation_names": names})

    assert result["data"]["extra"]["imported_animations"] == NAMES
    assert result["data"]["warnings"] == []


def test_one_animation_that_3ds_max_leaves_out_is_reported(host, send):
    host.quietly_static = lambda _path: True

    result = send(host, rig([WAVE]), ["Run"])

    assert result["success"]
    assert result["data"]["extra"]["imported_animations"] == []
    assert "missing_animations" in [w["code"] for w in result["data"]["warnings"]]


def test_merging_cannot_bring_all_of_them_and_says_so(host, send):
    result = send(host, extra={"animation": True, "animation_names": NAMES, "fbx_mode": "merge"})

    assert result["data"]["extra"]["imported_animations"] == NAMES[-1:]
    assert [w["message"] for w in result["data"]["warnings"] if w["code"] == "missing_animations"] == ["1 of 3 animations were imported"]


# ── failures ───────────────────────────────────────────────────────────────


@pytest.mark.parametrize("part", range(6))
def test_whatever_call_fails_the_import_works_or_leaves_no_trace(make_host, send, tmp_path, caplog, part):
    texture = tmp_path / "skin.png"
    texture.write_bytes(b"png")
    models = rig((WAVE, STEP))
    names = ["Run", "Walk"]
    request = dict(target_collection="Heroes", more={"textures": {"base_color": str(texture)}})
    host = make_host()
    host.PhysicalMaterial = host.BitmapTexture = lambda **_: types.SimpleNamespace(filename="")
    assert send(host, models, names, **request)["success"]
    total = len(host.calls)
    assert total > 60
    outcomes = set()
    for number in range(1 + part, total + 1, 6):
        images = tmp_path / "images"
        if images.exists():
            for file in sorted(images.rglob("*"), reverse=True):
                file.rmdir() if file.is_dir() else file.unlink()
            images.rmdir()
        host = make_host()
        host.PhysicalMaterial = host.BitmapTexture = lambda **_: types.SimpleNamespace(filename="")
        before = host.state()
        host.fail_at = number

        result = send(host, models, names, **request)

        where = "call {}: {}".format(number, host.calls[number - 1])
        assert "Walk" not in str(result.get("message")) + str(result["data"]["warnings"]), where
        after = host.state()
        if result["success"]:
            arrived = result["data"]["extra"]["imported_animations"]
            missing = [w for w in result["data"]["warnings"] if w["code"] == "missing_animations"]
            assert bool(missing) == (len(arrived) < 2), where
            assert after["nodes"] == ["user_box", *(model.name for model in models)], where
            assert after["layers"][:3] == before["layers"] and len(after["layers"]) == 3 + len(arrived), where
        else:
            assert after == before, where
            assert not (images / "Golem").exists(), where
        for key in ("box", "box_layers", "active", "selection", "automatic", "time"):
            if key == "selection" and host.calls[number - 1] == "select":
                continue  # It was the selection that could not be put back.
            assert after[key] == before[key], where + " " + key
        outcomes.add(result["success"])
    assert outcomes == {True, False}
    assert "Walk" not in caplog.text


@pytest.mark.parametrize("name", ["Secret " * 20, "Top\nsecret  name", "Secret"])
def test_an_error_never_says_what_the_animation_or_its_layer_is_called(host, send, caplog, name):
    models = rig((WAVE, STEP))
    send(host, models, [name, "Walk"])  # So that the next layer gets a number at its end.

    def broken(_node, _key, value):
        raise RuntimeError("-- Runtime error: {} {}".format(name, host.AnimLayerManager.names()))

    set_property, host.setUserProp = host.setUserProp, lambda *args: (broken if "animations" in args[1] else set_property)(*args)

    result = send(host, models, [name, "Walk"])

    assert result["success"] is False and result["error"] == "import_failed"
    assert "RuntimeError" in result["data"]["error_message"]
    assert "ecret" not in str(result) + caplog.text


# ── the copies of the file ─────────────────────────────────────────────────


@pytest.mark.parametrize("bones_only", [True, False])
def test_a_take_that_starts_late_is_moved_to_the_start(tmp_path, bones_only):
    late = [(frame + 15, angles) for frame, angles in WAVE]
    path = _write_fbx(tmp_path / "model.fbx", rig((late, late)), takes=2, names=["Late", "Other"], fps=30)
    folder = tmp_path / "copies"
    folder.mkdir()
    with split_takes(path, folder, fill_takes=False) as copies:
        late_take, copy = next(copies)
        moved = animation_copy(copy, bones_only=bones_only, start=late_take.start)

        assert [frame for frame, _ in read_models(moved)[0]["Hips"]["keys"]] == [0, 10]
        assert read_models(moved)[0]["Hips"]["keys"][1][1] == pytest.approx(WAVE[1][1])
        (take,) = list_takes(moved)
        assert (take.name, take.start, take.stop) == ("Late", 0, pytest.approx(10 / 30))


def test_a_file_that_needs_no_change_is_not_copied(tmp_path):
    path = _write_fbx(tmp_path / "model.fbx", rig([WAVE]), takes=1, names=["Run"])

    assert animation_copy(path, bones_only=False, start=0) == path


@pytest.mark.parametrize("change", ["not-skinned", "carries-a-bone"])
def test_a_mesh_that_matters_to_the_movement_is_not_left_out(tmp_path, change):
    models = rig([WAVE], skinned=change != "not-skinned")
    if change == "carries-a-bone":
        models.append(Model("Hat", "Body"))
    path = _write_fbx(tmp_path / "model.fbx", models, takes=1, names=["Run"])

    assert animation_copy(path, bones_only=True, start=0) is None


SAMPLES = Path(os.environ.get("MESHY_FBX_SAMPLES", "/nonexistent"))


@pytest.mark.skipif(not SAMPLES.is_dir(), reason="MESHY_FBX_SAMPLES names no folder of FBX files")
def test_bones_only_copies_of_real_files_are_sound(tmp_path):
    for sample in SAMPLES.glob("*.fbx"):
        try:
            if not list_takes(sample):
                continue
        except FbxParseError:
            continue
        with split_takes(sample, tmp_path, fill_takes=False) as copies:
            for take, copy in copies:
                bones = animation_copy(copy, bones_only=True, start=take.start)
                if bones is None:
                    continue
                assert [t.name for t in list_takes(bones)] == [take.name]
                full, small = read_scene(copy), read_scene(bones)
                assert {name: full[name] for name in small} == small
                os.unlink(bones)


def read_scene(path):
    from meshy_dcc_3dsmax._fbx_upright import read_fbx_scene

    scene = read_fbx_scene(path)
    return {(m.name, m.parent): (m.kind, m.props, scene.poses[1].get(i)) for i, m in scene.models.items()}


# ── switching ──────────────────────────────────────────────────────────────


def test_switching_changes_the_layers_and_the_end_of_the_timeline(host, send):
    send(host)
    before = host.state()

    result = switch(animation="奔跑 (1)/2")

    assert result["success"], result
    assert [entry["active"] for entry in result["data"]["model"]["animations"]] == [False, False, True]
    assert (host.animationRange.start, host.animationRange.end) == (0, 40)
    after = host.state()
    assert after["box"] == before["box"] and after["active"] == before["active"]
    assert (after["muted"]["Walk"], after["muted"]["Off"], after["muted"][BASE]) == (False, True, False)


@pytest.mark.parametrize(("start", "wanted"), [(1001, 0), (5, 0), (0, 0), (-10, -10)])
def test_the_timeline_never_starts_after_the_animation(host, send, start, wanted):
    send(host)
    host.animationRange = host.Interval(start, 1100)

    switch(animation="Run")

    assert (host.animationRange.start, host.animationRange.end) == (wanted, 40)


def test_the_animations_can_be_listed_without_changing_anything(host, send):
    send(host)
    before = host.state()

    result = switch()

    (model,) = result["data"]["models"]
    assert model["node_name"] == "Armature"
    assert model["animations"][1] == {"animation": "Walk", "layer": "Walk_2", "end_frame": 20, "active": False}
    assert host.state() == before


def test_switching_says_what_it_needs_to_know(host, send):
    assert switch(animation="Run")["error"] == "animation_not_found"
    send(host)
    send(host)

    ambiguous = switch(animation="Run")

    assert ambiguous["success"] is False and len(ambiguous["data"]["models"]) == 2
    assert ambiguous["error"] == "ambiguous_animation"
    for failed in (switch(animation="Swim"), switch(animation="Run", node_name="user_box")):
        assert failed["success"] is False and failed["error"] == "animation_not_found"


def test_layers_the_user_added_or_deleted_are_left_alone(host, send):
    send(host)
    manager = host.AnimLayerManager
    bones = [node for name, node in ours(host).items() if name != "Body"]
    manager.addLayer("My fixes", bones[:1], True)
    manager.deleteLayer(manager.names().index("Run") + 1)

    result = switch(animation="Walk")

    assert result["success"], result
    assert [entry["layer"] for entry in result["data"]["model"]["animations"]] == ["Walk_2", "奔跑 (1)/2"]
    assert manager.muted.get("My fixes", False) is False


def test_a_model_loses_its_claim_on_a_layer_that_was_deleted(host, send):
    send(host)
    first = ours(host)
    manager = host.AnimLayerManager
    manager.deleteLayer(manager.names().index("Run") + 1)
    send(host)  # Its first layer gets the name that is free again.
    second = ours(host, 6)
    assert "Run" in [n for n, _ in second["Hips"].layers[0]]
    before = poses(second)

    result = switch(animation="Walk", handle=first["Head"].handle)

    assert result["success"], result
    assert [entry["layer"] for entry in result["data"]["model"]["animations"]] == ["Walk_2", "奔跑 (1)/2"]
    close(poses(second), before)
    assert switch(animation="Run", handle=first["Head"].handle)["success"] is False


@pytest.mark.parametrize("reopened", [False, True])
def test_two_models_whose_layers_have_the_same_names_are_two(host, send, reopened):
    send(host)
    first = ours(host)
    manager = host.AnimLayerManager
    for layer in ("Run", "Walk_2", "奔跑 (1)/2"):
        manager.deleteLayer(manager.names().index(layer) + 1)
    send(host)
    second = ours(host, 6)
    if reopened:  # Handles may change; what is on the nodes does not.
        for node in host.objects[1:]:
            node.handle += 1000

    (model,) = switch()["data"]["models"]

    assert model["handle"] == second["Armature"].handle
    assert [entry["layer"] for entry in model["animations"]] == ["Run", "Walk_2", "奔跑 (1)/2"]
    assert switch(animation="Walk", handle=first["Head"].handle)["success"] is False
    before = {node.handle: manager.active.get(node.handle) for node in first.values()}
    assert switch(animation="Walk")["success"]
    assert {node.handle: manager.active.get(node.handle) for node in first.values()} == before


# ── declarations ───────────────────────────────────────────────────────────


def test_several_animations_are_declared():
    assert SCENE_IMPORT_CAPABILITY["accepts_multiple_animations"] is True


def test_the_import_may_take_as_long_as_many_animations_need():
    (tool,) = yaml.safe_load((SKILLS / "3dsmax-import-to-scene" / "tools.yaml").read_text())["tools"]
    assert tool["timeout_hint_secs"] == 600


def test_the_layer_file_needs_nothing_else_of_this_package():
    text = Path(_animation_layers.__file__).read_text(encoding="utf-8")
    assert "import meshy" not in text and "from meshy" not in text


def test_a_curve_without_keys_changes_nothing(tmp_path):
    path = _write_fbx(tmp_path / "model.fbx", one_moving_bone(BRIEF, []), takes=2, names=["Run", "Still"])
    folder = tmp_path / "copies"
    folder.mkdir()
    with split_takes(path, folder, fill_takes=False) as copies:
        assert [_animation_layers.movement(copy).moments for _take, copy in copies] == [[0, pytest.approx(10 / 30)], []]


def test_a_damaged_file_is_refused(tmp_path):
    path = tmp_path / "bad.fbx"
    good = Path(_write_fbx(tmp_path / "model.fbx", rig([WAVE]), takes=1, names=["Run"])).read_bytes()
    path.write_bytes(good[:27] + struct.pack("<I", 5) + good[31:])
    with pytest.raises(_animation_layers.LayerError):
        animation_copy(str(path), bones_only=True, start=0)
