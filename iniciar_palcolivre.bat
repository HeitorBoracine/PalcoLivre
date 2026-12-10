@echo off
title Palco Livre - Karaoke Open Source
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0iniciar_palcolivre.ps1" %*
if errorlevel 1 pause
