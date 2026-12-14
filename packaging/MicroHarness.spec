# -*- mode: python ; coding: utf-8 -*-
import os
import sys
from pathlib import Path
from PyInstaller.utils.hooks import collect_all, collect_submodules

ROOT = Path(SPECPATH).resolve().parent
APP_VERSION = os.environ.get("MICROHARNESS_VERSION", "1.0.4")
IS_WIN = sys.platform == "win32"
IS_MAC = sys.platform == "darwin"

datas = [
    (str(ROOT / "frontend" / "dist"), "frontend/dist"),
]
binaries = []
hiddenimports = [
    "uvicorn",
    "uvicorn.logging",
    "uvicorn.loops",
    "uvicorn.loops.auto",
    "uvicorn.protocols",
    "uvicorn.protocols.http",
    "uvicorn.protocols.http.auto",
    "uvicorn.protocols.http.h11_impl",
    "uvicorn.protocols.websockets",
    "uvicorn.protocols.websockets.auto",
    "uvicorn.protocols.websockets.websockets_impl",
    "uvicorn.lifespan",
    "uvicorn.lifespan.on",
    "websockets",
    "fastapi",
    "starlette",
    "pydantic",
    "httpx",
    "keyring",
    *collect_submodules("micro_harness"),
]

packages_to_collect = ["webview", "keyring"]
if IS_WIN:
    packages_to_collect.extend(["pythonnet", "clr_loader"])

for pkg in packages_to_collect:
    try:
        d, b, h = collect_all(pkg)
        datas += d
        binaries += b
        hiddenimports += h
    except Exception:
        pass

a = Analysis(
    [str(ROOT / "launch_micro_harness.py")],
    pathex=[str(ROOT)],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=["tkinter", "PySide6", "PyQt5", "PyQt6"],
    noarchive=False,
)

pyz = PYZ(a.pure)

exe_kwargs = {}
win_icon = ROOT / "frontend" / "public" / "favicon.ico"
if IS_WIN and win_icon.exists():
    exe_kwargs["icon"] = str(win_icon)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="MicroHarness",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    **exe_kwargs,
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name="MicroHarness",
)

if IS_MAC:
    mac_icns = ROOT / "packaging" / "macos" / "MicroHarness.icns"
    fallback_icns = ROOT / "packaging" / "macos" / "OmniLLm.icns"
    chosen_icns = mac_icns if mac_icns.exists() else (fallback_icns if fallback_icns.exists() else None)
    app = BUNDLE(
        coll,
        name="MicroHarness.app",
        icon=str(chosen_icns) if chosen_icns else None,
        bundle_identifier="com.omnillm.microharness",
        info_plist={
            "CFBundleDisplayName": "MicroHarness",
            "CFBundleName": "MicroHarness",
            "CFBundleShortVersionString": APP_VERSION,
            "CFBundleVersion": APP_VERSION,
            "NSHighResolutionCapable": True,
            "LSMinimumSystemVersion": "13.0",
        },
    )
