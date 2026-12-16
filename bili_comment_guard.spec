# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller 打包配置：产出 dist/BiliCommentGuard/BiliCommentGuard.exe"""

from PyInstaller.utils.hooks import collect_all

# curl_cffi 自带 libcurl 动态库和 cffi 绑定，必须整个收集，
# 否则打包后 HAS_CURL_CFFI 会退化成 False
curl_bins, curl_datas, curl_hidden = collect_all('curl_cffi')

block_cipher = None

a = Analysis(
    ['run.py'],
    pathex=['.'],
    binaries=curl_bins,
    datas=[('bcg/assets/app.ico', 'bcg/assets'), ('bcg/assets/app.png', 'bcg/assets')] + curl_datas,
    hiddenimports=[
        'bcg', 'bcg.gui', 'bcg.worker', 'bcg.api', 'bcg.http',
        'bcg.rules', 'bcg.llm', 'bcg.store', 'bcg.wbi',
        'bcg.login', 'bcg.qr', 'bcg.media', 'bcg.agent', 'bcg.cover',
        'bcg.housekeeping', 'bcg.homepick', 'bcg.daily', 'bcg.automation', 'bcg.report',
        'bcg.reportpage', 'bcg.dbckpt', 'bcg.autostart',
        'PIL', 'PIL.Image', 'PIL.ImageTk', 'PIL.ImageOps',
        'curl_cffi', 'curl_cffi.requests',
    ] + curl_hidden,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=['numpy', 'pandas', 'matplotlib', 'test', 'unittest'],
    win_no_prefer_redirects=False,
    win_private_assemblies=False,
    cipher=block_cipher,
    noarchive=False,
)

pyz = PYZ(a.pure, a.zipped_data, cipher=block_cipher)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name='BiliCommentGuard',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon='bcg/assets/app.ico',
)

coll = COLLECT(
    exe,
    a.binaries,
    a.zipfiles,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name='BiliCommentGuard',
)


