"""Switch a model that was imported with several animations to one of them."""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Tuple

from meshy_dcc_3dsmax._animation_layers import LayeredRig, LayerError, rigs_in_scene, top_nodes
from meshy_dcc_3dsmax._animation_utils import anim_error, anim_success, set_timeline, time_settings
from meshy_dcc_3dsmax.api import get_runtime, with_max


@with_max
def main(
    animation: Optional[str] = None, node_name: Optional[str] = None, handle: Optional[int] = None
) -> Dict[str, Any]:
    """Switch to *animation*, or list the models and their animations when it is not given."""
    runtime = get_runtime()
    rigs = rigs_in_scene(runtime)
    if not rigs:
        return _error("animation_not_found", "No model in the scene was imported with several animations", [])
    if node_name is not None or handle is not None:
        rigs = [rig for rig in rigs if _has_node(rig, node_name, handle)]
        if not rigs:
            message = "That node belongs to no model that was imported with several animations"
            return _error("animation_not_found", message, [])
    if animation is None:
        return anim_success("Listed the animations", models=[_summary(rig) for rig in rigs])

    found = _find(rigs, animation)
    if len(found) != 1:
        message = (
            "Several animations have that name; pass the layer name, and node_name or handle to say which model"
            if found
            else "No model has that animation"
        )
        return _error("ambiguous_animation" if found else "animation_not_found", message, rigs)
    rig, number = found[0]
    try:
        rig.show(number)
    except LayerError as exc:
        return _error("animation_switch_failed", str(exc), [rig])
    end = rig.end_frame(number)
    start = int(time_settings(runtime)["frame_start"])
    # The animations begin at frame 0. A range that starts later would leave out the beginning.
    timeline = set_timeline(runtime, start_frame=min(start, 0), end_frame=end)
    if not timeline["success"]:
        return {**timeline, "error": "animation_switch_failed"}
    return anim_success("Switched the animation", model=_summary(rig), settings=timeline["data"]["settings"])


def _error(code: str, message: str, rigs: List[LayeredRig]) -> Dict[str, Any]:
    return {**anim_error(message, models=[_summary(rig) for rig in rigs]), "error": code}


def _has_node(rig: LayeredRig, node_name: Optional[str], handle: Optional[int]) -> bool:
    return any(
        (node_name is None or str(node.name) == node_name) and (handle is None or int(node.handle) == handle)
        for node in rig.model
    )


def _find(rigs: List[LayeredRig], wanted: str) -> List[Tuple[LayeredRig, int]]:
    """Every animation *wanted* may mean. In one model a layer's name wins over an animation's own."""
    for same in (lambda name: name == wanted, lambda name: name.casefold() == wanted.casefold()):
        found = []
        for rig in rigs:
            layers = [(rig, number) for number, known in enumerate(rig.layers) if same(known.layer)]
            found += layers or [(rig, number) for number, known in enumerate(rig.layers) if same(known.animation)]
        if found:
            return found
    return []


def _summary(rig: LayeredRig) -> Dict[str, Any]:
    top = top_nodes(rig.model)[0]
    return {
        "node_name": str(top.name),
        "handle": int(top.handle),
        "animations": [
            {
                "animation": known.animation,
                "layer": known.layer,
                "end_frame": rig.end_frame(number),
                "active": rig.is_on(number),
            }
            for number, known in enumerate(rig.layers)
        ],
    }
