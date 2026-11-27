@echo off
chcp 65001 >nul
cd /d "%~dp0"
title Voice Bridge - 手机语音直贴电脑
echo.
echo   正在启动 Voice Bridge...
echo   启动后把终端里显示的网址在手机浏览器打开即可。
echo.
python voice_bridge.py
if errorlevel 1 (
  echo.
  echo   启动失败，请确认已安装 Python 并添加到 PATH。
  pause
)
