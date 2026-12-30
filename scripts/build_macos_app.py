#!/usr/bin/env python3
"""Build a local app bundle using a Python interpreter with Click and Rich."""

import argparse
import json
import os
import plistlib
import shutil
import struct
import subprocess
import sys
import tempfile
from pathlib import Path

# Keep in sync with `platforms` in macos/Package.swift.
MINIMUM_MACOS = "14.0"
BUNDLE_ID = "local.macdev.desktop"
INSTALLED_APP = Path("/Applications/MacDev.app")


def build_icon(source: Path, destination: Path):
    """Package all standard macOS icon sizes from the original artwork."""
    with tempfile.TemporaryDirectory(prefix="macdev-icon-") as temporary:
        chunks = []
        representations = {
            "icp4": 16,
            "icp5": 32,
            "icp6": 64,
            "ic07": 128,
            "ic08": 256,
            "ic09": 512,
            "ic10": 1024,
            "ic11": 32,
            "ic12": 64,
            "ic13": 256,
            "ic14": 512,
        }
        resized = {}
        for kind, size in representations.items():
            if size not in resized:
                output = Path(temporary) / f"{size}.png"
                subprocess.run(
                    ["sips", "-z", str(size), str(size), str(source), "--out", str(output)],
                    check=True,
                    stdout=subprocess.DEVNULL,
                )
                resized[size] = output.read_bytes()
            data = resized[size]
            chunks.append(kind.encode("ascii") + struct.pack(">I", len(data) + 8) + data)
        # Modern ICNS stores length-prefixed PNG representations, including Retina sizes.
        payload = b"".join(chunks)
        destination.write_bytes(b"icns" + struct.pack(">I", len(payload) + 8) + payload)


def check_installable(destination: Path):
    """Refuse to replace an app that is open, or anything that is not MacDev."""
    if destination.is_symlink():
        raise ValueError(f"{destination} is a link. Remove it first.")
    if not destination.exists():
        return
    try:
        identifier = plistlib.loads((destination / "Contents/Info.plist").read_bytes()).get("CFBundleIdentifier")
    except (OSError, ValueError, plistlib.InvalidFileException):
        identifier = None
    if identifier != BUNDLE_ID:
        raise ValueError(f"{destination} is not MacDev, so it was left alone.")
    processes = subprocess.run(["ps", "-axo", "comm="], check=True, capture_output=True, text=True).stdout
    if str(destination / "Contents/MacOS/MacDev") in processes.splitlines():
        raise ValueError("MacDev is open. Quit it (Cmd-Q) and run this again.")


def install_app(app: Path, destination: Path):
    """Copy APP next to DESTINATION, then swap it in; a failed copy leaves the old app in place."""
    check_installable(destination)
    with tempfile.TemporaryDirectory(prefix=".macdev-install-", dir=destination.parent) as temporary:
        staged = Path(temporary) / "new.app"
        previous = Path(temporary) / "previous.app"
        shutil.copytree(app, staged, symlinks=True)
        if destination.exists():
            destination.rename(previous)
        try:
            staged.rename(destination)
        except OSError:
            if previous.exists():
                previous.rename(destination)
            raise


def parse_arguments(root: Path) -> tuple[argparse.Namespace, str]:
    """The options and the backend interpreter; exits with a message if either cannot work."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--python",
        default=None,
        help="Backend Python interpreter (defaults to the project .venv if present, else this Python).",
    )
    parser.add_argument(
        "--disable-swift-sandbox",
        action="store_true",
        help="For environments that cannot run SwiftPM's nested build sandbox.",
    )
    parser.add_argument(
        "--install",
        action="store_true",
        help=f"Also install the built app as {INSTALLED_APP}, replacing an older MacDev there.",
    )
    args = parser.parse_args()
    if args.install:
        try:
            check_installable(INSTALLED_APP)  # before the build, so nobody waits for a refusal
        except ValueError as exc:
            parser.error(str(exc))
    requested = args.python
    if requested is None:
        venv_python = root / ".venv/bin/python"
        requested = str(venv_python) if venv_python.exists() else sys.executable
    python = shutil.which(requested)
    if not python:
        parser.error(f"Python interpreter not found: {requested}")
    # Preserve venv symlinks: resolving them would lose the venv's site-packages.
    python = str(Path(python).absolute())
    if subprocess.run([python, "-c", "import click, rich"], check=False, capture_output=True).returncode != 0:
        parser.error(
            f"{python} cannot import click and rich. Install the backend first "
            "(pip install -e .) or pass --python with an interpreter that has them."
        )
    return args, python


def main():
    root = Path(__file__).resolve().parent.parent
    args, python = parse_arguments(root)
    package = root / "macos"
    environment = os.environ.copy()
    environment.setdefault("CLANG_MODULE_CACHE_PATH", str(package / ".build/clang-cache"))
    environment.setdefault("SWIFTPM_MODULECACHE_OVERRIDE", str(package / ".build/swift-modules"))
    # Link against the installed macOS SDK so AppKit enables the current control
    # appearance, while keeping the package's macOS 14 minimum deployment target.
    # SwiftPM's builder records the deployment target as the SDK version unless
    # the linker is told the real SDK version explicitly.
    sdk = subprocess.check_output(["xcrun", "--sdk", "macosx", "--show-sdk-path"], text=True).strip()
    sdk_version = subprocess.check_output(["xcrun", "--sdk", "macosx", "--show-sdk-version"], text=True).strip()
    linker_platform = ["-platform_version", "macos", MINIMUM_MACOS, sdk_version]
    options = [
        "--package-path",
        str(package),
        "--sdk",
        sdk,
        *(argument for value in linker_platform for argument in ("-Xlinker", value)),
        "-c",
        "release",
        "--cache-path",
        str(package / ".build/cache"),
        "--config-path",
        str(package / ".build/config"),
        "--security-path",
        str(package / ".build/security"),
    ]
    if args.disable_swift_sandbox:
        options.append("--disable-sandbox")
    subprocess.run(["swift", "build", *options], env=environment, check=True)
    binary_directory = subprocess.check_output(
        ["swift", "build", *options, "--show-bin-path"], env=environment, text=True
    ).strip()
    app = root / "build/MacDev.app"
    if app.exists():
        shutil.rmtree(app)
    contents = app / "Contents"
    executable_directory = contents / "MacOS"
    resources = contents / "Resources"
    executable_directory.mkdir(parents=True)
    resources.mkdir()
    shutil.copy2(Path(binary_directory) / "MacDev", executable_directory / "MacDev")
    # AppResources resolves the SwiftPM bundle from the app's standard resources location.
    for bundle in Path(binary_directory).glob("*.bundle"):
        shutil.copytree(bundle, resources / bundle.name)
    build_icon(package / "Sources/MacDev/Resources/AppIcon.png", resources / "MacDev.icns")
    shutil.copytree(
        root / "src/macdev", resources / "backend/macdev", ignore=shutil.ignore_patterns("__pycache__", "*.pyc")
    )
    (resources / "Backend.json").write_text(json.dumps({"pythonExecutable": python}))
    with (contents / "Info.plist").open("wb") as output:
        plistlib.dump(
            {
                "CFBundleExecutable": "MacDev",
                "CFBundleIdentifier": BUNDLE_ID,
                "CFBundleName": "MacDev",
                "CFBundleDisplayName": "MacDev",
                "CFBundlePackageType": "APPL",
                "CFBundleIconFile": "MacDev.icns",
                "CFBundleShortVersionString": "0.1.0",
                "CFBundleVersion": "1",
                "LSMinimumSystemVersion": MINIMUM_MACOS,
                "NSHighResolutionCapable": True,
            },
            output,
        )
    subprocess.run(["codesign", "--force", "--deep", "--sign", "-", str(app)], check=True)
    print(f"Built {app}")
    if args.install:
        try:
            install_app(app, INSTALLED_APP)
        except (OSError, ValueError) as exc:
            sys.exit(f"Could not install the app: {exc}")
        app = INSTALLED_APP
        print(f"Installed {app}")
    print(f"Open it in Finder, or run: open '{app}'")


if __name__ == "__main__":
    main()
