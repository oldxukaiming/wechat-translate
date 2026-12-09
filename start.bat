@echo off
setlocal
cd /d "%~dp0"
echo Starting Teams WeChat-OCR Translator (Portable)...
python "%~dp0app.py"
if errorlevel 1 (
    echo.
    echo [ERROR] App exited with error. Press any key to close.
    pause
)
endlocal
