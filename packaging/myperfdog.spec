# -*- mode: python ; coding: utf-8 -*-
from pathlib import Path

root = Path(SPECPATH).parent
icon = str(root / "assets" / "myperfdog.ico")
analysis = Analysis(
    [str(root / "src" / "myperfdog.py")],
    datas=[(icon, "."),
           (str(root / "assets" / "android" / "mpm-gpu-arm64"), "android"),
           (str(root / "assets" / "android" / "mpm-kgsl-arm64"), "android")],
    hiddenimports=["tkinter", "tkinter.ttk"],
)
pyz = PYZ(analysis.pure)
exe = EXE(
    pyz, analysis.scripts, analysis.binaries, analysis.datas, [],
    name="MyPerfdog",
    console=False,
    icon=icon,
)
