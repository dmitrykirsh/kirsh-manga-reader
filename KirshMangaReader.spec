# -*- mode: python ; coding: utf-8 -*-

import sys
import sysconfig
from importlib.util import find_spec
from pathlib import Path
from runpy import run_path


webview_binaries = []
webview_imports = []
version_info = None
if sys.platform == 'win32':
    from PyInstaller.utils.win32.versioninfo import (
        FixedFileInfo, StringFileInfo, StringStruct, StringTable, VarFileInfo, VarStruct, VSVersionInfo,
    )
    version = run_path(str(Path(SPECPATH) / 'app' / 'version.py'))['APP_VERSION']
    numbers = tuple(map(int, version.split('.')))
    numbers += (0,) * (4 - len(numbers))
    version_info = VSVersionInfo(
        ffi=FixedFileInfo(filevers=numbers, prodvers=numbers, mask=0x3f, flags=0,
                          OS=0x40004, fileType=1, subtype=0, date=(0, 0)),
        kids=[
            StringFileInfo([StringTable('040904b0', [
                StringStruct('FileDescription', 'Kirsh Manga Reader'),
                StringStruct('FileVersion', '.'.join(map(str, numbers))),
                StringStruct('InternalName', 'KirshMangaReader'),
                StringStruct('OriginalFilename', 'KirshMangaReader.exe'),
                StringStruct('ProductName', 'Kirsh Manga Reader'),
                StringStruct('ProductVersion', version),
            ])]),
            VarFileInfo([VarStruct('Translation', [1033, 1200])]),
        ],
    )
    # comx_webview uses the SDK files directly, without pywebview's GUI backends.
    lib = Path(find_spec('webview').origin).parent / 'lib'
    arch = {'win32': 'x86', 'win-amd64': 'x64', 'win-arm64': 'arm64'}[sysconfig.get_platform()]
    for dll in (
        lib / 'Microsoft.Web.WebView2.Core.dll',
        lib / 'Microsoft.Web.WebView2.WinForms.dll',
        lib / 'runtimes' / f'win-{arch}' / 'native' / 'WebView2Loader.dll',
    ):
        webview_binaries.append((str(dll), dll.parent.relative_to(lib.parent.parent).as_posix()))
    # The clr and clr_loader hooks supply Python.Runtime.dll and ClrLoader.dll.
    webview_imports = ['clr', 'pythonnet', 'clr_loader', '_cffi_backend']

a = Analysis(
    ['mr.py'],
    pathex=[],
    binaries=webview_binaries,
    datas=[('UnRAR.exe', '.'), ('icon.ico', '.'), ('app/assets', 'app/assets'), ('app/qml', 'app/qml')],
    hiddenimports=['PyQt6.QtQml', 'PyQt6.QtQuick', 'PyQt6.QtSvg', 'selenium.webdriver.chrome.webdriver', 'selenium.webdriver.chrome.service', 'selenium.webdriver.chrome.options', 'selenium.webdriver.edge.webdriver', 'selenium.webdriver.edge.service', 'selenium.webdriver.edge.options'] + webview_imports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=['webview'],
    noarchive=False,
    optimize=0,
)
if sys.platform == 'win32':
    # The stock clr_loader hook collects both 32- and 64-bit loaders.
    clr_arch = 'amd64' if sys.maxsize > 2**32 else 'x86'
    a.binaries = [
        entry for entry in a.binaries
        if Path(entry[0]).name != 'ClrLoader.dll' or Path(entry[0]).parent.name == clr_arch
    ]
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name='KirshMangaReader',
    version=version_info,
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    upx_exclude=['Microsoft.Web.WebView2.*.dll', 'WebView2Loader.dll', 'Python.Runtime.dll', 'ClrLoader.dll'],
    runtime_tmpdir=None,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=['icon.ico'],
)
