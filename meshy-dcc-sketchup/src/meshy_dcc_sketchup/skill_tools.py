"""Small reusable adapter between Meshy DCC skill scripts and the SketchUp bridge."""

from __future__ import annotations

from typing import Any, Callable, Optional

from meshy_dcc_core.skill import skill_entry, skill_error, skill_exception, skill_success

from .bridge import BridgeError, get_bridge
from .compat import classify_host, load_matrix
from .write_contract import (
    LIFECYCLE,
    MUTATING,
    ToolClassificationError,
    WriteVerificationError,
    classify,
    require_verification,
)

Prepare = Callable[[dict[str, Any]], dict[str, Any]]


class ToolInputError(ValueError):
    """A tool argument the sidecar refuses before SketchUp sees it."""

    def __init__(self, error: str, message: str, solutions: tuple = (), **context: Any):
        super().__init__(message)
        self.error = error
        self.message = message
        self.solutions = list(solutions)
        self.context = context


def bridge_main(
    method: str, message: str, prepare: Optional[Prepare] = None
) -> Callable[..., dict[str, Any]]:
    """Create a decorated tool entry point for one bounded host command.

    ``prepare`` checks and rewrites the arguments on the sidecar before the
    call; a :class:`ToolInputError` it raises becomes the tool's error result.

    For a mutating method the returned entry point enforces the post-write
    read-back contract: the Ruby side performs the read-back and returns the
    evidence, and this wrapper proves the evidence actually arrived before the
    tool is allowed to report success. See ``write_contract.py`` for why the
    check has to happen on both sides of the boundary.
    """

    # Classified at import time, so a method added to the Ruby command map
    # without a read-back decision fails every skill that touches it rather
    # than silently skipping the contract.
    kind = classify(method)
    if kind == LIFECYCLE:
        raise ToolClassificationError("%s is a host lifecycle call, not a skill tool" % method)

    @skill_entry
    def main(**kwargs: Any) -> dict[str, Any]:
        if prepare is not None:
            try:
                kwargs = prepare(dict(kwargs))
            except ToolInputError as exc:
                return skill_error(
                    exc.message, exc.error, possible_solutions=exc.solutions or None, **exc.context
                )
        bridge = get_bridge()
        try:
            result = bridge.call(method, **kwargs)
        except WriteVerificationError as exc:
            # A read-back disagreement is raised by bridge.call as soon as the
            # Ruby side reports it, so it never reaches require_verification.
            # It is the same failure class and owes the same host context.
            raise _with_host_context(bridge, exc) from None
        except BridgeError as exc:
            if not exc.context:
                raise
            # The same error result skill_entry builds, plus the known host
            # data sent with it (get_status with no model focused sends
            # last_stop). Unknown keys never reach skill_exception's arguments.
            return skill_exception(exc, **exc.context)
        if kind != MUTATING:
            if isinstance(result, dict):
                return skill_success(message, **result)
            return skill_success(message, result=result)

        try:
            verification = require_verification(method, result)
        except WriteVerificationError as exc:
            raise _with_host_context(bridge, exc) from None
        payload = dict(result) if isinstance(result, dict) else {"result": result}
        payload["verification"] = verification
        return skill_success(message, **payload)

    return main


def _with_host_context(bridge: Any, error: WriteVerificationError) -> WriteVerificationError:
    """Attach the host version and matrix verdict to a read-back failure.

    Only runs on the failure path. Both failure sources funnel through here:
    a Ruby payload that reached Python without evidence, and a Ruby read-back
    that disagreed and was raised on the way out of ``bridge.call``.

    The Ruby side stamps its own host version into the payloads it builds, so
    the extra round trip is paid only when the payload arrived without one.
    That is also the case that needs it most: a payload with no host version is
    a failure rebuilt from the bare error envelope rather than produced by the
    running host.

    A failure to resolve the host degrades to the original error rather than
    masking it -- the read-back disagreement is the finding, and a missing
    version only makes it less reproducible.
    """
    payload = dict(error.payload)
    version = payload.get("host_version")
    if not version:
        try:
            runtime = bridge.status()
        except Exception:
            return error
        version = runtime.get("sketchup_version") if isinstance(runtime, dict) else None
        if not version:
            return error
        payload["host_version"] = version
    try:
        host_matrix = classify_host(version, load_matrix())
    except Exception:
        host_matrix = None
    payload["host_matrix"] = host_matrix
    return WriteVerificationError.from_payload(payload)
