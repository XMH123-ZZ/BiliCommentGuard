@echo off
chcp 65001 >nul
rem 评论区管家 —— 用 pythonw 启动（无黑色控制台）。
rem 想保留控制台看报错，就改用 run.py 或 set BCG_CONSOLE=1。
cd /d "%~dp0"

where pythonw.exe >nul 2>nul && (
    start "" pythonw.exe "%~dp0run.py"
    exit /b 0
)

where pyw.exe >nul 2>nul && (
    start "" pyw.exe "%~dp0run.py"
    exit /b 0
)

if exist "%LOCALAPPDATA%\Programs\Python\Python311\pythonw.exe" (
    start "" "%LOCALAPPDATA%\Programs\Python\Python311\pythonw.exe" "%~dp0run.py"
    exit /b 0
)

echo 没找到 pythonw.exe，改用 python 启动（会带控制台）。
python "%~dp0run.py"
pause
