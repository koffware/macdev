"""Guards shared by every test."""

import pytest


@pytest.fixture(autouse=True)
def no_real_jobs(tmp_path_factory, monkeypatch):
    """Keep tests away from this Mac's LaunchAgents, launchd, and job logs."""
    home = tmp_path_factory.mktemp("jobs")
    monkeypatch.setattr("macdev.jobs.LAUNCH_AGENTS", home / "LaunchAgents")
    monkeypatch.setattr("macdev.jobs.LOG_DIR", home / "logs")

    def blocked(*arguments, check=True):
        raise AssertionError(f"Unexpected launchctl call: {arguments}")

    monkeypatch.setattr("macdev.jobs._launchctl", blocked)
