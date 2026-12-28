"""Rigged FBX imports: every take, one skeleton, and a scene that keeps what it had."""

from __future__ import annotations

import logging
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest
from conftest import load_and_call_with_mel
from fake_maya_scene import ANIMATION, AUTO_UNITS, DEFORMATION, UNIT, FakeScene, write_fbx
from meshy_dcc_core import asset_import
from meshy_dcc_core.fbx_takes import FbxTake

SCRIPT = "maya-import-to-scene/scripts/import_to_scene.py"
TAKES = [("Walking", 1.0), ("我的动作", 2.5), ("Jump: high", 0.5)]
NAMES = [name for name, _ in TAKES]
#: The same as Maya can have them.
CLIP_NAMES = ["Walking", "Action", "Jump__high"]
RIG_PATHS = {"|Rig", "|Rig|root", "|Rig|root|hips", "|Rig|root|hips|mixamorig:Spine", "|Body", "|Body|BodyShape"}


@pytest.fixture
def scene(tmp_path, monkeypatch) -> FakeScene:
    temporary = tmp_path / "temp"
    temporary.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(temporary))
    return FakeScene(tmp_path / "project")


def _import(
    scene: FakeScene,
    tmp_path: Path,
    takes=TAKES,
    extra: Optional[Dict[str, Any]] = None,
    asset_id: str = "Hero 1",
    **request,
) -> Dict:
    if extra is None:
        extra = {"skeletal": True, "animation": bool(takes), "animation_names": [name for name, _ in takes]}
    path = write_fbx(tmp_path / "hero.fbx", takes)
    return load_and_call_with_mel(
        SCRIPT,
        scene,
        scene.mel,
        "main",
        descriptor={"asset_id": asset_id, "variants": [{"local_path": path, "format": "fbx"}]},
        extra=extra,
        **request,
    )


def _dag(scene: FakeScene) -> List[str]:
    return [scene.path(uid) for uid, node in scene.nodes.items() if node["type"] in ("transform", "joint", "mesh")]


def _types(scene: FakeScene, kind: str) -> List[str]:
    return [uid for uid, node in scene.nodes.items() if node["type"].startswith(kind)]


def _codes(result: Dict) -> List[str]:
    return [warning["code"] for warning in result["context"]["warnings"]]


def _plays(scene: FakeScene, clip: Dict[str, Any]) -> Dict[str, Any]:
    """The plugs a clip drives and the take and length of the curves that do."""
    (source,) = [uid for uid in _types(scene, "timeEditorAnimSource") if scene.nodes[uid]["name"] == clip["source"]]
    played = {}
    for curve, _, target, attribute in scene.wires:
        if target == source:
            uid, _, name = attribute.partition(".")
            played["{}.{}".format(scene.path(uid), name)] = (scene.nodes[curve]["take"], scene.nodes[curve]["seconds"])
    return played


# ── several animations ─────────────────────────────────────────────────────


def test_every_take_becomes_a_clip_on_one_skeleton(scene, tmp_path):
    result = _import(scene, tmp_path)

    assert result["success"] is True, result
    assert set(_dag(scene)) == {"|persp"} | RIG_PATHS
    assert len(_types(scene, "skinCluster")) == 1
    (composition,) = scene.compositions.values()
    assert scene.active == "Meshy_Hero_1"
    assert [track["name"] for track in composition["tracks"]] == CLIP_NAMES
    clips = [scene.clips[clip] for track in composition["tracks"] for clip in track["clips"]]
    assert [clip["name"] for clip in clips] == CLIP_NAMES
    for clip, (name, seconds) in zip(clips, TAKES):
        assert clip["start"] == 0
        assert _plays(scene, clip) == {
            "|Rig|root|hips.translateY": (name, pytest.approx(seconds)),
            "|Rig|root|hips|mixamorig:Spine.rotateX": (name, pytest.approx(seconds)),
        }


def test_only_the_first_clip_plays(scene, tmp_path):
    _import(scene, tmp_path)

    (composition,) = scene.compositions.values()
    assert [track["muted"] for track in composition["tracks"]] == [False, True, True]
    assert not any(track["solo"] for track in composition["tracks"])
    # Curves left on the skeleton would play on top.
    assert scene.animated() == {}


def test_the_result_names_the_animations(scene, tmp_path):
    context = _import(scene, tmp_path)["context"]

    assert context["extra"]["imported_animations"] == NAMES
    assert context["extra"]["imported_animation_count"] == 3
    assert context["extra"]["expected_animation_count"] == 3
    assert "missing_animations" not in [warning["code"] for warning in context["warnings"]]


@pytest.mark.parametrize("told", [True, False])
def test_a_take_without_curves_is_reported(scene, tmp_path, told):
    scene.empty_takes = {"我的动作"}
    extra = {"skeletal": True, "animation": True, "animation_names": NAMES} if told else {"animation": True}

    result = _import(scene, tmp_path, extra=extra)

    assert result["success"] is True
    assert result["context"]["extra"]["imported_animations"] == ["Walking", "Jump: high"]
    (missing,) = [w for w in result["context"]["warnings"] if w["code"] == "missing_animations"]
    assert missing["message"] == "2 of 3 animations were imported"


def test_all_takes_come_in_without_a_list_of_names(scene, tmp_path):
    result = _import(scene, tmp_path, extra={"animation": True})

    assert result["context"]["extra"]["imported_animations"] == NAMES
    assert "expected_animation_count" not in result["context"]["extra"]


@pytest.mark.parametrize("names", [["Walking", {"bad": 1}], "Walking", [1], None], ids=str)
def test_a_list_that_is_not_of_names_counts_as_none(scene, tmp_path, names):
    result = _import(scene, tmp_path, extra={"animation": True, "animation_names": names})

    assert result["success"] is True, result
    assert result["context"]["extra"]["imported_animations"] == NAMES
    assert "expected_animation_count" not in result["context"]["extra"]
    assert "missing_animations" not in _codes(result)


@pytest.mark.parametrize("takes", [TAKES, TAKES[:1]], ids=["several", "one"])
def test_names_alone_say_that_there_is_animation(scene, tmp_path, takes):
    names = [name for name, _ in takes]

    result = _import(scene, tmp_path, takes=takes, extra={"animation_names": names})

    assert result["success"] is True, result
    assert result["context"]["extra"]["imported_animations"] == names
    assert result["context"]["extra"]["imported_animation_count"] == len(names)
    assert "missing_animations" not in _codes(result)


def test_an_empty_list_of_names_alone_does_not_remove_animation(scene, tmp_path):
    result = _import(scene, tmp_path, extra={"animation_names": []})

    assert result["success"] is True, result
    assert set(scene.animated().values()) == {"Jump: high"}
    assert not any("animation" in key for key in result["context"]["extra"])


@pytest.mark.parametrize("same_names", [False, True])
def test_an_asset_id_that_starts_with_a_digit_gives_valid_node_names(scene, tmp_path, same_names):
    if same_names:
        scene._add("Rig", "transform")

    result = _import(scene, tmp_path, asset_id="0195b3c4-1234-7000-8000-000000000001")

    assert result["success"] is True, result
    assert result["context"]["extra"]["imported_animations"] == NAMES
    name = "Meshy_0195b3c4_1234_7000_8000_000000000001"
    # The group comes first, and the composition gets a number.
    assert list(scene.compositions) == [name + "_2" if same_names else name]
    sources = [scene.nodes[uid]["name"] for uid in _types(scene, "timeEditorAnimSource")]
    assert sources == ["{}_take{}_AnimSource".format(name, number) for number in (1, 2, 3)]
    assert ("|" + name in _dag(scene)) is same_names


def test_names_maya_cannot_have_are_changed_in_the_scene_only(scene, tmp_path):
    names = ["Jump: high 1", "01 walk", "动作|b", "a:b", "a|b", "跑步", "::", "Action", "wa-lk", "wa lk"]
    takes = [(name, 1.0 + index) for index, name in enumerate(names)]

    result = _import(scene, tmp_path, takes=takes)

    assert result["success"] is True, result
    assert result["context"]["extra"]["imported_animations"] == names
    tracks = scene.compositions["Meshy_Hero_1"]["tracks"]
    clean = ["Jump__high_1", "_01_walk", "___b", "a_b", "a_b_2", "Action", "Action_2", "Action_3", "wa_lk", "wa_lk_2"]
    assert [track["name"] for track in tracks] == clean
    clips = [scene.clips[clip] for track in tracks for clip in track["clips"]]
    assert [clip["name"] for clip in clips] == clean
    # Each clip holds the take at its place in the list.
    assert [{take for take, _ in _plays(scene, clip).values()} for clip in clips] == [{name} for name in names]


# ── one animation, or none ─────────────────────────────────────────────────


def test_a_single_take_keeps_its_curves(scene, tmp_path):
    # The user's own settings are "no animation", and a reset plug-in finds no take either.
    result = _import(scene, tmp_path, takes=TAKES[:1])

    assert result["success"] is True, result
    assert scene.animated() == {
        "|Rig|root|hips.translateY": "Walking",
        "|Rig|root|hips|mixamorig:Spine.rotateX": "Walking",
    }
    assert result["context"]["extra"]["imported_animations"] == ["Walking"]
    assert scene.compositions == {}
    assert len(scene.read) == 1


@pytest.mark.parametrize("extra", [{"animation": True}, {"animation": True, "animation_names": ["Walking"]}])
def test_a_single_take_without_curves_is_not_a_plain_success(scene, tmp_path, extra):
    scene.empty_takes = {"Walking"}

    result = _import(scene, tmp_path, takes=TAKES[:1], extra=extra)

    assert result["context"]["extra"]["imported_animations"] == []
    assert "missing_animations" in _codes(result)


@pytest.mark.parametrize("keys", [b"\x07KeyTimel\x02\x00\x00\x00", b"KeyTime: *2 { a: 0,100 }"])
@pytest.mark.parametrize("names", [None, ["Walking"]])
def test_keys_that_give_no_curves_are_reported(scene, tmp_path, monkeypatch, keys, names):
    monkeypatch.setenv("MODEL_DIR", str(tmp_path))
    (tmp_path / "animated.fbx").write_bytes(keys)
    # Someone else's curve is no sign of animation from the file.
    scene._add("existing_curve", "animCurveTL")
    extra = {"animation": True, "animation_names": names} if names else {"animation": True}

    result = load_and_call_with_mel(
        SCRIPT,
        scene,
        scene.mel,
        "main",
        descriptor={"asset_id": "Hero", "variants": [{"local_path": "$MODEL_DIR/animated.fbx", "format": "fbx"}]},
        extra=extra,
    )

    assert result["success"] is True, result
    assert "animation_stripped" in _codes(result)
    # Without a list from the caller or the file there is nothing to count.
    assert ("missing_animations" in _codes(result)) is bool(names)


def test_a_file_without_takes_or_keys_has_no_animation_to_miss(scene, tmp_path):
    result = _import(scene, tmp_path, takes=[], extra={"animation": True})

    assert result["success"] is True, result
    assert not {"animation_stripped", "missing_animations"}.intersection(_codes(result))


def test_a_rig_keeps_its_animation_when_the_caller_does_not_mention_any(scene, tmp_path):
    result = _import(scene, tmp_path, takes=TAKES[:1], extra={"skeletal": True})

    assert result["success"] is True, result
    assert set(scene.animated().values()) == {"Walking"}


@pytest.mark.parametrize("names", [NAMES, NAMES[:1], None])
def test_a_file_only_maya_can_read_is_checked_by_number(scene, tmp_path, names):
    path = tmp_path / "ascii.fbx"
    path.write_text("; FBX 7.4.0 project file")
    scene.ascii_takes = [FbxTake(index, name, 0.0, stop) for index, (name, stop) in enumerate(TAKES)]
    extra = {"animation": True, "animation_names": names} if names else {"animation": True}

    result = load_and_call_with_mel(
        SCRIPT,
        scene,
        scene.mel,
        "main",
        descriptor={"asset_id": "Hero", "variants": [{"local_path": str(path), "format": "fbx"}]},
        extra=extra,
    )

    assert result["success"] is True, result
    assert len(scene.animated()) == 2
    fields = result["context"]["extra"]
    assert "imported_animations" not in fields
    assert fields.get("expected_animation_count") == (len(names) if names else None)
    assert ("missing_animations" in _codes(result)) is (names == NAMES)


@pytest.mark.parametrize("skeletal", [True, None])
@pytest.mark.parametrize("lists_takes", [True, False])
def test_a_rig_without_animation_has_no_curves(scene, tmp_path, skeletal, lists_takes):
    scene.lists_takes = lists_takes
    extra = {"animation": False}
    if skeletal:
        extra.update(skeletal=True, animation_names=[])

    result = _import(scene, tmp_path, takes=[("rest", 1 / 30)], extra=extra)

    assert result["success"] is True, result
    assert set(_dag(scene)) == {"|persp"} | RIG_PATHS
    assert len(_types(scene, "skinCluster")) == 1
    assert _types(scene, "animCurve") == []
    assert "missing_animations" not in _codes(result)
    if skeletal:
        assert result["context"]["extra"]["imported_animations"] == []


# ── the user's scene ───────────────────────────────────────────────────────


@pytest.mark.parametrize("takes", [TAKES, TAKES[:1], []], ids=["several", "one", "none"])
def test_a_rig_with_the_same_names_stays_as_it_is(scene, tmp_path, takes):
    rig = scene._add("Rig", "transform")
    hips = scene._add("hips", "joint", scene._add("root", "joint", rig))
    spine = scene._add("mixamorig:Spine", "joint", hips)
    curve = scene._add("hips_translateY", "animCurveTL", take="mine")
    scene._wire(curve, hips, "translateY")
    before = {uid: (scene.path(uid), dict(node)) for uid, node in scene.nodes.items()}

    result = _import(scene, tmp_path, takes=takes)

    assert result["success"] is True, result
    assert {uid: (scene.path(uid), dict(scene.nodes[uid])) for uid in before} == before
    assert scene.animated()["|Rig|root|hips.translateY"] == "mine"
    assert "{}.rotateX".format(scene.path(spine)) not in scene.animated()
    # The new skeleton has the file's names, under a parent of its own.
    assert "|Meshy_Hero_1|Rig|root|hips|mixamorig:Spine" in _dag(scene)
    assert result["context"]["imported_nodes"] == ["|Meshy_Hero_1"]


def test_a_bone_maya_renames_is_reported(scene, tmp_path):
    scene._add("hips", "joint")
    unique = scene._free
    scene._free = lambda uid, name: "hips1" if name == "hips" else unique(uid, name)

    result = _import(scene, tmp_path)

    assert result["success"] is True, result
    assert "Maya changed the name of 1 imported bone(s)" in [w["message"] for w in result["context"]["warnings"]]


def test_the_same_model_twice_gives_two_that_both_play(scene, tmp_path):
    _import(scene, tmp_path)
    before = {uid: scene.path(uid) for uid in scene.nodes}
    first = [dict(track) for track in scene.compositions["Meshy_Hero_1"]["tracks"]]

    result = _import(scene, tmp_path)

    assert result["success"] is True, result
    assert {uid: scene.path(uid) for uid in before} == before
    tracks = scene.compositions["Meshy_Hero_1"]["tracks"]
    assert tracks[:3] == first
    # The result still has the file's names.
    assert [track["name"] for track in tracks[3:]] == [name + "_2" for name in CLIP_NAMES]
    assert [scene.clips[clip]["name"] for track in tracks[3:] for clip in track["clips"]] == [
        name + "_2" for name in CLIP_NAMES
    ]
    assert result["context"]["extra"]["imported_animations"] == NAMES
    assert [track["muted"] for track in tracks] == [False, True, True, False, True, True]
    second = scene.clips[tracks[3]["clips"][0]]
    assert set(_plays(scene, second)) == {
        # The first import's composition has the group's name.
        "|Meshy_Hero_1_2|Rig|root|hips.translateY",
        "|Meshy_Hero_1_2|Rig|root|hips|mixamorig:Spine.rotateX",
    }


def test_names_that_end_in_a_number_do_not_turn_into_others(scene, tmp_path):
    """Maya would call the second ``test001`` ``test002``."""
    takes = [("test001", 1.0), ("test002", 2.0)]
    asset_id = "0195b3c4-1234-7000-8000-000000000001"
    for _ in range(3):
        result = _import(scene, tmp_path, takes=takes, asset_id=asset_id)
        assert result["success"] is True, result
        assert result["context"]["extra"]["imported_animations"] == ["test001", "test002"]

    name = "Meshy_0195b3c4_1234_7000_8000_000000000001"
    (composition,) = scene.compositions
    assert composition == name
    tracks = scene.compositions[name]["tracks"]
    names = ["test001", "test002", "test001_2", "test002_2", "test001_3", "test002_3"]
    assert [track["name"] for track in tracks] == names
    assert [scene.clips[clip]["name"] for track in tracks for clip in track["clips"]] == names
    assert {"|" + name + "_2", "|" + name + "_3"} < set(_dag(scene))


def test_a_name_with_the_suffix_may_be_in_use_too(scene, tmp_path):
    result = _import(scene, tmp_path, takes=[("run", 1.0), ("run_2", 1.0), ("r-un", 1.0), ("r un", 1.0), ("run ", 1.0)])
    _import(scene, tmp_path, takes=[("run", 1.0), ("walk", 1.0)])

    assert result["success"] is True, result
    tracks = scene.compositions["Meshy_Hero_1"]["tracks"]
    assert [track["name"] for track in tracks] == ["run", "run_2", "r_un", "r_un_2", "run_", "run_3", "walk"]


def test_a_node_that_cannot_be_deleted_does_not_keep_the_others(scene, tmp_path):
    scene.fail = {"after file": 1, "delete": 1}

    result = _import(scene, tmp_path)

    assert result["error"] == "import_failed"
    assert _dag(scene) == ["|persp"]


def test_the_users_time_editor_content_is_untouched(scene, tmp_path):
    scene.compositions = {
        "Shot": {"node": "Shot_Tracks", "tracks": [{"name": "Walking", "solo": False, "muted": True, "clips": [7]}]},
        "Old": {"node": "Old_Tracks", "tracks": []},
    }
    scene.clips[7] = {"name": "Walking", "source": "mine", "start": 12, "node": "x"}
    scene.active = "Shot"
    old = scene.state()

    result = _import(scene, tmp_path)

    assert result["success"] is True, result
    assert scene.active == "Shot"
    assert set(scene.compositions) == {"Shot", "Old"}
    assert scene.compositions["Shot"]["tracks"][0] == old["compositions"]["Shot"]["tracks"][0]
    assert scene.clips[7] == old["clips"][7]
    assert len(scene.compositions["Shot"]["tracks"]) == 4


@pytest.mark.parametrize("takes", [TAKES, TAKES[:1], []], ids=["several", "one", "none"])
def test_time_and_fbx_settings_are_the_users_again(scene, tmp_path, takes):
    before = scene.state()

    result = _import(scene, tmp_path, takes=takes)

    assert result["success"] is True, result
    after = scene.state()
    for key in ("time", "playback", "fbx"):
        assert after[key] == before[key]
    # Reading the file several times gives one warning about the frame rate, not several.
    assert _codes(result).count("unsupported_feature") == 1


@pytest.mark.parametrize(
    "take, fails",
    [(take, fails) for take in ("", "No Animation") for fails in ("", "file", "FBXImportFillTimeline")],
)
@pytest.mark.parametrize(
    "takes, extra",
    [
        (TAKES, None),
        (TAKES[:1], None),
        ([], None),
        ([], {"animation": False}),
        ([], {}),
    ],
    ids=["several", "one", "rig", "static", "no hints"],
)
def test_the_users_fbx_settings_are_back_after_every_import(scene, tmp_path, take, fails, takes, extra):
    """Without it, the user's own next import of one animation has none."""
    scene.mel.settings["take"] = take
    before = dict(scene.mel.settings)
    if fails.startswith("FBX"):
        scene.mel.fail = fails
    elif fails:
        scene.fail = {fails: 1}

    result = _import(scene, tmp_path, takes=takes, extra=extra)

    assert result["success"] is not bool(fails)
    assert scene.mel.settings == before


@pytest.mark.parametrize("extra", [None, {}], ids=["rig", "no hints"])
def test_what_the_user_leaves_out_of_other_files_still_comes_in(scene, tmp_path, extra):
    _import(scene, tmp_path, extra=extra)

    for _, during in scene.read:
        assert during["FBXImportShapes"] and during["FBXImportSkins"]
        assert during["FBXImportConvertDeformingNullsToJoint"] and during["FBXImportMergeBackNullPivots"]
        assert not during["FBXImportUnlockNormals"] and not during["FBXImportHardEdges"]


@pytest.mark.parametrize("switch", [DEFORMATION, "FBXImportSkins"])
@pytest.mark.parametrize("count", [8, 1, 0])
@pytest.mark.parametrize("lists_takes", [True, False])
def test_a_rig_keeps_its_skin_when_the_user_turned_deformation_off(scene, tmp_path, switch, count, lists_takes):
    scene.lists_takes = lists_takes
    scene.mel.settings.update({DEFORMATION: True, "FBXImportSkins": True, "FBXImportShapes": True})
    scene.mel.settings[switch] = False
    before = dict(scene.mel.settings)
    takes = [("Move {}".format(index), 1.0 + index) for index in range(count)]

    result = _import(scene, tmp_path, takes=takes)

    assert result["success"] is True, result
    assert len(_types(scene, "skinCluster")) == 1
    assert result["context"]["extra"]["imported_animations"] == [name for name, _ in takes]
    assert len(_types(scene, "animCurve")) == 2 * count
    # The skeleton of a file with several takes is read without animation.
    assert [bool(during[ANIMATION]) for _, during in scene.read] == {8: [False] + [True] * 8, 1: [True], 0: [False]}[
        count
    ]
    assert all(during[DEFORMATION] for _, during in scene.read)
    assert scene.mel.settings == before


@pytest.mark.parametrize("takes", [TAKES, []], ids=["several", "rig"])
def test_only_the_curves_of_the_file_go(scene, tmp_path, takes):
    """The user's curve has the name of an imported one, so names do not tell them apart."""
    scene.nodes[scene._add("hips", "joint")]["mine"] = True
    mine = scene._add("hips_translateY", "animCurveTL", take="mine")
    scene._wire(mine, scene._uid("|hips"), "translateY")

    result = _import(scene, tmp_path, takes=takes)

    assert result["success"] is True, result
    assert mine in _types(scene, "animCurve")
    assert scene.animated() == {"|hips.translateY": "mine"}
    assert len(_types(scene, "animCurve")) == 1 + 2 * len(takes)


@pytest.mark.parametrize("extra", [None, {}], ids=["rig", "no hints"])
@pytest.mark.parametrize("scene_unit", ["cm", "m"])
def test_a_unit_chosen_for_another_file_does_not_change_the_size(scene, tmp_path, scene_unit, extra):
    scene.time["linear"] = scene_unit
    scene.mel.settings.update({AUTO_UNITS: False, UNIT: "Meters"})

    result = _import(scene, tmp_path, extra=extra)

    assert result["success"] is True, result
    assert {node["size"] for node in scene.nodes.values() if node["type"] in ("joint", "mesh")} == {1.0}
    assert (scene.mel.settings[AUTO_UNITS], scene.mel.settings[UNIT]) == (False, "Meters")


@pytest.mark.parametrize("takes, left", [(TAKES[:1], "Walking"), ([], "")], ids=["same file", "another file"])
def test_a_take_chosen_by_name_never_becomes_no_animation(scene, tmp_path, caplog, takes, left):
    """Maya refuses a name that the file it read last does not have."""
    scene.mel.settings["take"] = "Walking"

    result = _import(scene, tmp_path, takes=takes)

    assert result["success"] is True, result
    assert scene.mel.settings["take"] == left
    assert ("of another file" in caplog.text) is not bool(left)
    assert "Walking" not in caplog.text


@pytest.mark.parametrize("ignored", [True, False], ids=["ignored", "refused"])
@pytest.mark.parametrize("no_take", ["", "No Animation"])
@pytest.mark.parametrize(
    "takes, extra, fails",
    [(TAKES, None, 0), (TAKES, None, 1), (TAKES, None, 3), ([], None, 0), ([], None, 1), ([], {"animation": False}, 0)],
    ids=["several", "several, skeleton fails", "several, take fails", "rig", "rig fails", "static"],
)
def test_a_take_of_another_file_gives_way_to_the_last_one(
    scene, tmp_path, caplog, takes, extra, fails, no_take, ignored
):
    """However Maya refuses the name, the user's next import must have animation."""
    scene.mel.settings["take"] = "Dance"
    scene.mel.ignores_unknown_take = ignored
    scene.mel.no_take = no_take
    if fails:
        scene.fail = {"after file": fails}

    result = _import(scene, tmp_path, takes=takes, extra=extra)

    assert result["success"] is not bool(fails)
    assert scene.mel.settings["take"] == ""
    assert "of another file" in caplog.text
    assert "Dance" not in caplog.text


def test_nodes_are_listed_without_asking_for_each(scene, tmp_path):
    """``ls`` takes seconds for the UUIDs of a large scene."""
    for index in range(300):
        scene._add("mine{}".format(index), "transform")

    result = _import(scene, tmp_path)

    assert result["success"] is True, result
    assert max(sizes for sizes in scene.asked) < 100


def test_nodes_that_ls_does_not_show_are_left_alone(scene, tmp_path, monkeypatch):
    real = scene.file

    def file(*args: Any, **options: Any) -> None:
        real(*args, **options)
        scene._add("internal", "unlisted")

    monkeypatch.setattr(scene, "file", file)

    result = _import(scene, tmp_path)

    assert result["success"] is True, result
    assert result["context"]["extra"]["imported_animations"] == NAMES


def test_no_namespace_of_the_import_is_left(scene, tmp_path):
    _import(scene, tmp_path)

    assert scene.namespaces == {"mixamorig"}


def test_a_requested_namespace_holds_the_rig(scene, tmp_path):
    scene._add("golem:thing", "transform")

    result = _import(scene, tmp_path, extra={"skeletal": True, "animation": True, "namespace": "golem"})

    assert result["success"] is True, result
    assert "|golem1:Rig|golem1:root|golem1:hips|golem1:mixamorig:Spine" in _dag(scene)
    assert result["context"]["extra"]["imported_animations"] == NAMES


@pytest.mark.parametrize("takes", [TAKES, TAKES[:1]], ids=["several", "one"])
def test_nodes_that_share_a_name_are_told_apart(scene, tmp_path, takes):
    for parent in ("a", "b"):
        scene._add("hips", "joint", scene._add(parent, "transform"))
    before = {uid: scene.path(uid) for uid in scene.nodes}

    result = _import(scene, tmp_path, takes=takes)

    assert result["success"] is True, result
    assert {uid: scene.path(uid) for uid in before} == before
    assert "|Rig|root|hips" in _dag(scene)


# ── failures ───────────────────────────────────────────────────────────────


FAILURES = [
    ("file", 1),
    ("after file", 1),
    ("file", 3),
    ("after file", 3),
    ("createNode", 1),
    ("rename", 4),
    ("connectAttr", 3),
    ("timeEditorAnimSource", 2),
    ("timeEditorClip", 1),
    ("timeEditorClip", 5),
    ("timeEditorTracks", 6),
]
#: Steps that only a scene without a composition needs.
COMPOSITION_FAILURES = [("timeEditorComposition", 3), ("timeEditorComposition", 5)]


@pytest.mark.parametrize(
    "command, call, active",
    [(*failure, "Shot") for failure in FAILURES] + [(*failure, None) for failure in FAILURES + COMPOSITION_FAILURES],
)
def test_a_failure_leaves_the_scene_and_the_disk_as_they_were(scene, tmp_path, command, call, active):
    scene._add("hips", "joint", scene._add("Rig", "transform"))
    if active:
        scene.compositions = {active: {"node": "Shot_Tracks", "tracks": []}}
        scene.active = active
    before = scene.state()
    scene.fail = {command: call}
    scene.error = "Maya cannot do this to 我的动作 or Jump: high"

    result = _import(scene, tmp_path)

    assert result["success"] is False
    assert result["error"] == "import_failed"
    assert result["context"]["error_message"] == result["message"]
    assert scene.state() == before
    assert list((tmp_path / "temp").iterdir()) == []
    assert not any(name in str(result) for name in NAMES)


def _shot(scene: FakeScene) -> None:
    """A user's composition that plays a track, and a node with a name from the file."""
    scene._add("hips", "joint", scene._add("Rig", "transform"))
    scene.compositions = {
        "Shot": {"node": "Shot_Tracks", "tracks": [{"name": "Mine", "solo": True, "muted": False, "clips": [7]}]}
    }
    scene.clips[7] = {"name": "Mine", "source": "mine", "start": 12, "node": "x"}
    scene.active = "Shot"


@pytest.mark.parametrize("error", [RuntimeError, ImportError])
def test_a_failure_in_the_last_steps_removes_the_import(scene, tmp_path, monkeypatch, error):
    _shot(scene)
    before = scene.state()

    def check(*_args: Any) -> None:
        raise error("cannot compare 我的动作")

    monkeypatch.setattr(asset_import, "check_imported_animations", check)

    result = _import(scene, tmp_path, placement={"translate": [1, 0, 0]})

    assert result["error"] == "import_failed"
    assert result["context"]["success"] is False
    assert scene.state() == before
    assert not any(name in str(result) for name in NAMES)


@pytest.mark.parametrize("part", range(4))
@pytest.mark.parametrize("active", [True, False])
def test_whichever_command_fails_the_scene_is_whole(tmp_path, monkeypatch, active, part):
    """Fail every single call of an import in turn: it either finishes or leaves nothing."""

    def run(fail: Dict[str, int]) -> Any:
        scene = FakeScene(tmp_path / "project")
        if active:
            _shot(scene)
        before = scene.state()
        scene.fail = fail
        result = _import(scene, tmp_path, takes=TAKES[:2])
        return scene, before, result

    whole, _, result = run({})
    assert result["success"] is True, result
    # Without a composition only the Time Editor steps differ.
    calls = {name: whole.calls.count(name) for name in whole.calls if active or name.startswith("timeEditor")}
    for name, count in calls.items():
        for call in range(1 + part, count + 1, 4):
            scene, before, result = run({name: call})
            if not result["success"]:
                assert scene.state() == before, (name, call)


@pytest.mark.parametrize("told", [True, False])
@pytest.mark.parametrize("content", ["; FBX 7.4.0 project file", "Kaydara FBX Binary  \0\x1a\0broken"])
def test_names_in_a_file_only_maya_can_read_stay_out_of_errors(scene, tmp_path, caplog, told, content):
    caplog.set_level(logging.DEBUG)
    path = tmp_path / "hero.fbx"
    path.write_text(content)
    scene.ascii_takes = [FbxTake(0, "Walking", 0.0, 1.0)]
    scene.fail = {"after file": 1}
    # The second name is in the request only, or in the file only.
    scene.error = "cannot read take Walking or 我的动作"

    result = load_and_call_with_mel(
        SCRIPT,
        scene,
        scene.mel,
        "main",
        descriptor={"asset_id": "Hero", "variants": [{"local_path": str(path), "format": "fbx"}]},
        extra={"animation": True, "animation_names": ["我的动作"]} if told else {},
    )

    assert result["error"] == "import_failed"
    assert not any(name in str(result) + caplog.text for name in NAMES)


def test_names_the_file_does_not_have_stay_out_of_errors(scene, tmp_path):
    scene.fail = {"after file": 1}
    scene.error = "no Walking, Run__fast or Run: fast"

    result = _import(scene, tmp_path, extra={"animation": True, "animation_names": ["Run: fast"]})

    assert result["context"]["host_message"] == "no <animation>, <animation> or <animation>"


def test_a_single_import_that_fails_leaves_no_half_rig(scene, tmp_path):
    before = scene.state()
    scene.fail = {"after file": 1}

    result = _import(scene, tmp_path, takes=TAKES[:1])

    assert result["error"] == "import_failed"
    assert scene.state() == before


def test_no_copies_are_left_after_a_success(scene, tmp_path):
    _import(scene, tmp_path)

    assert list((tmp_path / "temp").iterdir()) == []
    assert len(scene.read) == 4


def test_animation_names_are_not_logged(scene, tmp_path, caplog):
    caplog.set_level(logging.DEBUG)
    scene.fail = {"timeEditorClip": 5, "delete": 2}
    scene.error = "no node called 我的动作"

    _import(scene, tmp_path)
    scene.fail = {}
    scene.empty_takes = {"Walking"}
    _import(scene, tmp_path)

    assert not any(name in caplog.text for name in NAMES)


# ── what stays the same ────────────────────────────────────────────────────


@pytest.mark.parametrize("extra", [{"animation": False}, {}, None], ids=["not animated", "no hints", "asset payload"])
def test_an_older_request_is_one_plain_import(scene, tmp_path, extra):
    path = write_fbx(tmp_path / "hero.fbx", TAKES)
    asset = {"path": path, "format": "fbx"}
    if extra is None:
        result = load_and_call_with_mel(SCRIPT, scene, scene.mel, "main", asset=asset)
    else:
        result = _import(scene, tmp_path, extra=extra)

    assert result["success"] is True, result
    ((_, settings),) = scene.read
    assert settings["namespace"] == ""
    assert not any("animation" in key for key in result["context"].get("extra", result["context"]))
    # Without a word about animation, Maya's importer still brings in the last take.
    assert set(scene.animated().values()) == (set() if extra else {"Jump: high"})


def test_locked_curve_does_not_discard_static_rig(scene, tmp_path, monkeypatch):
    scene.lists_takes = False
    delete = scene.delete

    def reject_curves(nodes):
        if _types(scene, "animCurve"):
            raise RuntimeError("locked")
        delete(nodes)

    monkeypatch.setattr(scene, "delete", reject_curves)
    result = _import(scene, tmp_path, takes=[("rest", 1 / 30)], extra={"animation": False, "skeletal": True})
    assert result["success"] is True, result
    assert len(_types(scene, "skinCluster")) == 1
    assert any("animation" in warning["message"] for warning in result["context"]["warnings"])
