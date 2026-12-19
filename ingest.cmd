@echo off
rem Fetch new Apify run results into the database.
rem Windows twin of ingest.sh. Same job, same environment; keep the two in step.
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

python lib\ingest.py %*
exit /b %ERRORLEVEL%
