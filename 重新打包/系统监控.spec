# -*- mode: python ; coding: utf-8 -*-
#
# 在「重新打包」目录下执行：
#   python -m PyInstaller --clean --noconfirm "系统监控.spec"
# 产物：dist/系统监控.exe
#
# 依赖：Python 3.13 + PySide6 + PyInstaller 6.x
#   pip install PySide6 pyinstaller


a = Analysis(
    ['../源码/monitor.py'],
    pathex=['../源码'],
    binaries=[],
    datas=[],
    hiddenimports=[],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    # 用不到的大型 Qt 模块全部剔除，exe 从 90MB 降到 37MB
    excludes=[
        'PySide6.QtWebEngineCore',
        'PySide6.QtWebEngineWidgets',
        'PySide6.QtQml',
        'PySide6.QtQuick',
        'PySide6.QtQuickWidgets',
        'PySide6.QtMultimedia',
        'PySide6.QtPdf',
        'PySide6.QtSql',
        'PySide6.QtTest',
        'PySide6.QtDesigner',
        'PySide6.QtUiTools',
        'tkinter',
        'unittest',
        'pydoc',
    ],
    noarchive=False,
    optimize=0,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name='系统监控',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=False,          # 无控制台窗口
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=['icon.ico'],
)
