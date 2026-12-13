@echo off
set API_KEY=7af2221c27241dd524273d2752772aa43e6b18c0187dffbf
set INSTANCE_NAME=qhcell-m2
set TERMINAL_FILES_DIR=D:\QHCELL\pool\m2\terminal\MQL4\Files\qhbridge
set SERVICE_PORT=8066
set CMD_WAIT_SEC=20
set SYNC_WAIT_SEC=0.85
cd /d D:\MT4LAB\agent
"D:\MT4LAB\agent\venv\Scripts\python.exe" -m uvicorn main:app --host 0.0.0.0 --port 8066 --no-use-colors 1>>D:\QHCELL\pool\m2\logs\agent.out.log 2>>D:\QHCELL\pool\m2\logs\agent.err.log
