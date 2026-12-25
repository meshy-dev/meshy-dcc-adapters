"""Rigged FBX imports: every take, one skeleton, and a scene that keeps what it had."""

from __future__ import annotations

import logging
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest
from conftest import load_and_call_with_mel
from fake_maya_scene import FakeScene, write_fbx
from meshy_dcc_core.fbx_takes import FbxTake

SCRIPT = "maya-import-to-scene/scripts/import_to_scene.py"
TAKES = [("Walking", 1.0), ("我的动作", 2.5), ("Jump: high", 0.5)]
NAMES = [name for name, _ in TAKES]
RIG_PATHS = {"|Rig", "|Rig|root", "|Rig|root|hips", "|Rig|root|hips|mixamorig:Spine", "|Body", "|Body|BodyShape"}


@pytest.fixture
def scene(tmp_path, monkeypatch) -> FakeScene:
    temporary = tmp_path / "temp"
    temporary.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(temporary))
    return FakeScene(tmp_path / "project")


def _import(scene: FakeScene, tmp_path: Path, takes=TAKES, extra: Optional[Dict[str, Any]] = None, **request) -> Dict:
    if extra is None:
        extra = {"skeletal": True, "animation": bool(takes), "animation_names": [name for name, _ in takes]}
    path = write_fbx(tmp_path / "hero.fbx", takes)
    return load_and_call_with_mel(
        SCRIPT,
        scene,
        scene.mel,
        "main",
        descriptor={"asset_id": "Hero 1", "variants": [{"local_path": path, "format": "fbx"}]},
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
    assert [track["name"] for track in composition["tracks"]] == NAMES
    clips = [scene.clips[clip] for track in composition["tracks"] for clip in track["clips"]]
    assert [clip["name"] for clip in clips] == NAMES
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
@pytest.mark.parametrize("keeps_placeholder", [False, True])
def test_a_rig_without_animation_has_no_curves(scene, tmp_path, skeletal, keeps_placeholder):
    scene.keeps_placeholder = keeps_placeholder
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
    assert [track["name"] for track in tracks[3:]] == NAMES
    assert [track["muted"] for track in tracks] == [False, True, True, False, True, True]
    second = scene.clips[tracks[3]["clips"][0]]
    assert set(_plays(scene, second)) == {
        "|Meshy_Hero_1|Rig|root|hips.translateY",
        "|Meshy_Hero_1|Rig|root|hips|mixamorig:Spine.rotateX",
    }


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


def test_no_namespace_of_the_import_is_left(scene, tmp_path):
    _import(scene, tmp_path)

    assert scene.namespaces == {"mixamorig"}


def test_a_requested_namespace_holds_the_rig(scene, tmp_path):
    scene._add("golem:thing", "transform")

    result = _import(scene, tmp_path, extra={"skeletal": True, "animation": True, "namespace": "golem"})

    assert result["success"] is True, result
    assert "|golem1:Rig|golem1:root|golem1:hips|golem1:mixamorig:Spine" in _dag(scene)
    assert result["context"]["extra"]["imported_animations"] == NAMES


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
