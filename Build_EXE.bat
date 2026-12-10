@echo off
setlocal
cd /d "%~dp0"
title Build VI Exporter EXE

set "PY=python"
where py >nul 2>nul && set "PY=py -3"

echo Installing build tools...
%PY% -m pip install --user pywin32 pyinstaller || goto :fail

set "LOGO="
if exist "logo.png" set "LOGO=--add-data logo.png;."

%PY% -m PyInstaller --noconfirm --clean --onefile --windowed --name "VI_Exporter" ^
  %LOGO% --hidden-import win32com.client --hidden-import pythoncom VI_Exporter.py || goto :fail

copy /y "dist\VI_Exporter.exe" "VI_Exporter.exe" >nul
echo.
echo Done: VI_Exporter.exe is in this folder.
echo Keep VD_Objects.vi and VD_Wires.vi in the SAME folder as VI_Exporter.exe.
pause
exit /b 0

:fail
echo.
echo Build failed - see the messages above.
pause
exit /b 1
