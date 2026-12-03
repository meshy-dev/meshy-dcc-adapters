from pathlib import Path

ROOT = Path(__file__).parents[1]


def test_install_runbook_covers_the_agent_contract():
    runbook = (ROOT / "install.md").read_text(encoding="utf-8")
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
        assert heading in runbook
    for verb in ("install", "status", "verify", "uninstall", "upgrade"):
        assert f"meshy-dcc-sketchup {verb}" in runbook
    for flag in ("--json", "--yes", "--dry-run", "--dcc-path", "--python"):
        assert flag in runbook
    assert "Windows" in runbook
    assert "macOS" in runbook
    assert "Linux" in runbook
    assert "server_path.txt" in runbook
    assert "sketchup-bootstrap-errors.jsonl" in runbook
    assert "[Install and lifecycle runbook](install.md)" in (ROOT / "README.md").read_text(
        encoding="utf-8"
    )
