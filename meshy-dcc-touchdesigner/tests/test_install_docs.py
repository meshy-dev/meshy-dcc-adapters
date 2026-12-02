from pathlib import Path


def test_install_runbook_publishes_agent_first_lifecycle():
    root = Path(__file__).parents[1]
    text = (root / "install.md").read_text(encoding="utf-8")

    for heading in (
        "## Requirements",
        "## Supported versions",
        "## Agent quick path",
        "## Manual path",
        "## Verify",
        "## Upgrade",
        "## Uninstall",
        "## Troubleshooting",
    ):
        assert heading in text
    for platform in ("Windows", "macOS", "Linux"):
        assert platform in text
    for command in (
        "meshy-dcc-touchdesigner install --dry-run --json",
        "meshy-dcc-touchdesigner install --yes --json",
        "meshy-dcc-touchdesigner status --json",
        "meshy-dcc-touchdesigner verify --json",
        "meshy-dcc-touchdesigner upgrade --yes --json",
        "meshy-dcc-touchdesigner uninstall --yes --json",
    ):
        assert command in text
    assert ".meshy-dcc/receipts/touchdesigner.json" in text
    assert "TouchDesigner is not available for Linux" in text
    assert "meshy-dcc-touchdesigner==0.1.0" not in text


def test_readme_routes_agents_to_the_lifecycle_cli():
    readme = (Path(__file__).parents[1] / "README.md").read_text(encoding="utf-8")

    assert "meshy-dcc-touchdesigner install --dry-run --json" in readme
    assert "meshy-dcc-touchdesigner install --yes --json" in readme
    assert "meshy-dcc-touchdesigner verify --json" in readme
    assert "install.md" in readme
