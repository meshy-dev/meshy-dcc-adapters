"""The FBX exporter keeps its options between calls, including failed calls."""

from __future__ import annotations

import shlex
from unittest.mock import MagicMock

import pytest
from conftest import load_and_call_with_mel


class ExportMel:
    def __init__(self, output, failure=""):
        self.output = output
        self.failure = failure
        self.settings = {
            # A previous export left animation-only output and disabled deformers.
            "FBXExportAnimationOnly": 1,
            "FBXExportSkins": 0,
            "FBXExportShapes": 0,
            'FBXProperty "Export|IncludeGrp|Animation"': 0,
            'FBXProperty "Export|IncludeGrp|Animation|Deformation"': 0,
            'FBXProperty "Export|AdvOptGrp|UnitsGrp|DynamicScaleConversion"': 0,
            "FBXExportBakeComplexAnimation": "false",
            "FBXExportBakeComplexStart": 8,
            "FBXExportBakeComplexEnd": 120,
            "FBXExportBakeComplexStep": 3,
            "FBXExportUpAxis": "z",
            "FBXExportFileVersion": "FBX201300",
            "FBXExportInAscii": True,
            "FBXExportCameras": False,
            "FBXExportLights": False,
            "FBXExportConstraints": False,
            "FBXExportSmoothingGroups": False,
            "FBXExportTriangulate": True,
            "FBXExportInstances": True,
            "FBXExportTangents": True,
            "FBXExportSmoothMesh": False,
            "FBXExportEmbeddedTextures": True,
        }
        self.writes = []
        self.exported = None

    def eval(self, command):
        name, *args = shlex.split(command)
        if name == "FBXProperty":
            name += ' "' + args.pop(0) + '"'
        if name == "FBXExport":
            self.exported = dict(self.settings)
            if self.failure == "export":
                raise RuntimeError("write failed")
            if self.failure != "missing":
                self.output.write_bytes(b"" if self.failure == "empty" else b"FBX")
            return
        if args == ["-q"]:
            if name == "FBXExportFileVersion" and self.failure == "query":
                raise RuntimeError("unsupported")
            return self.settings[name]
        self.writes.append(name)
        if name == "FBXResetExport":
            self.settings["unrelated"] = True
            return
        if name == "FBXExportLights" and self.failure == "option" and args[-1] == "true":
            raise RuntimeError("cannot set lights")
        if name == "FBXExportCameras" and self.failure == "restore" and self.exported:
            return
        assert args[:-1] == ([] if name == "FBXExportUpAxis" else ["-v"])
        value = args[-1]
        if type(self.settings[name]) is bool:
            assert value in ("true", "false", "0", "1")
            value = value in ("true", "1")
        elif type(self.settings[name]) is int:
            value = int({"true": "1", "false": "0"}.get(value, value))
        self.settings[name] = value


def export(mel, **kwargs):
    cmds = MagicMock()
    cmds.playbackOptions.side_effect = lambda **kw: 12 if kw.get("minTime") else 42
    return load_and_call_with_mel("maya-geometry/scripts/export_fbx.py", cmds, mel, path=str(mel.output), **kwargs)


@pytest.mark.parametrize("failure", ["", "query", "option", "export", "missing", "empty"])
def test_export_restores_every_option_on_exit(tmp_path, failure):
    mel = ExportMel(tmp_path / "out.fbx", failure)
    saved = dict(mel.settings)
    result = export(mel, up_axis="y", fbx_version="FBX202000")
    assert result["success"] is (not failure), result
    assert mel.settings == saved
    if failure == "query":
        assert not mel.writes
    if not failure:
        assert mel.exported["FBXExportAnimationOnly"] == 0
        assert mel.exported["FBXExportSkins"] == mel.exported["FBXExportShapes"] == 1
        assert mel.exported['FBXProperty "Export|IncludeGrp|Animation"'] == 1
        assert mel.exported['FBXProperty "Export|IncludeGrp|Animation|Deformation"'] == 1
        assert mel.exported['FBXProperty "Export|AdvOptGrp|UnitsGrp|DynamicScaleConversion"'] == 1
        assert mel.exported["FBXExportBakeComplexStart"] == 12
        assert mel.exported["FBXExportBakeComplexEnd"] == 42
        assert mel.exported["FBXExportInAscii"] is False
        assert mel.exported["FBXExportUpAxis"] == "y"
        assert mel.exported["FBXExportFileVersion"] == "FBX202000"
        assert "FBXExportUpAxis" in result["context"]["applied_options"]


def test_export_restoration_is_checked_and_continues_after_rejection(tmp_path, caplog):
    mel = ExportMel(tmp_path / "out.fbx", "restore")
    saved = dict(mel.settings)
    result = export(mel, bake_animation=False)
    assert result["success"], result
    assert "FBXExportCameras" in caplog.text
    assert mel.settings == dict(saved, FBXExportCameras=True)
    assert "FBXExportBakeComplexStart" not in mel.writes
    assert mel.exported["FBXExportFileVersion"] == "FBX202000"


def test_invalid_export_parameters_leave_maya_alone(tmp_path):
    mel = ExportMel(tmp_path / "out.fbx")
    assert not export(mel, up_axis="x")["success"]
    assert not mel.writes


def test_consecutive_exports_do_not_reuse_the_previous_format_or_range(tmp_path):
    mel = ExportMel(tmp_path / "out.fbx")
    before = dict(mel.settings)
    assert export(mel, ascii=True, start_frame=0, end_frame=5)["success"]
    assert mel.exported["FBXExportInAscii"] is True
    assert mel.exported["FBXExportBakeComplexStart"] == 0
    assert mel.settings == before
    assert export(mel, ascii=False)["success"]
    assert mel.exported["FBXExportInAscii"] is False
    assert mel.exported["FBXExportBakeComplexStart"] == 12
    assert mel.settings == before


@pytest.mark.parametrize("previous", [None, "", 0])
def test_export_does_not_change_an_unreadable_file_version(tmp_path, previous):
    mel = ExportMel(tmp_path / "out.fbx")
    mel.settings["FBXExportFileVersion"] = previous
    result = export(mel, fbx_version="FBX202000")
    assert not result["success"]
    assert not mel.writes
    assert mel.exported is None


@pytest.mark.parametrize("version", [None, "FBX201400"])
def test_export_version_is_independent_of_the_previous_preset(tmp_path, version):
    mel = ExportMel(tmp_path / "out.fbx")
    before = dict(mel.settings)
    result = export(mel, **({"fbx_version": version} if version else {}))
    assert result["success"], result
    assert mel.exported["FBXExportFileVersion"] == (version or "FBX202000")
    assert result["context"]["applied_options"]["FBXExportFileVersion"] == mel.exported["FBXExportFileVersion"]
    assert mel.settings == before
