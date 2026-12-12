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

echo [2/3] 生成 exe...
python -m PyInstaller --clean --noconfirm bili_comment_guard.spec
if errorlevel 1 (
    echo [错误] 打包失败，看上面的报错
    pause
    exit /b 1
)

echo [3/3] 完成
echo.
echo 成品在： dist\BiliCommentGuard\
echo 双击 dist\BiliCommentGuard\BiliCommentGuard.exe 就能用。
echo 第一次运行会在同目录生成 data\ 文件夹（配置、审计日志、报表都在里面）。
echo.
pause
