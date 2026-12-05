"""Per-project install and serve for ``meshy-dcc install`` / ``start-instance``."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from meshy_dcc_openusd import cli, project, server
from meshy_dcc_openusd.runtime import RuntimeInfo


def _install(tmp_path: Path, capsys, *, make_project: bool = True, make_sidecar: bool = True):
    proj = tmp_path / "usd-project"
    if make_project:
        proj.mkdir()
    sidecar = tmp_path / "pkg" / "bin" / "meshy-dcc-openusd"
    if make_sidecar:
        sidecar.parent.mkdir(parents=True)
        sidecar.write_text("#!/bin/sh\n", encoding="utf-8")
    code = cli.main(["install-project", str(proj), "--sidecar", str(sidecar)])
    return code, json.loads(capsys.readouterr().out), proj, sidecar


def test_install_project_writes_the_launch_plan(tmp_path, capsys, monkeypatch):
    monkeypatch.setattr("meshy_dcc_openusd.runtime._RUNTIME_INFO", RuntimeInfo(has_pxr=True, version="0.26.8"))
    monkeypatch.setattr(server, "openusd_version", lambda: "26.8")

    code, report, proj, sidecar = _install(tmp_path, capsys)

    assert code == 0 and report["ok"] is True, report
    assert report["openusd"] == {"runtime": "pxr", "version": "26.8"}
    plan_file = proj / ".meshy-dcc" / "launch-plan.json"
    assert report["launch_plan"] == str(plan_file)
    plan = json.loads(plan_file.read_text(encoding="utf-8"))
    assert plan == {
        "schema_version": 1,
        "dcc_type": "openusd",
        "executable": str(sidecar),
        "argv": ["{executable}", "serve", "--project", "{project}"],
    }
    assert (proj / ".meshy-dcc" / ".gitignore").read_text(encoding="utf-8") == "*\n"
    assert sorted(path.name for path in (proj / ".meshy-dcc").iterdir()) == [".gitignore", "launch-plan.json"]


@pytest.mark.parametrize(
    ("contents", "owner"),
    [
        (b'{"schema_version": 1, "dcc_type": "godot", "executable": "/Godot", "argv": ["{executable}"]}\n', "godot"),
        (b"{broken json", "cannot identify"),
        (b"[]", "cannot identify"),
    ],
)
def test_install_project_preserves_a_plan_it_does_not_own(tmp_path, capsys, monkeypatch, contents, owner):
    monkeypatch.setattr("meshy_dcc_openusd.runtime._RUNTIME_INFO", RuntimeInfo(has_pxr=True))
    plan_file = tmp_path / "usd-project" / project.LAUNCH_PLAN
    plan_file.parent.mkdir(parents=True)
    plan_file.write_bytes(contents)

    code, report, _, _ = _install(tmp_path, capsys, make_project=False)

    assert plan_file.read_bytes() == contents
    assert code == 1 and report["ok"] is False
    assert owner in report["error"]
    assert "separate project directory" in report["error"]
    assert list(plan_file.parent.iterdir()) == [plan_file]


def test_install_project_preserves_a_dangling_plan_symlink(tmp_path, capsys, monkeypatch):
    monkeypatch.setattr("meshy_dcc_openusd.runtime._RUNTIME_INFO", RuntimeInfo(has_pxr=True))
    plan_file = tmp_path / "usd-project" / project.LAUNCH_PLAN
    plan_file.parent.mkdir(parents=True)
    target = tmp_path / "missing-plan.json"
    try:
        plan_file.symlink_to(target)
    except OSError as exc:
        pytest.skip(f"symlinks are unavailable: {exc}")

    code, report, _, _ = _install(tmp_path, capsys, make_project=False)

    assert code == 1 and "cannot identify" in report["error"]
    assert plan_file.readlink() == target
    assert not target.exists()


def test_install_project_updates_its_existing_plan(tmp_path, capsys, monkeypatch):
    monkeypatch.setattr("meshy_dcc_openusd.runtime._RUNTIME_INFO", RuntimeInfo(has_pxr=True))
    plan_file = tmp_path / "usd-project" / project.LAUNCH_PLAN
    plan_file.parent.mkdir(parents=True)
    plan_file.write_text('{"dcc_type": "OpenUSD", "executable": "/old/meshy-dcc-openusd"}', encoding="utf-8")

    code, report, _, sidecar = _install(tmp_path, capsys, make_project=False)

    assert code == 0 and report["ok"] is True, report
    plan = json.loads(plan_file.read_text(encoding="utf-8"))
    assert plan["dcc_type"] == "openusd"
    assert plan["executable"] == str(sidecar)


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"make_project": False}, "project is not a directory"),
        ({"make_sidecar": False}, "sidecar not found"),
    ],
)
def test_install_project_refuses_bad_paths(tmp_path, capsys, kwargs, message):
    code, report, proj, _ = _install(tmp_path, capsys, **kwargs)

    assert code == 1 and report["ok"] is False
    assert message in report["error"]
    assert not (proj / ".meshy-dcc").exists()


def test_install_project_needs_the_pxr_runtime(tmp_path, capsys, monkeypatch):
    monkeypatch.setattr("meshy_dcc_openusd.runtime._RUNTIME_INFO", RuntimeInfo(has_pxr=False))

    code, report, proj, _ = _install(tmp_path, capsys)

    assert code == 1 and report["ok"] is False
    assert "pxr" in report["error"]
    assert not (proj / ".meshy-dcc").exists()


class _FakeServer:
    is_running = False
    mcp_url = "http://127.0.0.1:1/mcp"
    gateway_url = None

    def start(self):
        return self


def test_serve_makes_the_project_the_first_root_and_working_directory(tmp_path, monkeypatch):
    proj = tmp_path / "usd-project"
    proj.mkdir()
    downloads = str(tmp_path / "downloads")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv(project.ROOTS_ENV, os.pathsep.join([downloads, str(proj)]))
    started = {}

    def fake_start_server(**kwargs):
        started.update(kwargs)
        return _FakeServer()

    attached = []
    monkeypatch.setattr(cli, "start_server", fake_start_server)
    monkeypatch.setattr(cli, "stop_server", lambda: None)
    monkeypatch.setattr(cli, "attach_safe_stop", lambda srv, stop: attached.append(srv))

    assert cli.main(["serve", "--project", str(proj)]) == 0

    assert started["project_dir"] == str(proj)
    assert os.environ[project.ROOTS_ENV].split(os.pathsep) == [str(proj), downloads]
    assert Path.cwd() == proj.resolve()
    assert len(attached) == 1


def test_serve_refuses_a_missing_project(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(cli, "start_server", lambda **kwargs: pytest.fail("must not start"))

    assert cli.main(["serve", "--project", str(tmp_path / "missing")]) == 1
    assert "project is not a directory" in capsys.readouterr().err


def test_the_registry_reports_the_usd_core_release(monkeypatch):
    pytest.importorskip("pxr")
    from importlib.metadata import version

    expected = version("usd-core")
    assert server.openusd_version() == expected
    assert server.OpenUsdServerOptions().to_core_options().gateway.dcc_version == expected


def test_without_pxr_the_registry_says_text_fallback(monkeypatch):
    from importlib.metadata import PackageNotFoundError

    def missing(name):
        raise PackageNotFoundError(name)

    monkeypatch.setattr(server, "_distribution_version", missing)
    monkeypatch.setattr("meshy_dcc_openusd.runtime._RUNTIME_INFO", RuntimeInfo(has_pxr=False))

    assert server.openusd_version() == "text-fallback"


def test_install_project_keeps_an_existing_gitignore(tmp_path, capsys, monkeypatch):
    monkeypatch.setattr("meshy_dcc_openusd.runtime._RUNTIME_INFO", RuntimeInfo(has_pxr=True, version="0.26.8"))
    proj = tmp_path / "usd-project"
    (proj / ".meshy-dcc").mkdir(parents=True)
    (proj / ".meshy-dcc" / ".gitignore").write_text("receipts/\n", encoding="utf-8")

    code, report, proj, _ = _install(tmp_path, capsys, make_project=False)

    assert code == 0, report
    assert (proj / ".meshy-dcc" / ".gitignore").read_text(encoding="utf-8") == "receipts/\n"


def test_daemon_serve_also_enters_the_project(tmp_path, monkeypatch):
    proj = tmp_path / "usd-project"
    proj.mkdir()
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv(project.ROOTS_ENV, raising=False)
    seen = {}

    def fake_run_daemon(args):
        seen.update(project_dir=args.project_dir, roots=os.environ[project.ROOTS_ENV])
        return 0

    monkeypatch.setattr(cli, "_run_daemon", fake_run_daemon)

    assert cli.main(["serve", "--daemon", "--project", str(proj)]) == 0
    assert seen == {"project_dir": str(proj), "roots": str(proj)}
