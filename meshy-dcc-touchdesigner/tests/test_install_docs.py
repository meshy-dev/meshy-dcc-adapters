from pathlib import Path

ROOT = Path(__file__).parents[1]


def test_install_runbook_covers_the_package_and_the_execute_dat():
    text = (ROOT / "install.md").read_text(encoding="utf-8")

    for heading in (
        "## Requirements",
        "## Install",
        "## Connect a project",
        "## Verify",
        "## Upgrade",
        "## Uninstall",
        "## Developing the adapter",
        "## Troubleshooting",
    ):
        assert heading in text
    for platform in ("Windows", "macOS", "Linux"):
        assert platform in text
    for command in (
        "meshy-dcc install --dcc-type touchdesigner",
        "bin/meshy-dcc-touchdesigner install --dcc-path",
        "bin/meshy-dcc-touchdesigner status --json",
        "bin/meshy-dcc-touchdesigner verify --json",
        "bin/meshy-dcc-touchdesigner uninstall --yes --json",
    ):
        assert command in text
    for path in (
        ".meshy-dcc/touchdesigner/execute_dat.py",
        ".meshy-dcc/touchdesigner/bootstrap.py",
        ".meshy-dcc/receipts/touchdesigner.json",
    ):
        assert path in text
    assert "Execute DAT" in text and "Start" in text and "Exit" in text
    assert "TouchDesigner is not available for Linux" in text
    assert "pip install meshy-dcc-touchdesigner" not in text


def test_readme_routes_agents_to_the_installer_and_the_import_skill():
    readme = (ROOT / "README.md").read_text(encoding="utf-8")

    assert "meshy-dcc install --dcc-type touchdesigner" in readme
    assert "install.md" in readme
    assert "meshy_touchdesigner__import_model" in readme
    assert "meshy_touchdesigner__inspect_model" in readme
    assert "pip install meshy-dcc-touchdesigner" not in readme
