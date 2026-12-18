@echo off
chcp 65001 >nul
title Gallus Musteri ve Kampanya CRM
cd /d "%~dp0"
start "" "%~dp0node_modules\electron\dist\electron.exe" "%~dp0"
