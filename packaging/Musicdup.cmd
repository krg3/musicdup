@echo off
setlocal
set "TCL_LIBRARY=%~dp0runtime\tcl\tcl8.6"
set "TK_LIBRARY=%~dp0runtime\tcl\tk8.6"
if not "%~1"=="" goto cli
"%~dp0runtime\python.exe" -I -B -m musicdup --choose
if errorlevel 1 pause
exit /b
:cli
"%~dp0runtime\python.exe" -I -B -m musicdup %*
exit /b %errorlevel%
