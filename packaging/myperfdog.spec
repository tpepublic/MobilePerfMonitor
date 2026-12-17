# -*- mode: python ; coding: utf-8 -*-
from pathlib import Path

root = Path(SPECPATH).parent
icon = str(root / "assets" / "myperfdog.ico")
analysis = Analysis(
    [str(root / "src" / "myperfdog.py")],
    datas=[(icon, ".")],
    hiddenimports=["tkinter", "tkinter.ttk"],
)
pyz = PYZ(analysis.pure)
exe = EXE(
    pyz, analysis.scripts, analysis.binaries, analysis.datas, [],
    name="MyPerfdog",
    console=False,
    icon=icon,
)
