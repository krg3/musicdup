@echo off
setlocal
set "TCL_LIBRARY=%~dp0runtime\tcl\tcl8.6"
set "TK_LIBRARY=%~dp0runtime\tcl\tk8.6"
if not exist "%~dp0runtime\python.exe" goto broken
if not "%~1"=="" goto cli
"%~dp0runtime\python.exe" -I -B -m musicdup --choose
if errorlevel 1 pause
exit /b
:cli
"%~dp0runtime\python.exe" -I -B -m musicdup %*
exit /b %errorlevel%
:broken
echo Musicdup's bundled Python is missing: "%~dp0runtime\python.exe"
echo This package is incomplete. Extract the whole zip again, or download or build a new one.
echo A separately installed Python cannot replace it.
if "%~1"=="" pause
exit /b 1
