@echo off
setlocal
cd /d %~dp0..
echo [Workspace OS] Starting Workspace OS Telegram Bot and Cognitive Core under PM2...
call pm2 resurrect
call pm2 start %~dp0..\ecosystem.config.js
call pm2 save
exit /b 0
