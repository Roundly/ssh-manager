"""Install the personal macOS app that opens the local SSH inventory."""
from pathlib import Path
import plistlib
import shutil
import subprocess
import tempfile


PROJECT = Path(__file__).resolve().parent
APP_NAME = "ssh-manager"
BUNDLE_ID = "local.terminal-ssh-manager"
PREVIOUS_APP_NAME = "SSH 连接台.app"
MANAGER_FILES = (
    "app.py", "browser_session.py", "inventory.py", "network_diagnostics.py",
    "ssh_config.py", "ssh_lookup.py", "terminal_setup.py", "launch.command",
)


def build_icon(destination):
    # The opaque artwork fills the system's rounded icon mask on current macOS.
    source = PROJECT / "assets" / "ssh-manager-v3.png"
    with tempfile.TemporaryDirectory(prefix="ssh-manager-icon-") as directory:
        iconset = Path(directory) / "ssh-manager.iconset"
        iconset.mkdir()
        # Let macOS downsample the 64 px representation for small icons.
        for size, scale in ((32, 2), (128, 1), (128, 2), (256, 1), (256, 2), (512, 1), (512, 2)):
            pixels = str(size * scale)
            suffix = "@2x" if scale == 2 else ""
            output = iconset / f"icon_{size}x{size}{suffix}.png"
            subprocess.run(["/usr/bin/sips", "-z", pixels, pixels, str(source),
                            "--out", str(output)], check=True, stdout=subprocess.DEVNULL)
        subprocess.run(["/usr/bin/iconutil", "-c", "icns", str(iconset),
                        "-o", str(destination)], check=True)


def build(bundle):
    contents = bundle / "Contents"
    binary = contents / "MacOS" / "SSHConnectionDesk"
    binary.parent.mkdir(parents=True)
    runtime = contents / "Resources" / "Manager"
    runtime.mkdir(parents=True)
    for file in MANAGER_FILES:
        shutil.copy2(PROJECT / file, runtime / file)
    shutil.copytree(PROJECT / "ui", runtime / "ui")
    build_icon(contents / "Resources" / "ssh-manager.icns")
    localized = contents / "Resources" / "zh-Hans.lproj"
    localized.mkdir()
    with (localized / "Localizable.strings").open("wb") as strings:
        plistlib.dump({
            "Could not open ssh-manager": "无法打开 ssh-manager",
            "The bundled launch script is missing. Reinstall the app from the project directory.":
                "找不到随应用安装的启动脚本。请从项目目录重新安装应用。",
            "The launch script could not start ssh-manager. Run it from the project directory for details.":
                "启动脚本未能打开 ssh-manager。可运行项目目录中的启动脚本查看详情。",
        }, strings)
    with (contents / "Info.plist").open("wb") as plist:
        plistlib.dump({
            "CFBundleDisplayName": APP_NAME,
            "CFBundleDevelopmentRegion": "en",
            "CFBundleExecutable": binary.name,
            "CFBundleIdentifier": BUNDLE_ID,
            "CFBundleIconFile": "ssh-manager.icns",
            "CFBundleInfoDictionaryVersion": "6.0",
            "CFBundleName": APP_NAME,
            "CFBundlePackageType": "APPL",
            "CFBundleShortVersionString": "1.3",
            "CFBundleVersion": "7",
            "LSUIElement": True,
            "NSHighResolutionCapable": True,
            "NSPrincipalClass": "NSApplication",
        }, plist)
    subprocess.run(["/usr/bin/xcrun", "clang", "-fobjc-arc", "-framework", "AppKit",
                    str(PROJECT / "spotlight_launcher.m"), "-o", str(binary)], check=True)
    subprocess.run(["/usr/bin/codesign", "--sign", "-", "--force", str(bundle)], check=True)


def owns_bundle(bundle):
    if not bundle.is_dir() or bundle.is_symlink():
        return False
    try:
        with (bundle / "Contents/Info.plist").open("rb") as plist:
            return plistlib.load(plist).get("CFBundleIdentifier") == BUNDLE_ID
    except (OSError, plistlib.InvalidFileException):
        return False


def install():
    applications = Path.home() / "Applications"
    applications.mkdir(exist_ok=True)
    destination = applications / f"{APP_NAME}.app"
    if (destination.exists() or destination.is_symlink()) and not owns_bundle(destination):
        raise SystemExit(f"已有另一个同名应用，未替换：{destination}")
    legacy = applications / PREVIOUS_APP_NAME
    replacements = [bundle for bundle in (destination, legacy) if owns_bundle(bundle)]

    with tempfile.TemporaryDirectory(prefix=".ssh-launcher-", dir=applications) as directory:
        staging = Path(directory)
        candidate = staging / destination.name
        build(candidate)
        displaced = []
        try:
            for index, bundle in enumerate(replacements):
                archived = staging / f"previous-{index}.app"
                bundle.rename(archived)
                displaced.append((bundle, archived))
            candidate.rename(destination)
        except OSError:
            for bundle, archived in reversed(displaced):
                archived.rename(bundle)
            raise

    subprocess.run(["/usr/bin/mdimport", str(destination)], check=False)
    print(destination)


if __name__ == "__main__":
    install()
