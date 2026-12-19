@echo off
rem The web app on http://127.0.0.1:5001, fetching and scoring by itself while it runs.
rem Windows twin of run_app.sh. Same job, same environment; keep the two in step.
setlocal
cd /d "%~dp0"

if not exist .venv\Scripts\activate.bat (
    echo Error: .venv not found. Follow the setup instructions in README.md before running this script. 1>&2
    exit /b 1
)
call .venv\Scripts\activate.bat

rem UTF-8 mode: otherwise Python writes redirected output in the console code page (cp1252),
rem and the first posting title with an emoji in it stops the run with UnicodeEncodeError.
set PYTHONUTF8=1

rem --debug reloads the server when a .py file changes. FLASK_NO_DEBUG=1 turns it off.
set DEBUG_FLAG=--debug
if defined FLASK_NO_DEBUG set DEBUG_FLAG=

rem The flask CLI is the entry point, so nothing puts lib\ on sys.path for us: say it.
set "PYTHONPATH=%~dp0lib;%PYTHONPATH%"

rem Ask for the in-app scheduler (lib\scheduler.py). Windows has no cron, so this is how
rem fetching runs unattended. [scheduler] enabled = false in config.toml turns it off.
set JOBSEARCH_SCHEDULER=1

if not defined FLASK_RUN_PORT set FLASK_RUN_PORT=5001
flask --app app run %DEBUG_FLAG% %*
exit /b %ERRORLEVEL%
