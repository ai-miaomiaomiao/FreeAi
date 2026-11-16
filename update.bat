@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"

rem ---------------------------------------------------------------------------
rem update.bat - copy the whole project from the LAN share over this folder.
rem
rem   update.bat                       copy over, keep local extra files
rem   update.bat /mir                  mirror: also delete local extra files
rem   update.bat \\host\share\dir      use another remote folder instead
rem
rem KEEP THIS FILE PURE ASCII, echo lines included. cmd parses a batch file byte
rem by byte, so a multi-byte character that straddles cmd's internal read
rem boundary gets cut in half and the tail is run as a command. It was seen
rem here on a Chinese echo line: "echo ... sheng-xiao ..." was split after the
rem first byte of the second character and the rest was reported as
rem "not recognized as an internal or external command". Adding one byte at the
rem top of the file made it disappear, which is luck, not a fix - so no
rem non-ASCII character at all.
rem ---------------------------------------------------------------------------

set "SHARE_HOST=example.com"
set "SHARE_NAME=share"
set "SHARE_USER=share"
set "SHARE_PASS=1"
set "SHARE_ROOT=\\%SHARE_HOST%\%SHARE_NAME%"
set "SRC=%SHARE_ROOT%\freeai"
set "DST=%~dp0"
if "%DST:~-1%"=="\" set "DST=%DST:~0,-1%"

set "MIRROR="
if not "%~1"=="" (
  if /i "%~1"=="/mir" (set "MIRROR=1") else (set "SRC=%~1")
)
if not "%~2"=="" (
  if /i "%~2"=="/mir" (set "MIRROR=1") else (set "SRC=%~2")
)

echo ============================================
echo   FREE_AI  update from LAN share
echo ============================================
echo   from : %SRC%
echo   to   : %DST%
if defined MIRROR echo   mode : mirror - extra local files will be DELETED
echo.

rem ---------------------------------------------------------------------------
rem 1. Authenticate. First drop a stale connection with the same share, because
rem    it makes "net use" fail with 1219 ("multiple connections to a server by
rem    the same user are not allowed"). If that still happens, the box already
rem    holds a session to this server with other credentials - reuse it instead
rem    of tearing down every connection to the server (the user may have mapped
rem    drives on it). So the authoritative test is "is the path readable",
rem    not net use's errorlevel.
rem ---------------------------------------------------------------------------
echo [1/4] connecting %SHARE_ROOT% ...
net use "%SHARE_ROOT%" /delete /y >nul 2>&1
net use "%SHARE_ROOT%" "%SHARE_PASS%" /user:%SHARE_USER% /persistent:no >nul 2>&1
if errorlevel 1 (
  net use "%SHARE_ROOT%" >nul 2>&1
)
if not exist "%SHARE_ROOT%\" (
  echo.
  echo [error] cannot open %SHARE_ROOT%
  echo         check the network, and whether %SHARE_USER% / %SHARE_PASS% still works.
  echo         manual test:  net use %SHARE_ROOT% %SHARE_PASS% /user:%SHARE_USER%
  echo         if it says 1219, run:  net use %SHARE_HOST% /delete /y   then retry.
  echo.
  pause
  exit /b 1
)
echo       connected

rem Bail out before touching anything if the remote folder is missing, otherwise
rem robocopy cheerfully reports success with 0 files and nothing changes.
if not exist "%SRC%\" (
  echo.
  echo [error] remote folder not found: %SRC%
  echo         the share is reachable but has no freeai folder inside.
  echo.
  net use "%SHARE_ROOT%" /delete /y >nul 2>&1
  pause
  exit /b 1
)

rem ---------------------------------------------------------------------------
rem 2. Back up the local config: it holds credentials, gateway urls and the
rem    port, all of which the copy below may replace.
rem ---------------------------------------------------------------------------
echo [2/4] backing up local config ...
if exist "agent_config.json" (
  copy /y "agent_config.json" "agent_config.json.bak" >nul
  echo       saved agent_config.json -^> agent_config.json.bak
) else (
  echo       no local agent_config.json, skipped
)

rem ---------------------------------------------------------------------------
rem 3. Copy. Bare names in /XD exclude that directory anywhere in the tree, so
rem    one list protects both sides (with /mir a source-only path would still
rem    let the destination copy be deleted).
rem      .ai        sessions, memory, logs - local runtime data, keep it
rem      temp, __pycache__   disposable caches
rem      .git, .svn  version history, never moved by a plain file copy
rem      *.pyc       stale bytecode that would shadow the new .py files
rem ---------------------------------------------------------------------------
echo [3/4] copying ...
if defined MIRROR (
  robocopy "%SRC%" "%DST%" /MIR /R:1 /W:1 /NFL /NDL /NP /NJH /XD .ai .git .svn __pycache__ temp /XF *.pyc
) else (
  robocopy "%SRC%" "%DST%" /E /R:1 /W:1 /NFL /NDL /NP /NJH /XD .ai .git .svn __pycache__ temp /XF *.pyc
)
set "RC=%ERRORLEVEL%"

rem robocopy: 0 = nothing to do, 1..7 = copied / skipped / mixed, 8+ = real error.
if %RC% GEQ 8 (
  echo.
  echo [error] copy failed, robocopy exit code = %RC%
  echo         8 = some files locked or denied, 16 = fatal.
  echo         close the editor and the running service, then run this again.
  echo.
  net use "%SHARE_ROOT%" /delete /y >nul 2>&1
  pause
  exit /b 1
)
echo       done, robocopy exit code = %RC%  ^(0-7 all mean success^)

rem ---------------------------------------------------------------------------
rem 4. Disconnect and hand back. This script never kills the running service, so
rem    the new code only takes effect after a restart (start.bat).
rem ---------------------------------------------------------------------------
net use "%SHARE_ROOT%" /delete /y >nul 2>&1

echo.
echo [4/4] all done.
echo       run start.bat to restart the service - new code is live only then.
echo.
pause
exit /b 0
