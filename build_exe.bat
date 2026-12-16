@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"

echo ============================================
echo   评论区管家 - 一键打包 EXE
echo ============================================
echo.

where python >nul 2>nul
if errorlevel 1 (
    echo [错误] 没找到 python，请先安装 Python 3.10+ 并勾选 Add to PATH
    pause
    exit /b 1
)

echo [1/3] 安装依赖...
python -m pip install --upgrade pip -q
python -m pip install -r requirements.txt -q
python -m pip install pyinstaller -q
if errorlevel 1 (
    echo [错误] 依赖安装失败，请检查网络
    pause
    exit /b 1
)

echo [2/3] 生成 exe（先输出到临时目录，避免覆盖安装目录里的 data，也不碰 C 盘）...
set "STAGE=%~dp0build_stage_%RANDOM%"
set "PYINSTALLER_CONFIG_DIR=%~dp0build_cache"
set "TEMP=%~dp0build_tmp"
set "TMP=%~dp0build_tmp"
if not exist "%TEMP%" mkdir "%TEMP%"
if exist "%STAGE%" rmdir /s /q "%STAGE%"
python -m PyInstaller --clean --noconfirm --distpath "%STAGE%" bili_comment_guard.spec
if errorlevel 1 (
    echo [错误] 打包失败，看上面的报错
    pause
    exit /b 1
)
if not exist "dist\BiliCommentGuard" mkdir "dist\BiliCommentGuard"
robocopy "%STAGE%\BiliCommentGuard" "dist\BiliCommentGuard" /MIR /XD data /R:1 /W:1 /NFL /NDL /NJH /NJS /NP >nul
if errorlevel 8 (
    echo [错误] 覆盖安装目录失败
    pause
    exit /b 1
)
rmdir /s /q "%STAGE%" >nul 2>nul
rmdir /s /q "%~dp0build_tmp" >nul 2>nul

echo [3/3] 完成
echo.
echo 成品在： dist\BiliCommentGuard\
echo 双击 dist\BiliCommentGuard\BiliCommentGuard.exe 就能用。
echo 数据默认就在 dist\BiliCommentGuard\data\（重打包不会删掉 data）。
echo.
pause
