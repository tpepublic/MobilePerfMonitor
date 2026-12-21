# -*- mode: python ; coding: utf-8 -*-
from pathlib import Path
from PyInstaller.utils.win32 import versioninfo as vi

root = Path(SPECPATH).parent
app_name = "MobilePerfMonitor"
icon = str(root / "assets" / (app_name + ".ico"))
version = vi.VSVersionInfo(
    ffi=vi.FixedFileInfo(),
    kids=[
        vi.StringFileInfo([vi.StringTable("040904B0", [
            vi.StringStruct("FileDescription", app_name),
            # Windows FileVersionInfo expects a version string even for unversioned builds.
            vi.StringStruct("FileVersion", "0.0.0.0"),
            vi.StringStruct("ProductName", app_name),
            vi.StringStruct("InternalName", app_name),
            vi.StringStruct("OriginalFilename", app_name + ".exe"),
        ])]),
        vi.VarFileInfo([vi.VarStruct("Translation", [0x0409, 1200])]),
    ],
)
analysis = Analysis(
    [str(root / "src" / (app_name + ".py"))],
    datas=[(icon, "."),
           (str(root / "assets" / "android" / "mpm-gpu-arm64"), "android"),
           (str(root / "assets" / "android" / "mpm-kgsl-arm64"), "android")],
    hiddenimports=["tkinter", "tkinter.ttk"],
)
pyz = PYZ(analysis.pure)
exe = EXE(
    pyz, analysis.scripts, analysis.binaries, analysis.datas, [],
    name=app_name,
    version=version,
    console=False,
    icon=icon,
)
