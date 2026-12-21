"""Build the desktop app into a reusable local installation."""

import hashlib
import importlib.util
import os
from pathlib import Path
import shutil
import subprocess
import sys
from urllib.request import urlopen
from zipfile import BadZipFile, ZipFile


ROOT = Path(__file__).resolve().parents[1]
PACKAGE = "MobilePerfMonitor-v1.0.0-windows-x64.zip"
URL = "https://github.com/tpepublic/MobilePerfMonitor/releases/download/v1.0.0/" + PACKAGE
PACKAGE_SHA256 = "dd21a8181b14d5104546164ab70377c21e42eb0c471d85654d72fd94c6045f7c"
# v1.0.0 still uses the original names. Its collector is compatible with the
# renamed source below because the desktop passes both sets of transport keys.
V1_IOS_DIR = "MyPerfdogIOS"
V1_IOS_SHA256 = "03f07d4b849e381b1b54d420dc203f7ff3c72dfa3c6acd6b4bec8eb9fd6b1c00"
IOS_SHA256 = "7f4508ec9ce56eabeb7e1dbbfa804d66e47ace8ecddab2264afad7e42d4da1e8"
IOS_DIR = "MobilePerfMonitorIOS"
ADB = ("adb.exe", "AdbWinApi.dll", "AdbWinUsbApi.dll")
IOS = (IOS_DIR + ".exe", "_internal/python3.dll", "_internal/base_library.zip",
       "_internal/pymobiledevice3/__main__.py",
       "_internal/pytun_pmd3/wintun/bin/amd64/wintun.dll")


def runtime_package(build):
    archive = build / PACKAGE
    # Reuse the verified download from an older installation for offline upgrades.
    if build == ROOT and not archive.is_file() and os.environ.get("LOCALAPPDATA"):
        previous = Path(os.environ["LOCALAPPDATA"]) / "MobilePerfMonitor" / PACKAGE
        if previous.is_file():
            archive = previous
    partial = archive
    if not archive.is_file():
        print("Downloading Android and iOS components from", URL)
        print("For offline use, save the original ZIP as", archive)
        partial = archive.with_suffix(".zip.part")
        with urlopen(URL, timeout=60) as source, partial.open("wb") as out:
            for chunk in iter(lambda: source.read(1024 * 1024), b""):
                out.write(chunk)
                print("\rDownloaded %d MiB" % (out.tell() // (1024 * 1024)), end="", flush=True)
            print()
    digest = hashlib.sha256()
    with partial.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    if digest.hexdigest() != PACKAGE_SHA256:
        raise ValueError("SHA-256 mismatch. Replace the runtime ZIP: %s" % partial)
    if partial != archive:
        partial.replace(archive)
    return archive


def has_files(directory, names):
    paths = (directory / name for name in names)
    return all(path.is_file() and path.stat().st_size for path in paths)


def prepare_runtime(build):
    runtime = build / "runtime"
    helper = runtime / IOS_DIR
    stamp = helper / ".source-sha256"
    source = (ROOT / "src/ios_helper.py").read_bytes().replace(b"\r\n", b"\n")
    wanted = hashlib.sha256(source).hexdigest()
    installed = stamp.read_text(encoding="ascii").strip() if stamp.exists() else IOS_SHA256
    compatible = installed == wanted or (installed == V1_IOS_SHA256 and wanted == IOS_SHA256)
    need_ios = not compatible or not has_files(helper, IOS)
    need_adb = not has_files(runtime, ADB)
    use_prebuilt = need_ios and wanted == IOS_SHA256
    (build / "sessions").mkdir(parents=True, exist_ok=True)

    # Never unpack the old desktop executable, user settings or sessions.
    if need_adb or use_prebuilt:
        print("Preparing runtime files in", runtime)
        with ZipFile(runtime_package(build)) as bundle:
            for member in bundle.infolist():
                if member.is_dir() or not member.filename.startswith("MobilePerfMonitor/"):
                    continue
                name = member.filename.split("/", 1)[1]
                if use_prebuilt and name.startswith(V1_IOS_DIR + "/"):
                    relative = name.split("/", 1)[1]
                    if relative == V1_IOS_DIR + ".exe":
                        relative = IOS[0]
                    name = IOS_DIR + "/" + relative
                elif not ((need_adb and name in ADB) or name.startswith("LICENSES/")):
                    continue
                target = runtime / name
                target.parent.mkdir(parents=True, exist_ok=True)
                with bundle.open(member) as src, target.open("wb") as dst:
                    shutil.copyfileobj(src, dst)

    if need_ios and not use_prebuilt:
        print("Rebuilding the modified iOS helper...")
        env = dict(os.environ, MOBILEPERFMONITOR_BUILD_DIR=str(build))
        if sys.version_info >= (3, 10):
            env.setdefault("IOS_BUILD_PYTHON", sys.executable)
        subprocess.check_call(["powershell.exe", "-NoProfile", "-ExecutionPolicy", "RemoteSigned",
                               "-File", str(ROOT / "scripts/build_ios_helper.ps1")], env=env)
    if not has_files(runtime, ADB) or not has_files(helper, IOS):
        raise RuntimeError("Incomplete Android or iOS runtime in %s" % runtime)
    if need_ios:
        stamp.write_text(V1_IOS_SHA256 if use_prebuilt else wanted, encoding="ascii")
    sample = "examples/sample_session.json"
    if build != ROOT and (not (build / sample).is_file() or
                          (ROOT / sample).read_bytes() != (build / sample).read_bytes()):
        (build / "examples").mkdir(exist_ok=True)
        shutil.copy2(ROOT / sample, build / sample)


def build_python(build):
    if importlib.util.find_spec("PyInstaller"):
        return sys.executable
    env = build / "build" / ("venv-%d.%d" % sys.version_info[:2])
    python = env / "Scripts/python.exe"
    if not python.is_file():
        print("Creating a private build environment in", env)
        subprocess.check_call([sys.executable, "-m", "venv", str(env)])
    if subprocess.call([str(python), "-m", "PyInstaller", "--version"],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL):
        version = "5.13.2" if sys.version_info < (3, 8) else "6.22.3"
        subprocess.check_call([str(python), "-m", "pip", "install",
                               "--disable-pip-version-check", "pyinstaller==" + version])
    return str(python)


def main():
    build = Path(os.environ.get("MOBILEPERFMONITOR_BUILD_DIR") or ROOT).resolve()
    if "--prepare-only" in sys.argv:
        prepare_runtime(build)
        return
    work = build / "build/desktop"
    staging = work / "output"
    # Leave the last usable executable in place until the whole build succeeds.
    subprocess.check_call([build_python(build), "-m", "PyInstaller", "--noconfirm", "--log-level=WARN",
                           "--distpath", str(staging), "--workpath", str(work),
                           str(ROOT / "packaging/MobilePerfMonitor.spec")])
    prepare_runtime(build)
    try:
        (staging / "MobilePerfMonitor.exe").replace(build / "MobilePerfMonitor.exe")
    except PermissionError:
        raise RuntimeError("Close MobilePerfMonitor.exe and retry. The previous EXE is still in place.")


if __name__ == "__main__":
    try:
        main()
    except (OSError, RuntimeError, ValueError, BadZipFile, subprocess.CalledProcessError) as exc:
        sys.exit("Build failed: %s" % exc)
