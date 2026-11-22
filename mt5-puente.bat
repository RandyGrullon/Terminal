@echo off
rem Puente NEXUS -> MetaTrader 5: copia cada cuenta NEXUS en su MT5 (data\mt5_puente.json).
rem Deja abiertos los 4 MT5 con su sesion iniciada y «Algo Trading» en verde.
cd /d "%~dp0backend"
set PYTHONUTF8=1
".venv\Scripts\python.exe" -m app.broker.mt5_bridge
