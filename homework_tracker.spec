# -*- mode: python ; coding: utf-8 -*-
from pathlib import Path
from PyInstaller.utils.hooks import collect_all

ROOT = Path(SPECPATH).resolve()
pw_datas, pw_binaries, pw_hiddenimports = collect_all("playwright")

datas = [
    (str(ROOT / "src" / "homework_tracker" / "static" / "index.html"), "homework_tracker/static"),
    *pw_datas,
]

hiddenimports = [
    "homework_tracker",
    "homework_tracker.cli",
    "homework_tracker.server",
    "homework_tracker.browser",
    "homework_tracker.models",
    "homework_tracker.storage",
    "homework_tracker.collectors",
    "homework_tracker.collectors.yuketang",
    "homework_tracker.collectors.zhihuishu",
    *pw_hiddenimports,
]

a = Analysis(
    [str(ROOT / "src" / "homework_tracker" / "app_entry.py")],
    pathex=[str(ROOT / "src")],
    binaries=pw_binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=["pytest", "unittest", "tkinter", "matplotlib", "numpy", "pandas"],
    noarchive=False,
)

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="作业汇总看板",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    disable_windowed_traceback=False,
    icon=str(ROOT / "assets" / "app.ico"),
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    name="作业汇总看板",
)
