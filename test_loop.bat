@echo off
rem ===========================================================================
rem  test_loop.bat -- driver for the "test" agent mode (see src/test_loop.py)
rem
rem  Why it exists: one chat message can hop at most 24 stages (MAX_HOPS), so a
rem  single message can only cover ~10 cases. This script keeps sending
rem  "continue" until .ai/test/plan.json has no pending case left, then asks
rem  for the final report.
rem
rem  Usage:
rem    test_loop.bat                          run for 24 hours (default)
rem    test_loop.bat --md md/test.md       start from a given md
rem    test_loop.bat --once                   one round only (for checking)
rem    test_loop.bat --dry-run                print the first message only
rem    test_loop.bat --hours 2 --interval 5   2 hours, 5s between rounds
rem
rem  Env: AGENT_URL / AGENT_HOST / AGENT_PORT / AGENT_PASSWORD
rem  Progress: .ai\test\plan.json  |  summaries: .ai\test\cases\
rem  Report:   .ai\test\report.md  |  driver log: .ai\test\loop.log
rem
rem  NOTE: this file must stay pure ASCII. cmd parses a .bat byte by byte, so a
rem  UTF-8 Chinese line in here gets cut mid-character and the tail of it is
rem  executed as a command.
rem ===========================================================================
setlocal
chcp 65001 >nul
cd /d "%~dp0"

rem agent_config.json says port 8000 while start.bat serves on 8000; without
rem this the driver would connect to the wrong port and report "not running".
if not defined AGENT_PORT set "AGENT_PORT=8000"

rem TEST_ROOT is where .ai\test\plan.json, .ai\test\logs and the result
rem folder live. It is NOT this repo (D:\web_bk is the agent's own code).
rem Without it the driver reads a plan.json that never exists, decides nothing
rem progressed, and exits with rc=4 after 3 rounds.
if not defined TEST_ROOT set "TEST_ROOT=D:\test"

set "WSARG="
echo %* | findstr /c:"--ws" >nul 2>nul || set WSARG=--ws "%TEST_ROOT%"

set "PY="
where python >nul 2>nul && set "PY=python"
if not defined PY (
  echo [x] python not found in PATH.
  echo     Install Python 3 and make sure "python" works in a new cmd window.
  exit /b 3
)

if not exist "%~dp0src\test_loop.py" (
  echo [x] src\test_loop.py is missing.
  exit /b 3
)

echo [i] port=%AGENT_PORT%  test root=%TEST_ROOT%
echo [i] progress file: %TEST_ROOT%\.ai\test\plan.json
echo [i] logs:          %TEST_ROOT%\.ai\test\logs
echo [i] Ctrl+C stops the driver and tells the server to stop the round.
echo.

%PY% -X utf8 "%~dp0src\test_loop.py" %WSARG% %*

set "RC=%errorlevel%"
echo.
if "%RC%"=="0" echo [ok] driver finished normally.
if "%RC%"=="3" echo [x] cannot reach the web agent, or test root not found - check TEST_ROOT and start.bat.
if "%RC%"=="4" echo [x] stopped: plan.json made no progress for several rounds.
if "%RC%"=="130" echo [i] interrupted by user.
echo [i] see .ai\test\loop.log for the timeline.
endlocal & exit /b %RC%
