@echo off
chcp 65001 >nul
setlocal
set "ROOT=%~dp0"
set "PY="
where py >nul 2>nul
if errorlevel 1 goto try_python
py -3.12 -c "import sys" >nul 2>nul
if not errorlevel 1 set "PY=py -3.12"
if defined PY goto run
py -3 -c "import sys" >nul 2>nul
if not errorlevel 1 set "PY=py -3"
if defined PY goto run
:try_python
where python >nul 2>nul
if not errorlevel 1 set "PY=python"
if defined PY goto run
echo Не найден Python 3. Установите Python 3.12 с python.org и повторите запуск.
pause
exit /b 1
:run
if "%~1"=="" goto run_gui
%PY% "%ROOT%nsp-nrobuilder.py" %*
set "RC=%ERRORLEVEL%"
if not "%RC%"=="0" pause
exit /b %RC%
:run_gui
start "" %PY% "%ROOT%nsp-nrobuilder.pyw"
exit /b 0
