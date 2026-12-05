@echo off
chcp 65001 >nul
setlocal EnableExtensions DisableDelayedExpansion
cd /d "%~dp0"

rem Интерактивный ввод обрабатывает Python, без подстановки в cmd.exe.
py -3 -X utf8 -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 10) else 1)" >nul 2>nul
if not errorlevel 1 goto launcher
python -X utf8 -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 10) else 1)" >nul 2>nul
if not errorlevel 1 goto fallback

echo Python 3.10+ не найден. Установите Python с Python Launcher.
pause
exit /b 2

:launcher
py -3 -X utf8 "%~dp0xingchi_multi_cli.py" menu --action register
goto finish

:fallback
python -X utf8 "%~dp0xingchi_multi_cli.py" menu --action register

:finish
set "CODE=%ERRORLEVEL%"
if not "%CODE%"=="0" echo Код завершения: %CODE%
pause
exit /b %CODE%
