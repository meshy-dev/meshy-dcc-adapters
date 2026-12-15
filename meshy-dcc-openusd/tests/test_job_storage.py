"""Storage options must match the installed Core wheel."""

import pytest
from meshy_dcc_core import _core


@pytest.mark.parametrize("source", ["default", "global", "global_empty"])
def test_job_storage(source, monkeypatch, tmp_path, caplog):
    from meshy_dcc_openusd.server import OpenUsdMcpServer

    db = str(tmp_path / "history.db")
    monkeypatch.delenv("MESHY_DCC_JOB_STORAGE_PATH", raising=False)
    if source in ("global", "global_empty"):
        monkeypatch.setenv("MESHY_DCC_JOB_STORAGE_PATH", db if source == "global" else "")

    server = OpenUsdMcpServer()
    path = server._config.job_storage_path
    enabled = _core.job_persistence_feature_enabled()
    if enabled:
        if source == "global":
            assert path == db
        else:
            assert path.endswith("-jobs.db")
    else:
        assert path is None
        assert not (tmp_path / "history.db").exists()

    warnings = [r for r in caplog.records if r.levelname == "WARNING" and "job storage path" in r.message]
    ignored = not enabled and source == "global"
    assert len(warnings) == int(ignored)
