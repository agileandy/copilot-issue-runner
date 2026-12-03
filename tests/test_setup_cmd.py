"""setup_cmd: the repository's own worktree setup, in place of discovered steps."""

import sys
from pathlib import Path

import pytest

from issue_runner import toolchain
from issue_runner.config import ConfigError, RunnerConfig, load_config, validate_config
from issue_runner.orchestrator import run_issue
from issue_runner.toolchain import ProvisionError
from tests.hardening_support import ISSUE, DemoClient, git, sandbox

PY = sys.executable


def _write_cmd(path: str) -> str:
    return (
        f"{PY} -c \"import os; os.makedirs(os.path.dirname('{path}') or '.', exist_ok=True); "
        f"open('{path}', 'w').write('ok')\""
    )


def test_setup_cmd_loads_from_toml_as_a_string_or_a_list(tmp_path):
    (tmp_path / "runner.toml").write_text('setup_cmd = "make deps"\n')
    assert load_config(tmp_path).setup_cmd == ["make deps"]
    (tmp_path / "runner.toml").write_text('setup_cmd = ["uv venv", "uv pip install x"]\n')
    assert load_config(tmp_path).setup_cmd == ["uv venv", "uv pip install x"]


def test_setup_cmd_must_hold_commands(tmp_path):
    (tmp_path / "runner.toml").write_text("setup_cmd = [1]\n")
    with pytest.raises(ConfigError, match="setup_cmd"):
        validate_config(load_config(tmp_path))


def test_setup_cmd_replaces_discovery_and_prepares_the_worktree(tmp_path, monkeypatch):
    monkeypatch.setattr(toolchain, "provision", lambda *a: pytest.fail("discovery must not run"))
    env, cfg = sandbox(tmp_path, isolated=True, setup_cmd=[_write_cmd(".venv/ran")])
    report = run_issue(cfg, DemoClient(cfg), ISSUE)
    workspace = Path(report.worktree)
    assert (report.done, report.blocked) == (1, 0)
    assert (workspace / ".venv" / "ran").read_text() == "ok"
    assert not (env.repo_dir / ".venv").exists()
    assert git(workspace, "status", "--porcelain") == ""


def test_setup_cmd_runs_even_when_provisioning_is_off(tmp_path):
    _env, cfg = sandbox(
        tmp_path, isolated=True, provision=False, setup_cmd=[_write_cmd(".venv/ran")]
    )
    report = run_issue(cfg, DemoClient(cfg), ISSUE)
    assert (Path(report.worktree) / ".venv" / "ran").exists()


def test_a_failed_setup_cmd_stops_the_run_before_any_model_call(tmp_path):
    _env, cfg = sandbox(
        tmp_path, isolated=True, setup_cmd=[f"{PY} -c \"import sys; sys.exit('no deps here')\""]
    )
    client = DemoClient(cfg)
    with pytest.raises(ProvisionError, match="no deps here"):
        run_issue(cfg, client, ISSUE)
    assert client.roles == []


def test_a_setup_cmd_that_writes_a_tracked_path_is_refused_and_undone(tmp_path):
    env, cfg = sandbox(tmp_path, isolated=True, setup_cmd=[_write_cmd("stray.txt")])
    with pytest.raises(ProvisionError, match="stray.txt.*were undone"):
        run_issue(cfg, DemoClient(cfg), ISSUE)
    workspace = min((env.repo_dir / ".issue-runner" / "worktrees").iterdir())
    assert git(workspace, "status", "--porcelain") == ""


def test_a_failing_setup_cmd_cannot_leave_code_behind_for_a_retry(tmp_path):
    env, cfg = sandbox(tmp_path, isolated=True)
    tracked = git(env.repo_dir, "ls-files").splitlines()[0]
    careless = (
        f"{PY} -c \"open('{tracked}', 'a').write('# setup was here\\n'); "
        "open('stray.txt', 'w').write('x'); import sys; sys.exit('setup broke')\""
    )
    cfg.setup_cmd = [careless]
    with pytest.raises(ProvisionError, match=f"setup broke[\\s\\S]*{tracked}, stray.txt"):
        run_issue(cfg, DemoClient(cfg), ISSUE)
    workspace = min((env.repo_dir / ".issue-runner" / "worktrees").iterdir())
    assert git(workspace, "status", "--porcelain") == ""

    cfg.setup_cmd = [_write_cmd(".venv/ran")]
    report = run_issue(cfg, DemoClient(cfg), ISSUE)
    assert (report.done, report.blocked) == (1, 0)
    assert "setup was here" not in (Path(report.worktree) / tracked).read_text()


def test_discovered_provisioning_that_writes_a_tracked_path_is_refused(tmp_path, monkeypatch):
    def careless(root, commands, timeout):
        (Path(root) / "stray.txt").write_text("oops")

    monkeypatch.setattr(toolchain, "provision", careless)
    _env, cfg = sandbox(tmp_path, isolated=True)
    with pytest.raises(ProvisionError, match="changed files in the run worktree: stray.txt"):
        run_issue(cfg, DemoClient(cfg), ISSUE)


def test_a_setup_cmd_that_cannot_be_parsed_or_started_is_named(tmp_path):
    with pytest.raises(ProvisionError, match="could not be parsed"):
        toolchain.run_setup(tmp_path, ['echo "unterminated'], 5)
    with pytest.raises(ProvisionError, match="could not start"):
        toolchain.run_setup(tmp_path, ["no-such-binary-for-issue-runner"], 5)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX executables")
def test_setup_cmd_never_runs_tools_from_the_callers_activated_venv(tmp_path, monkeypatch):
    def tool(directory: Path, says: str) -> None:
        directory.mkdir(parents=True)
        script = directory / "probe-tool"
        script.write_text(f"#!/bin/sh\necho {says} > probe.txt\n")
        script.chmod(0o755)

    venv = tmp_path / "caller-venv"
    tool(venv / "bin", "caller-venv")
    tool(tmp_path / "elsewhere", "elsewhere")
    monkeypatch.setenv("VIRTUAL_ENV", str(venv))
    monkeypatch.setenv("PATH", f"{venv / 'bin'}:{tmp_path / 'elsewhere'}:{'/usr/bin:/bin'}")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    toolchain.run_setup(workspace, ["probe-tool"], 5)
    assert (workspace / "probe.txt").read_text().strip() == "elsewhere"


def test_validate_config_rejects_a_zero_test_timeout(tmp_path):
    with pytest.raises(ConfigError, match="test_timeout_s must be a positive integer"):
        validate_config(RunnerConfig(repo_dir=tmp_path, test_timeout_s=0))


def test_ticket_regression_paths_load_and_must_map_prefixes_to_commands(tmp_path):
    (tmp_path / "runner.toml").write_text(
        '[ticket_regression_paths]\n"frontend/" = "npm --prefix frontend test"\n'
    )
    assert load_config(tmp_path).ticket_regression_paths == {
        "frontend/": "npm --prefix frontend test"
    }
    (tmp_path / "runner.toml").write_text('[ticket_regression_paths]\n"frontend/" = ""\n')
    with pytest.raises(ConfigError, match="ticket_regression_paths"):
        validate_config(load_config(tmp_path))
