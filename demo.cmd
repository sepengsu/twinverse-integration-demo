@echo off
setlocal EnableExtensions DisableDelayedExpansion
cd /d "%~dp0" || exit /b 1
set "PYTHONUTF8=1"
set "PYTHONUNBUFFERED=1"
set "PYTHONPATH=%CD%\src"
set "UV_PROJECT_ENVIRONMENT="
set "TWINVERSE_SITE_MODE="
set "BROWSER="
set "NO_PROXY=127.0.0.1,localhost"
set "RUN=.venv\Scripts\python.exe -m"
if /i "%~1"=="setup" goto setup
if /i "%~1"=="help" goto help
if not exist ".venv\Scripts\python.exe" goto needsetup
if not exist "site.env" goto needsetup
if "%~1"=="" goto local
if /i "%~1"=="local" goto local
if /i "%~1"=="main" goto local
if /i "%~1"=="aws" goto aws
:help
echo Setup:     .\demo.cmd setup
echo Local:     .\demo.cmd local [--no-browser]
echo Kafka:     .\demo.cmd aws check ^| ping ^| main [--no-browser]
exit /b 1
:setup
set "UV=uv"
where.exe uv.exe >nul 2>&1
if errorlevel 1 (
  py -3.12 -m uv --version >nul 2>&1
  if errorlevel 1 (
    echo Install Python 3.12 and uv first. Run: py -3.12 -m pip install --user uv
    exit /b 1
  )
  set "UV=py -3.12 -m uv"
)
%UV% sync --frozen --python 3.12
if errorlevel 1 exit /b 1
if not exist "site.env" copy /-Y "site.env.example" "site.env" >nul
if not exist "site.env" exit /b 1
echo Ready. Run .\demo.cmd local for SKKU, or .\demo.cmd aws main for Kafka. Existing site.env values are preserved.
exit /b 0
:needsetup
echo Run .\demo.cmd setup first.
if "%~1"=="" pause
exit /b 1

:local
if not "%~3"=="" goto help
if not "%~2"=="" if /i not "%~2"=="--no-browser" goto help
if /i "%~2"=="--no-browser" set "BROWSER=--no-browser"
%RUN% super_agent.site.run main %BROWSER%
exit /b %errorlevel%

:aws
if not "%~4"=="" goto help
if /i "%~2"=="main" goto awsmain
if not "%~3"=="" goto help
if /i "%~2"=="check" goto check
if /i "%~2"=="ping" goto ping
goto help
:check
%RUN% super_agent.site.check --aws
exit /b %errorlevel%
:ping
%RUN% super_agent.site.check --aws --ping
exit /b %errorlevel%
:awsmain
if not "%~3"=="" if /i not "%~3"=="--no-browser" goto help
if /i "%~3"=="--no-browser" set "BROWSER=--no-browser"
%RUN% super_agent.site.run main --aws %BROWSER%
exit /b %errorlevel%
