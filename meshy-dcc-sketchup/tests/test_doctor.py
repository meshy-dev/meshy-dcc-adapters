"""Contract tests for the SketchUp doctor report."""

from __future__ import annotations

import importlib
import json
import platform
from pathlib import Path

import pytest

from meshy_dcc_sketchup import compat, doctor
from meshy_dcc_sketchup import install as install_lifecycle

ROOT = Path(__file__).parents[1]
LIVE_VERSION = "2026.0"


class _FakeBridge:
    """Stand-in for SketchupBridge with a configurable live host."""

    def __init__(self, runtime=None, probe=None, error=None):
        self._runtime = runtime
        self._probe = probe
        self._error = error

    @classmethod
    def from_env(cls):
        return cls(**_BRIDGE_STATE)

    def status(self):
        if self._error:
            raise self._error
        return dict(self._runtime) if self._runtime else {"ready": False}

    def call(self, method, **params):
        assert method == "diagnostics.api_probe"
        return {"probe": self._probe if self._probe is not None else []}


_BRIDGE_STATE: dict = {}


@pytest.fixture(autouse=True)
def _isolate(monkeypatch, tmp_path):
    """Pin every input the doctor has: bridge, installations, environment."""
    _BRIDGE_STATE.clear()
    monkeypatch.setattr(doctor, "SketchupBridge", _FakeBridge)
    monkeypatch.setattr(install_lifecycle, "discover_host_installations", lambda: list(_INSTALLS))
    for name in (
        "MESHY_DCC_SKETCHUP_BRIDGE_HOST",
        "MESHY_DCC_SKETCHUP_BRIDGE_PORT",
        "MESHY_DCC_SKETCHUP_BRIDGE_TOKEN",
    ):
        monkeypatch.delenv(name, raising=False)
    _INSTALLS.clear()
    yield
    _BRIDGE_STATE.clear()
    _INSTALLS.clear()


_INSTALLS: list = []


def _installed(version: str, year: int | None = None, platform: str = "windows-x64") -> None:
    _INSTALLS.append(
        {
            "plugins_dir": "C:/profile/SketchUp %s/SketchUp/Plugins" % (year or version),
            "profile_year": year if year is not None else compat.product_year(version),
            "host_path": "C:/Program Files/SketchUp/SketchUp.exe",
            "native_version": version,
            "platform": platform,
        }
    )


def _live(version: str = LIVE_VERSION):
    _BRIDGE_STATE.update(
        runtime={
            "ready": True,
            "bridge": "127.0.0.1:5555",
            "sketchup_version": version,
            "ruby_version": "3.2.2",
            "host_pid": 4242,
            "adapter_version": "0.2.0",
        },
        probe=[
            {"owner": entry["owner"], "symbol": entry["symbol"], "present": True}
            for entry in compat.load_matrix()["api_surface"]
        ],
    )


def test_report_shape_is_machine_readable():
    _live()
    report = doctor.doctor_report("doctor")

    assert report.pop("_exit_code") == doctor.EXIT_OK
    assert json.loads(json.dumps(report)) == report
    assert report["dcc_type"] == "sketchup"
    assert report["adapter_version"]
    assert report["core_version"]
    assert report["min_core_version"] == doctor.MIN_CORE_VERSION
    assert report["verify"]["directly_usable"] is True
    assert report["error_code"] is None


def test_core_floor_is_the_same_constant_the_installer_enforces():
    assert doctor.MIN_CORE_VERSION == install_lifecycle.MIN_CORE_VERSION == "0.2.0"


def test_no_host_at_all_is_reported_not_assumed():
    report = doctor.doctor_report("doctor")

    assert report["_exit_code"] == doctor.EXIT_PREFLIGHT
    assert report["error_code"] == doctor.ERROR_HOST_NOT_FOUND
    assert report["verify"]["failure_stage"] == "host"
    assert report["verify"]["directly_usable"] is False
    assert report["next_steps"]


def test_unsupported_installed_version_is_rejected_explicitly():
    _installed("2019.0", 2019)

    report = doctor.doctor_report("doctor")

    assert report["error_code"] == doctor.ERROR_HOST_TOO_OLD
    assert report["verify"]["failure_stage"] == "host_version"
    assert report["checks"]["host_matrix"]["source"] == "installed_host"
    assert report["checks"]["host_matrix"]["matrix"]["status"] == compat.TOO_OLD
    assert "2019" in report["verify"]["failure_reason"]


def test_installed_but_not_running_is_not_directly_usable():
    """An executable on disk is not evidence the adapter works.

    The host version and Ruby API surface are only observed once SketchUp
    answers the bridge, so an installed-but-silent host fails at the live_host
    stage with a concrete next step rather than being reported as supported.
    """
    _installed(LIVE_VERSION)

    report = doctor.doctor_report("doctor")

    assert report["error_code"] == doctor.ERROR_HOST_NOT_RUNNING
    assert report["verify"]["failure_stage"] == "live_host"
    assert report["checks"]["host_matrix"]["success"] is True
    assert report["checks"]["live_host"]["success"] is False
    assert report["_exit_code"] == doctor.EXIT_VERIFY


def test_live_host_is_preferred_over_the_installed_version():
    """A running SketchUp is ground truth; a stale profile must not outrank it."""
    _installed("2021.0", 2021)
    _live("2026.0")

    report = doctor.doctor_report("doctor")

    assert report["checks"]["host_matrix"]["source"] == "live_host"
    assert report["checks"]["host_matrix"]["version"] == "2026.0"
    assert report["checks"]["live_host"]["ruby_version"] == "3.2.2"


def test_two_digit_build_line_is_folded_onto_the_product_year():
    _live("26.0.575")

    report = doctor.doctor_report("doctor")

    assert report["checks"]["host_matrix"]["product_year"] == 2026
    assert report["checks"]["host_matrix"]["success"] is True


def test_missing_required_api_symbol_fails_the_doctor():
    _live()
    probe = _BRIDGE_STATE["probe"]
    probe[0]["present"] = False

    report = doctor.doctor_report("doctor")

    assert report["_exit_code"] == doctor.EXIT_VERIFY
    assert report["verify"]["failure_stage"] == "api_surface"
    assert report["checks"]["api_surface"]["missing"]
    assert report["checks"]["api_surface"]["missing"][0]["present"] is False


def test_empty_api_probe_is_unverified_not_healthy():
    """An unanswered probe must never be read as a healthy one."""
    _live()
    _BRIDGE_STATE["probe"] = []

    report = doctor.doctor_report("doctor")

    assert report["verify"]["failure_stage"] == "api_surface"
    assert all(item["unverified"] for item in report["checks"]["api_surface"]["missing"])


def test_bridge_error_is_recorded_not_swallowed():
    from meshy_dcc_sketchup.bridge import BridgeError

    _installed("2019.0", 2019)
    _BRIDGE_STATE.update(runtime=None, probe=[], error=BridgeError("connection refused"))

    report = doctor.doctor_report("doctor")

    assert report["checks"]["live_host"]["success"] is False
    assert "connection refused" in report["checks"]["live_host"]["error"]
    # The installed 2019 host still governs the verdict.
    assert report["error_code"] == doctor.ERROR_HOST_TOO_OLD


def test_invalid_bridge_port_fails_at_configuration():
    import os

    from meshy_dcc_sketchup import bridge as bridge_module

    os.environ["MESHY_DCC_SKETCHUP_BRIDGE_PORT"] = "not-a-port"
    try:
        report = doctor.doctor_report("doctor")
    finally:
        del os.environ["MESHY_DCC_SKETCHUP_BRIDGE_PORT"]

    assert report["_exit_code"] == doctor.EXIT_PREFLIGHT
    assert report["verify"]["failure_stage"] == "configuration"
    assert report["checks"]["configuration"]["success"] is False
    assert bridge_module  # imported for the exception type used above


def test_core_below_the_floor_fails_before_host_discovery(monkeypatch):
    monkeypatch.setattr(doctor, "running_core_version", "0.1.9", raising=False)
    _live()

    report = doctor.doctor_report("doctor")

    assert report["_exit_code"] == doctor.EXIT_PREFLIGHT
    assert report["verify"]["failure_stage"] == "core"
    assert report["checks"]["core"]["success"] is False
    assert "0.2.0" in report["verify"]["failure_reason"]


def test_doctor_verb_is_echoed_into_the_report():
    _live()
    report = doctor.doctor_report("verify")

    assert report["verb"] == "verify"


def test_contract_block_exposes_the_evidence_level():
    _live()
    report = doctor.doctor_report("doctor")

    contract = report["checks"]["contract"]
    assert contract["evidence_level"] == "contract"
    assert contract["evidence_bound"]["host_level"] == "specific_builds"
    assert contract["mutating_tools"]
    assert contract["read_only_tools"]


@pytest.mark.parametrize(
    ("system", "machine", "expected"),
    [
        ("Darwin", "arm64", "host"),
        ("Darwin", "x86_64", "contract"),
        ("Windows", "AMD64", "contract"),
    ],
)
def test_doctor_uses_the_platform_of_the_live_host(monkeypatch, system, machine, expected):
    monkeypatch.setattr(platform, "system", lambda: system)
    monkeypatch.setattr(platform, "machine", lambda: machine)
    _live("27.0.300")
    report = doctor.doctor_report()

    assert report["checks"]["host_matrix"]["source"] == "live_host"
    assert report["checks"]["contract"]["evidence_level"] == expected


@pytest.mark.parametrize(
    ("version", "installed_platform", "expected"),
    [
        ("27.0.300.1", "windows-x64", "contract"),
        ("27.0.300", "windows-x64", "contract"),
        ("27.0.300", "macos-arm64", "host"),
    ],
)
def test_cli_json_uses_the_installed_host_build_and_platform(
    monkeypatch, capsys, version, installed_platform, expected
):
    from meshy_dcc_sketchup import server

    monkeypatch.setattr(platform, "system", lambda: "Darwin")
    monkeypatch.setattr(platform, "machine", lambda: "arm64")
    _installed(version, platform=installed_platform)

    with pytest.raises(SystemExit) as caught:
        server.main(["doctor", "--json"])

    assert caught.value.code == doctor.EXIT_VERIFY
    host = json.loads(capsys.readouterr().out)["checks"]["host_matrix"]
    assert host["source"] == "installed_host"
    assert host["version"] == version
    assert host["matrix"]["status"] == compat.SUPPORTED
    assert host["matrix"]["evidence_level"] == expected


def test_cli_prints_json_and_exits_with_the_report_code(monkeypatch, capsys):
    from meshy_dcc_sketchup import server as server_module

    _live()
    monkeypatch.setattr(doctor, "SketchupBridge", _FakeBridge)
    monkeypatch.setattr(install_lifecycle, "discover_host_installations", lambda: list(_INSTALLS))

    code = 0
    with pytest.raises(SystemExit) as caught:
        server_module.main(["doctor", "--json"])
    code = caught.value.code
    assert code == doctor.EXIT_OK
    assert json.loads(capsys.readouterr().out)["status"] == "ok"


def test_cli_without_json_prints_a_readable_summary(monkeypatch, capsys):
    from meshy_dcc_sketchup import server as server_module

    _live()
    monkeypatch.setattr(doctor, "SketchupBridge", _FakeBridge)
    monkeypatch.setattr(install_lifecycle, "discover_host_installations", lambda: list(_INSTALLS))

    with pytest.raises(SystemExit) as caught:
        server_module.main(["doctor"])
    assert caught.value.code == doctor.EXIT_OK
    assert "doctor: ok" in capsys.readouterr().out


def test_module_import_is_not_required_for_the_matrix_to_ship():
    """The matrix must be readable without importing the adapter's runtime deps."""
    matrix = json.loads(
        (ROOT / "src" / "meshy_dcc_sketchup" / "compat_matrix.json").read_text(encoding="utf-8")
    )

    assert matrix["host"] == "sketchup"
    assert importlib.util.find_spec("meshy_dcc_sketchup.compat") is not None


def test_doctor_probes_the_optional_pbr_symbols_too(monkeypatch):
    sent = []
    _live()
    original = _FakeBridge.call

    def record(self, method, **params):
        sent.extend(params["symbols"])
        return original(self, method, **params)

    monkeypatch.setattr(_FakeBridge, "call", record)

    report = doctor.doctor_report("doctor")

    assert "Sketchup::Material#metallic_texture=" in sent
    assert "Sketchup::Model#find_entity_by_persistent_id" in sent
    assert report["checks"]["api_surface"]["pbr_supported"] is True
    assert report["checks"]["api_surface"]["pbr_enable_flags"] is True


def test_a_host_without_pbr_is_usable_and_says_so():
    _live("2024.0")
    pbr = {(entry["owner"], entry["symbol"]) for entry in compat.optional_api_surface()}
    _BRIDGE_STATE["probe"] = [
        dict(item, present=(item["owner"], item["symbol"]) not in pbr)
        for item in _BRIDGE_STATE["probe"]
    ]

    report = doctor.doctor_report("doctor")

    assert report["_exit_code"] == doctor.EXIT_OK
    surface = report["checks"]["api_surface"]
    assert (surface["pbr_supported"], surface["pbr_enable_flags"]) == (False, False)
    assert surface["missing"] == []
    assert {item["symbol"] for item in surface["optional_missing"]} >= {
        "metallic_texture=",
        "workflow",
    }


@pytest.mark.parametrize("release", ["2025.0.0", "2025.0.1"])
def test_pbr_without_the_enable_setters_is_still_supported(release):
    # normal_enabled= and ao_enabled= arrived in 2025.0.2; before it the
    # texture alone turns normal and AO mapping on.
    _live(release)
    later = {("Sketchup::Material", "normal_enabled="), ("Sketchup::Material", "ao_enabled=")}
    _BRIDGE_STATE["probe"] = [
        dict(item, present=(item["owner"], item["symbol"]) not in later)
        for item in _BRIDGE_STATE["probe"]
    ]

    surface = doctor.doctor_report("doctor")["checks"]["api_surface"]

    assert (surface["pbr_supported"], surface["pbr_enable_flags"]) == (True, False)
    assert {item["symbol"] for item in surface["optional_missing"]} == {
        "normal_enabled=",
        "ao_enabled=",
    }


def test_a_missing_non_pbr_optional_symbol_does_not_hide_pbr():
    _live()
    _BRIDGE_STATE["probe"] = [
        dict(item, present=item["symbol"] != "include_in_animation=")
        for item in _BRIDGE_STATE["probe"]
    ]

    surface = doctor.doctor_report("doctor")["checks"]["api_surface"]

    assert surface["pbr_supported"] is True
    assert [item["symbol"] for item in surface["optional_missing"]] == ["include_in_animation="]
