@echo off
setlocal EnableExtensions DisableDelayedExpansion
cd /d "%~dp0" || exit /b 1
set "PYTHONUTF8=1"
set "PYTHONUNBUFFERED=1"
set "PYTHONPATH=%CD%\src"
set "UV_PROJECT_ENVIRONMENT="
set "TWINVERSE_SITE_MODE="
set "GCODE="
set "NO_PROXY=127.0.0.1,localhost"
set "RUN=.venv\Scripts\python.exe -m"
if /i "%~1"=="setup" goto setup
if /i "%~1"=="help" goto help
if not exist ".venv\Scripts\python.exe" goto needsetup
if not exist "site.env" goto needsetup
if "%~1"=="" goto local
if /i "%~1"=="local" goto local
if /i "%~1"=="main" goto local
if /i "%~1"=="gcode" goto gcode
if /i "%~1"=="show" goto show
if /i "%~1"=="show-operator" goto showoperator
if /i "%~1"=="qa" goto qa
if /i "%~1"=="operator" goto operator
if /i "%~1"=="status" goto status
if /i "%~1"=="aws" goto aws
:help
echo Integrated local view: .\demo.cmd show ^| show-operator
echo Rehearsal: .\demo.cmd setup ^| local [--no-browser] ^| qa ^| operator ^| status
echo G-code for UNIST, agents over Kafka: .\demo.cmd gcode [main ^| cau] [--no-browser]
echo On site:   .\demo.cmd aws check ^| cau ^| unist ^| ping ^| main [--no-browser]
echo Running .\demo.cmd alone always starts local HTTP.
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
echo Ready. Run .\demo.cmd for local HTTP. Existing site.env values are preserved.
exit /b 0
:needsetup
echo Run .\demo.cmd setup first.
if "%~1"=="" pause
exit /b 1
:show
if not "%~2"=="" goto help
.venv\Scripts\python.exe tools\run_show.py
exit /b %errorlevel%
:showoperator
set "UNIST_SESSION_DIR="
%RUN% unist.operator --port 9113
exit /b %errorlevel%
:gcode
if not "%~2"=="" if /i not "%~2"=="main" if /i not "%~2"=="cau" if /i not "%~2"=="--no-browser" goto help
set "GCODE=main --gcode"
if /i "%~2"=="main" set "GCODE=main --gcode --cau-away"
if /i "%~2"=="cau" set "GCODE=cau --gcode"
if /i "%~2"=="--no-browser" set "GCODE=main --gcode --no-browser"
if /i "%~3"=="--no-browser" set "GCODE=%GCODE% --no-browser"
%RUN% super_agent.site.run %GCODE%
exit /b %errorlevel%
:local
if not "%~3"=="" goto help
set "BROWSER="
if /i "%~2"=="--no-browser" set "BROWSER=--no-browser"
if not "%~2"=="" if not defined BROWSER goto help
%RUN% super_agent.site.run main %BROWSER%
exit /b %errorlevel%
:qa
%RUN% cau.demo_agent --example
exit /b %errorlevel%
:operator
%RUN% unist.operator --port 9103
exit /b %errorlevel%
:status
%RUN% unist.operator --port 9103 --status
exit /b %errorlevel%
:aws
if not "%~4"=="" goto help
if /i "%~2"=="main" goto awsmain
if not "%~3"=="" goto help
if /i "%~2"=="check" goto check
if /i "%~2"=="ping" goto ping
if /i "%~2"=="cau" goto cau
if /i "%~2"=="unist" goto unist
goto help
:check
%RUN% super_agent.site.check --aws
exit /b %errorlevel%
:ping
%RUN% super_agent.site.check --aws --ping
exit /b %errorlevel%
:awsmain
set "ROLE=main"
if /i "%~3"=="--no-browser" set "ROLE=main --no-browser"
if not "%~3"=="" if /i not "%~3"=="--no-browser" goto help
goto launch
:cau
set "ROLE=cau"
goto launch
:unist
set "ROLE=unist"
:launch
%RUN% super_agent.site.check --aws
if errorlevel 1 (
  echo Check site.env, broker connectivity and the three existing topics.
  exit /b 1
)
%RUN% super_agent.site.run %ROLE% --aws
exit /b %errorlevel%
