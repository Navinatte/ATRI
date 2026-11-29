@echo off
chcp 65001 >nul
title OpenCode Session Proxy (x-opencode-session)
cd /d "%~dp0"
echo [INFO] OpenCode Go session proxy for VS Code Copilot
echo [INFO] Injects the required x-opencode-session header.
echo [INFO] Keep this window open while using VS Code.
echo [INFO] Listening on http://127.0.0.1:3002/v1
echo.
node opencode-session-proxy.js
if errorlevel 1 (
    echo.
    echo [ERROR] Failed to start. Make sure Node.js 18+ is installed.
    pause
)
