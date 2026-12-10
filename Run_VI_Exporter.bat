@echo off
setlocal
cd /d "%~dp0"
title VI Exporter

set "PY="
set "PYW="
where py >nul 2>nul && (set "PY=py -3" & set "PYW=pyw -3")
if not defined PY where python >nul 2>nul && (set "PY=python" & set "PYW=pythonw")
if not defined PY for /d %%D in ("%LOCALAPPDATA%\Programs\Python\Python3*") do (
  if exist "%%~D\python.exe" (set "PY="%%~D\python.exe"" & set "PYW="%%~D\pythonw.exe"")
)
if not defined PY (
  echo Python was not found.
  echo Install Python 3.10 or newer from python.org ^(tick "Add python.exe to PATH"^), then run this again.
  pause
  exit /b 1
)

if not exist "VD_Objects.vi" (
  echo NOTE: VD_Objects.vi and VD_Wires.vi must be in this folder next to VI_Exporter.py.
  echo.
)

%PY% -c "import win32com.client" >nul 2>nul
if errorlevel 1 (
  echo First run: installing pywin32 ^(lets Python talk to LabVIEW^). This takes a minute...
  %PY% -m pip install --user pywin32
  if errorlevel 1 (
    echo.
    echo Package install failed. If you are behind a proxy, run:
    echo   %PY% -m pip install --proxy http://your-proxy:port --user pywin32
    pause
    exit /b 1
  )
)

start "" %PYW% "%~dp0VI_Exporter.py"
