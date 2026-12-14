import json
from pathlib import Path

from meshy_dcc_unreal.__version__ import __version__

ROOT = Path(__file__).resolve().parents[1]
PLUGIN_DESCRIPTOR = ROOT / "unreal" / "plugin" / "MeshyDccUnreal.uplugin"


def test_plugin_declares_its_editor_module_and_meshy_branding() -> None:
    descriptor = json.loads(PLUGIN_DESCRIPTOR.read_text(encoding="utf-8"))

    assert descriptor["Modules"] == [{"Name": "MeshyDccUnreal", "Type": "Editor", "LoadingPhase": "PostEngineInit"}]
    assert (PLUGIN_DESCRIPTOR.parent / "Source" / "MeshyDccUnreal" / "MeshyDccUnreal.Build.cs").is_file()
    assert descriptor["VersionName"] == __version__
    assert descriptor["CreatedBy"] == "Meshy"
    assert descriptor["CreatedByURL"] == "https://www.meshy.ai"
    required = {entry["Name"] for entry in descriptor["Plugins"] if not entry.get("Optional")}
    assert required == {"PythonScriptPlugin", "EditorScriptingUtilities"}


def test_native_sidecar_uses_plugin_version_and_falls_back_on_early_exit() -> None:
    source = PLUGIN_DESCRIPTOR.parent / "Source" / "MeshyDccUnreal" / "Private" / "MeshyDccUnrealModule.cpp"
    text = source.read_text(encoding="utf-8")
    launch = text[text.index("void StartSidecar(") : text.index("void HandleLine(")]
    assert "Plugin->GetDescriptor().VersionName" in launch
    assert "--adapter-version %s" in launch
    assert launch.index("SidecarCandidates.Add(Override)") < launch.index('TEXT("PATH")')
    windows = launch[launch.index("#if PLATFORM_WINDOWS") : launch.index("#else")]
    assert windows.index('TEXT("PATH")') < windows.index('TEXT("LOCALAPPDATA")')
    assert 'FPaths::Combine(LocalAppData, TEXT("meshy-dcc"), TEXT("bin"))' in windows
    for suffix in ("", ".exe"):
        assert launch.index(f'TEXT("meshy-dcc{suffix}")') < launch.index(f'TEXT("meshy-dcc-server{suffix}")')
    tick = launch[launch.index("bool Tick(") :]
    assert tick.index("!FPlatformProcess::IsProcRunning(Sidecar)") < tick.index("LaunchNextSidecar()")
