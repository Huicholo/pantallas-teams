@echo off
title Agente de control remoto
cd /d "%~dp0"
python -c "import websockets" 2>nul || python -m pip install --quiet websockets
python agente.py %*
pause
