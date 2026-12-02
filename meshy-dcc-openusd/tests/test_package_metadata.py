from __future__ import annotations

import re
from pathlib import Path

import meshy_dcc_openusd

ROOT = Path(__file__).resolve().parents[1]


def test_release_metadata_is_synchronized():
    pyproject = ROOT.joinpath("pyproject.toml").read_text(encoding="utf-8")
    pyproject_version = re.search(r'(?m)^version = "([^"]+)"$', pyproject)

    assert re.fullmatch(r"\d+\.\d+\.\d+", meshy_dcc_openusd.__version__)
    assert pyproject_version is not None
    assert pyproject_version.group(1) == meshy_dcc_openusd.__version__


def test_bundled_skill_files_exist():
    skills_dir = ROOT / "src" / "meshy_dcc_openusd" / "skills"
    for name in ["openusd-project", "openusd-stage", "openusd-validate"]:
        assert skills_dir.joinpath(name, "SKILL.md").exists()
        assert skills_dir.joinpath(name, "tools.yaml").exists()


def test_public_api_exports_server():
    assert meshy_dcc_openusd.SERVER_NAME == "meshy-dcc-openusd"
    assert meshy_dcc_openusd.DEFAULT_PORT == 0
    assert callable(meshy_dcc_openusd.start_server)
