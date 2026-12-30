"""Tests for macdev.jobs, against a stand-in for launchd."""

import json
import plistlib
import subprocess
from pathlib import Path
from unittest import mock

import pytest
from click.testing import CliRunner

from macdev import jobs
from macdev.api import api
from macdev.cli import cli


class FakeLaunchd:
    def __init__(self):
        self.loaded: dict[str, dict] = {}
        self.calls: list[str] = []
        self.fail_bootstrap = 0
        self.output = "\tstate = not running\n\tlast exit code = (never exited)\n"

    def __call__(self, *arguments, check=True):
        action, name = arguments[0], arguments[-1].rsplit("/", 1)[-1].removesuffix(".plist")
        code, output = 0, ""
        if action == "print":
            code, output = (0, self.output) if name in self.loaded else (113, "")
        else:
            self.calls.append(action)
        if action == "bootstrap":
            if self.fail_bootstrap:
                self.fail_bootstrap -= 1
                raise RuntimeError("Bootstrap failed: 5: Input/output error")
            self.loaded[name] = plistlib.loads(Path(arguments[-1]).read_bytes())
        elif action == "bootout":
            del self.loaded[name]
        return subprocess.CompletedProcess(arguments, code, output, "")


@pytest.fixture
def launchd(no_real_jobs, monkeypatch):
    fake = FakeLaunchd()
    monkeypatch.setattr("macdev.jobs._launchctl", fake)
    return fake


@pytest.fixture
def project(tmp_path, monkeypatch):
    """A Symfony-like project whose site uses PHP 8.4, with 8.2 also installed."""
    brew = tmp_path / "brew"
    servers = tmp_path / "servers"
    folder = tmp_path / "app"
    for directory in (servers, folder / "public", folder / "bin", folder / "src"):
        directory.mkdir(parents=True)
    for version in ("8.2", "8.4"):
        binary = brew / f"opt/php@{version}/bin/php"
        binary.parent.mkdir(parents=True)
        binary.touch()
    (folder / "bin/console").write_text("#!/usr/bin/env php\n<?php\n")
    (folder / "bin/task").write_text("#!/bin/sh\necho hi\n")
    (servers / "app.test.conf").write_text(
        f'server {{\n server_name app.test;\n root "{folder}/public";\n fastcgi_pass "127.0.0.1:9084";\n}}\n'
    )
    monkeypatch.setattr("macdev.jobs.BREW", brew)
    monkeypatch.setattr("macdev.php.BREW", brew)
    monkeypatch.setattr("macdev.php._version_from_binary", lambda path: path.parts[-3].removeprefix("php@"))
    monkeypatch.setattr("macdev.php.get_installed_versions", lambda: ["8.2", "8.4"])
    monkeypatch.setattr("macdev.php.get_fpm_socket", lambda version: f"127.0.0.1:90{version.replace('.', '')}")
    for module in ("jobs", "php"):
        monkeypatch.setattr(f"macdev.{module}.NGINX_SERVERS_DIR", servers)
    monkeypatch.setattr("macdev.cli.check_requirements", lambda: None)
    return folder


def php(project, version):
    return str(project.parent / f"brew/opt/php@{version}/bin/php")


def run(*arguments):
    return CliRunner().invoke(cli, ["job", *arguments])


def add_worker(project, *options):
    result = run("add", "scheduler", "--worker", "--dir", str(project), *options, "--", "bin/console", "consume", "-vv")
    assert result.exit_code == 0, result.output


def switch_site(project, version):
    conf = project.parent / "servers/app.test.conf"
    conf.write_text(conf.read_text().replace("9084", f"90{version.replace('.', '')}"))


def test_worker_runs_console_with_site_php_from_project_root(project, launchd):
    add_worker(project / "src")
    loaded = launchd.loaded["dev.macdev.job.scheduler"]
    assert loaded["ProgramArguments"] == [php(project, "8.4"), "bin/console", "consume", "-vv"]
    assert loaded["WorkingDirectory"] == str(project.resolve())
    assert loaded["KeepAlive"] is True
    assert "StartCalendarInterval" not in loaded
    assert loaded["EnvironmentVariables"]["PATH"].startswith(str(Path(php(project, "8.4")).parent))


def test_cron_job_is_scheduled_and_listed(project, launchd):
    result = run("add", "cleanup", "--cron", "0 3 * * *", "--dir", str(project), "--", "php", "bin/console", "x")
    assert result.exit_code == 0, result.output
    loaded = launchd.loaded["dev.macdev.job.cleanup"]
    assert loaded["StartCalendarInterval"] == [{"Hour": 3, "Minute": 0}]
    assert loaded["ProgramArguments"] == [php(project, "8.4"), "bin/console", "x"]
    assert "KeepAlive" not in loaded
    assert "RunAtLoad" not in loaded
    output = run("list").output
    assert "scheduled" in output
    assert "0 3 * * *" in output


def test_other_programs_become_absolute(project, launchd):
    job = jobs.build_job("a", ["bin/task"], project, cron=None)
    assert job.definition["ProgramArguments"] == [str(project.resolve() / "bin/task")]
    job = jobs.build_job("a", ["sh", "-c", "php x && y"], project, cron=None)
    assert job.definition["ProgramArguments"][0].endswith("/sh")
    assert job.environment["PATH"].startswith(str(Path(php(project, "8.4")).parent))


@pytest.mark.parametrize(
    ("arguments", "message"),
    [
        (["Bad Name", "--worker"], "Use a job name"),
        (["a/../b", "--worker"], "Use a job name"),
        (["a"], "Choose either"),
        (["a", "--worker", "--cron", "@daily"], "Choose either"),
        (["a", "--cron", "nope"], "Use five cron fields"),
        (["a", "--worker", "--php", "7.4"], "not installed"),
    ],
)
def test_add_rejects_bad_input_without_side_effects(project, launchd, arguments, message):
    result = run("add", *arguments, "--dir", str(project), "--", "bin/console")
    assert result.exit_code != 0
    assert message in result.output
    assert not jobs.job_names()
    assert launchd.calls == []


def test_add_reports_missing_script_and_site(project, launchd, tmp_path):
    assert "does not exist" in run("add", "a", "--worker", "--dir", str(project), "--", "bin/nope").output
    (tmp_path / "other").mkdir()
    assert (
        "Choose a version with --php"
        in run("add", "a", "--worker", "--dir", str(tmp_path / "other"), "--", "php", "x.php").output
    )


def test_duplicate_name_is_refused(project, launchd):
    add_worker(project)
    result = run("add", "scheduler", "--worker", "--dir", str(project), "--", "bin/task")
    assert "already exists" in result.output
    assert launchd.calls == ["bootstrap"]


def test_failed_add_leaves_no_file(project, launchd):
    launchd.fail_bootstrap = 1
    result = run("add", "a", "--worker", "--dir", str(project), "--", "bin/task")
    assert result.exit_code == 1
    assert "Bootstrap failed" in result.output
    assert not jobs.job_names()


def test_stop_survives_login_and_start_reloads(project, launchd):
    add_worker(project)
    assert run("stop", "scheduler").exit_code == 0
    assert jobs.read_job("scheduler").stopped
    assert not launchd.loaded
    assert "already stopped" in run("stop", "scheduler").output
    assert "Start it first" in run("run", "scheduler").output
    assert run("start", "scheduler").exit_code == 0
    assert "Disabled" not in launchd.loaded["dev.macdev.job.scheduler"]


def test_run_and_restart(project, launchd):
    add_worker(project)
    launchd.output = "\tstate = running\n\tpid = 42\n\tlast exit code = 3\n"
    assert jobs.read_state("scheduler") == jobs.JobState(loaded=True, pid=42, last_exit="3")
    assert "already running" in run("run", "scheduler").output
    assert run("restart", "scheduler").exit_code == 0
    assert launchd.calls[-1] == "kickstart"


def test_remove(project, launchd):
    add_worker(project)
    assert run("remove", "scheduler", "--yes").exit_code == 0
    assert not jobs.job_names()
    assert not launchd.loaded
    assert "no job named" in run("remove", "scheduler", "--yes").output


def test_jobs_follow_site_php(project, launchd):
    add_worker(project)
    switch_site(project, "8.2")
    assert jobs.sync_php() == (["scheduler"], None)
    loaded = launchd.loaded["dev.macdev.job.scheduler"]
    assert loaded["ProgramArguments"][0] == php(project, "8.2")
    assert "php@8.4" not in loaded["EnvironmentVariables"]["PATH"]
    assert jobs.sync_php() == ([], None)


def test_fixed_php_and_stopped_state_survive_a_switch(project, launchd):
    add_worker(project, "--php", "8.4")
    result = run("add", "other", "--worker", "--dir", str(project), "--", "bin/console")
    assert result.exit_code == 0, result.output
    run("stop", "other")
    switch_site(project, "8.2")
    assert jobs.sync_php() == (["other"], None)
    assert jobs.read_job("scheduler").php == "8.4"
    assert jobs.read_job("other").stopped
    assert "dev.macdev.job.other" not in launchd.loaded


def test_failed_sync_restores_job_and_only_warns(project, launchd):
    add_worker(project)
    before = jobs.read_job("scheduler").path.read_bytes()
    switch_site(project, "8.2")
    launchd.fail_bootstrap = 1
    updated, warning = jobs.sync_php()
    assert updated == []
    assert "scheduler could not follow" in warning
    assert jobs.read_job("scheduler").path.read_bytes() == before
    assert "dev.macdev.job.scheduler" in launchd.loaded


def test_php_switch_commands_move_jobs(project, launchd, monkeypatch):
    add_worker(project)
    monkeypatch.setattr("macdev.php.fpm_accepts", lambda address, timeout=1.0: True)
    with mock.patch("macdev.nginx.validate_and_reload"):
        result = CliRunner().invoke(cli, ["php", "switch", "8.2", "--domain", "app.test"])
        assert result.exit_code == 0, result.output
        assert "job scheduler" in result.output
        assert jobs.read_job("scheduler").php == "8.2"
        result = CliRunner().invoke(api, ["switch-php", "--site", "app.test", "--version", "8.4"])
        assert result.exit_code == 0, result.output
    assert jobs.read_job("scheduler").php == "8.4"


def test_oversized_log_is_moved_before_loading(project, launchd, monkeypatch):
    monkeypatch.setattr("macdev.jobs.MAX_LOG_BYTES", 3)
    jobs.LOG_DIR.mkdir(parents=True)
    (jobs.LOG_DIR / "scheduler.log").write_text("12345")
    add_worker(project)
    assert (jobs.LOG_DIR / "scheduler.log.1").read_text() == "12345"


def test_unreadable_job_is_listed_not_fatal(project, launchd):
    jobs.LAUNCH_AGENTS.mkdir(parents=True)
    (jobs.LAUNCH_AGENTS / "dev.macdev.job.broken.plist").write_text("nope")
    result = run("list")
    assert result.exit_code == 0
    assert "broken" in result.output


def call_api(*arguments):
    result = CliRunner().invoke(api, list(arguments))
    return json.loads(result.output)


def save(project, name="cleanup", command="bin/console app:clean 'a b'", *options):
    return call_api("job-save", "--name", name, "--command", command, "--directory", str(project), *options)


def test_api_creates_lists_and_edits(project, launchd):
    assert call_api("jobs")["data"] == {"jobs": []}
    job = save(project, "cleanup", "bin/console app:clean 'a b'", "--cron", "0 3 * * *")["data"]["jobs"][0]
    assert job["state"] == "scheduled"
    assert job["command"] == "php bin/console app:clean 'a b'"
    assert job["next_run"].endswith("Z")
    assert job["follows_site"] is True
    assert job["log"]["exists"] is False

    # Saving what the editor shows must not change the job, and a stopped job stays stopped.
    before = plistlib.loads(Path(job["config_path"]).read_bytes())
    same = save(project, "cleanup", job["command"], "--cron", job["cron"], "--revision", job["revision"])
    assert same["ok"], same
    assert plistlib.loads(Path(job["config_path"]).read_bytes()) == before
    stopped = call_api("job-action", "--name", "cleanup", "--action", "stop")["data"]["jobs"][0]
    assert (stopped["state"], stopped["next_run"]) == ("stopped", None)
    edited = save(project, "cleanup", "bin/task", "--revision", stopped["revision"])["data"]["jobs"][0]
    assert (edited["state"], edited["cron"]) == ("stopped", None)
    assert edited["command"].endswith("/bin/task")
    assert not launchd.loaded


def test_api_rejects_stale_duplicate_and_shell_syntax(project, launchd):
    revision = save(project)["data"]["jobs"][0]["revision"]
    assert "already exists" in save(project)["error"]
    call_api("job-action", "--name", "cleanup", "--action", "stop")
    assert "changed since it was opened" in save(project, "cleanup", "bin/task", "--revision", revision)["error"]
    assert "needs a shell" in save(project, "b", "bin/task && bin/task")["error"]
    assert "Check the quotes" in save(project, "b", "bin/task 'x")["error"]
    assert jobs.job_names() == ["cleanup"]


def test_api_reads_log_and_removes(project, launchd):
    save(project)
    assert call_api("job-log", "--name", "cleanup")["data"]["exists"] is False
    jobs.LOG_DIR.mkdir(parents=True, exist_ok=True)
    (jobs.LOG_DIR / "cleanup.log").write_text("one\ntwo\nthree\n")
    assert call_api("job-log", "--name", "cleanup", "--lines", "2")["data"]["lines"] == ["two", "three"]
    assert call_api("job-action", "--name", "cleanup", "--action", "remove")["data"] == {"jobs": []}


def test_api_describes_unreadable_job(project, launchd):
    jobs.LAUNCH_AGENTS.mkdir(parents=True)
    (jobs.LAUNCH_AGENTS / "dev.macdev.job.broken.plist").write_text("nope")
    job = call_api("jobs")["data"]["jobs"][0]
    assert job["state"] == "unreadable"
    assert job["error"]
