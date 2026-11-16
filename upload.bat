@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"

rem ---------------------------------------------------------------------------
rem upload.bat - push this folder to the LAN share. The exact opposite of
rem update.bat: that one pulls, this one pushes.
rem
rem   upload.bat                       copy up, keep remote extra files
rem   upload.bat /mir                  mirror: also delete remote extra files
rem   upload.bat \\host\share\dir      use another remote folder instead
rem
rem KEEP THIS FILE PURE ASCII, echo lines included. cmd parses a batch file byte
rem by byte, so a multi-byte character that straddles cmd's internal read
rem boundary gets cut in half and the tail is run as a command. This was seen
rem on a Chinese echo line in update.bat; the fix there was "no non-ASCII at
rem all", and the same rule applies here.
rem ---------------------------------------------------------------------------

set "SHARE_HOST=example.com"
set "SHARE_NAME=share"
set "SHARE_USER=share"
set "SHARE_PASS=1"
set "SHARE_ROOT=\\%SHARE_HOST%\%SHARE_NAME%"
set "SRC=%~dp0"
if "%SRC:~-1%"=="\" set "SRC=%SRC:~0,-1%"
set "DST=%SHARE_ROOT%\freeai"

set "MIRROR="
if not "%~1"=="" (
  if /i "%~1"=="/mir" (set "MIRROR=1") else (set "DST=%~1")
)
if not "%~2"=="" (
  if /i "%~2"=="/mir" (set "MIRROR=1") else (set "DST=%~2")
)

rem ---------------------------------------------------------------------------
rem 0. Refuse to copy a folder onto itself. update.bat does not need this
rem    because reading a share as source and writing locally can never alias;
rem    here SRC is local and DST is remote, so the only way they collide is
rem    running this script from a project that already sits on the share.
rem ---------------------------------------------------------------------------
if /i "%SRC%\"=="%DST%\" (
  echo.
  echo [error] source and destination are the same folder: %SRC%
  echo         this script is meant to run from a local working copy.
  echo.
  pause
  exit /b 1
)

echo ============================================
echo   FREE_AI  upload to LAN share
echo ============================================
echo   from : %SRC%
echo   to   : %DST%
if defined MIRROR echo   mode : mirror - extra REMOTE files will be DELETED
echo.

rem ---------------------------------------------------------------------------
rem 1. Authenticate. Same reasoning as update.bat: first drop a stale
rem    connection with the same share, because it makes "net use" fail with
rem    1219 ("multiple connections to a server by the same user are not
rem    allowed"). If that still happens, the box already holds a session to
rem    this server with other credentials - reuse it instead of tearing down
rem    every connection to the server. So the authoritative test is "is the
rem    path readable", not net use's errorlevel.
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

rem Tell the user up front whether this is a first push or an overwrite.
rem Unlike update.bat there is nothing to bail out on here: robocopy /E
rem creates the destination folder, so "remote copy missing" is not an error
rem (it is the normal first run). Saying which case it is stops the "it said
rem done but did it actually change anything" question.
if exist "%DST%\" (
  echo       remote folder exists, it will be UPDATED
) else (
  echo       remote folder missing, it will be CREATED
)

rem ---------------------------------------------------------------------------
rem 2. Back up the remote config, mirrored from update.bat's local backup.
rem    The share is supposed to hold agent_config.example.json only - real
rem    credentials stay on each machine - so this normally reports "skipped".
rem    It exists for the day someone puts a config up there by hand: a copy is
rem    taken before this run replaces it.
rem ---------------------------------------------------------------------------
echo [2/4] backing up remote config ...
if exist "%DST%\agent_config.json" (
  copy /y "%DST%\agent_config.json" "%DST%\agent_config.json.bak" >nul
  echo       saved agent_config.json -^> agent_config.json.bak
) else (
  echo       no remote agent_config.json, skipped
)

rem ---------------------------------------------------------------------------
rem 3. Copy, local to remote. Bare names in /XD exclude that directory anywhere
rem    in the tree, so one list protects both sides.
rem      .ai        sessions, memory, logs - LOCAL runtime data. update.bat
rem                 excludes it so it is not overwritten coming down; here it
rem                 is excluded so it is not pushed out at all. Same name,
rem                 opposite reason.
rem      temp, __pycache__   disposable caches
rem      .git, .svn  version history, never moved by a plain file copy
rem      *.pyc       stale bytecode that would shadow the new .py files
rem      agent_config.json(.bak)  this machine's gateway url, key, port and
rem                 password. This is the one real difference from update.bat
rem                 beyond direction: it is a hard boundary, not a backup.
rem                 Update.bat only backs the local config up because the
rem                 share has no config to send; pushing ours up would hand
rem                 out credentials and would break every colleague's port
rem                 and gateway settings on their next update.bat.
rem ---------------------------------------------------------------------------
echo [3/4] copying ...
if defined MIRROR (
  robocopy "%SRC%" "%DST%" /MIR /R:1 /W:1 /NFL /NDL /NP /NJH /XD .ai .git .svn __pycache__ temp /XF *.pyc agent_config.json agent_config.json.bak
) else (
  robocopy "%SRC%" "%DST%" /E /R:1 /W:1 /NFL /NDL /NP /NJH /XD .ai .git .svn __pycache__ temp /XF *.pyc agent_config.json agent_config.json.bak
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
rem 4. Disconnect and hand back. Like update.bat this never kills the running
rem    service and never starts one: nothing changed locally, so there is
rem    nothing to restart. Other machines only see the new files after they
rem    run update.bat.
rem ---------------------------------------------------------------------------
net use "%SHARE_ROOT%" /delete /y >nul 2>&1

echo.
echo [4/4] all done.
echo       other machines get these files when they run update.bat.
echo       nothing on this machine changed, no restart needed here.
echo.
pause
exit /b 0
