"""Storage options must match the installed Core wheel."""

from pathlib import Path

import pytest
from meshy_dcc_core import _core


@pytest.mark.parametrize("source", ["default", "argument", "empty", "env", "global", "global_empty"])
def test_job_storage(source, monkeypatch, tmp_path, caplog):
    from meshy_dcc_houdini.server import HoudiniMcpServer

    db = str(tmp_path / "history.db")
    monkeypatch.delenv("MESHY_DCC_JOB_STORAGE_PATH", raising=False)
    monkeypatch.delenv("MESHY_DCC_HOUDINI_JOB_STORAGE_PATH", raising=False)
    if source == "env":
        monkeypatch.setenv("MESHY_DCC_HOUDINI_JOB_STORAGE_PATH", db)
    if source in ("global", "global_empty"):
        monkeypatch.setenv("MESHY_DCC_JOB_STORAGE_PATH", db if source == "global" else "")
    argument = {"argument": db, "empty": ""}.get(source)

    server = HoudiniMcpServer(job_storage_path=argument)
    path = server._config.job_storage_path
    enabled = _core.job_persistence_feature_enabled()
    if enabled:
        if source in ("argument", "env"):
            assert path == db
        elif source == "empty":
            assert path == ""
        else:
            assert Path(path).parts[-2:] == ("meshy-dcc-houdini", "jobs.db")
    else:
        assert path is None
        assert not (tmp_path / "history.db").exists()

    warnings = [r for r in caplog.records if r.levelname == "WARNING" and "job storage path" in r.message]
    ignored = not enabled and source in ("argument", "env", "global")
    assert len(warnings) == int(ignored)
