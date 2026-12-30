"""Tests for installing the built app; nothing is built and /Applications is never touched."""

import importlib.util
import plistlib
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).parent.parent / "scripts/build_macos_app.py"
spec = importlib.util.spec_from_file_location("build_macos_app", SCRIPT)
build = importlib.util.module_from_spec(spec)
spec.loader.exec_module(build)


def bundle(path, content, identifier=build.BUNDLE_ID):
    (path / "Contents/MacOS").mkdir(parents=True)
    (path / "Contents/MacOS/MacDev").write_text(content)
    (path / "Contents/Info.plist").write_bytes(plistlib.dumps({"CFBundleIdentifier": identifier}))
    return path


def binary(path):
    return (path / "Contents/MacOS/MacDev").read_text()


@pytest.fixture
def apps(tmp_path, monkeypatch):
    """A new build, an Applications folder, and a settable list of running programs."""
    running = []
    monkeypatch.setattr(
        build.subprocess, "run", lambda command, **_: subprocess.CompletedProcess(command, 0, "\n".join(running), "")
    )
    (tmp_path / "Applications").mkdir()
    return bundle(tmp_path / "build.app", "new"), tmp_path / "Applications/MacDev.app", running


def test_installs_and_replaces(apps):
    app, destination, _ = apps
    build.install_app(app, destination)
    (destination / "Contents/stale").touch()
    build.install_app(app, destination)
    assert binary(destination) == "new"
    assert not (destination / "Contents/stale").exists()
    assert list(destination.parent.iterdir()) == [destination]


def test_refuses_open_or_foreign_app(apps):
    app, destination, running = apps
    bundle(destination, "old")
    running.append(str(destination / "Contents/MacOS/MacDev"))
    with pytest.raises(ValueError, match="MacDev is open"):
        build.install_app(app, destination)
    assert binary(destination) == "old"
    other = bundle(destination.parent / "Other.app", "other", identifier="com.example.other")
    with pytest.raises(ValueError, match="is not MacDev"):
        build.install_app(app, other)
    assert binary(other) == "other"


def test_failed_swap_puts_old_app_back(apps, monkeypatch):
    app, destination, _ = apps
    bundle(destination, "old")
    rename = Path.rename

    def failing(self, target):
        if self.name == "new.app":
            raise OSError("disk problem")
        return rename(self, target)

    monkeypatch.setattr(Path, "rename", failing)
    with pytest.raises(OSError, match="disk problem"):
        build.install_app(app, destination)
    assert binary(destination) == "old"
