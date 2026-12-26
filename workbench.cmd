@echo off
setlocal EnableExtensions DisableDelayedExpansion
set "root=%~dp0"
set "wb_python="
set "target="
set "arch=%PROCESSOR_ARCHITECTURE%"
if defined PROCESSOR_ARCHITEW6432 set "arch=%PROCESSOR_ARCHITEW6432%"
set "build=3.13.18+20261215"
set "runtime=cpython-%build%-%arch%"
set "localpy=%root%.runtime\%runtime%\python\python.exe"
set "archive=%root%.runtime\%runtime%.tar.gz"
set "flags=-E -X utf8 -B"
if exist "%localpy%" goto local
if exist "%archive%" goto install

rem Avoid Windows Store aliases, which may open an installer during detection.
for %%i in (python.exe py.exe) do (
    if not "%%~$PATH:i"=="" call :probe "%%~$PATH:i" %%i
    if defined wb_python goto run
)
goto install

:probe
set "candidate=%~1"
if /i not "%candidate:\Microsoft\WindowsApps\=%"=="%candidate%" exit /b 1
set "selectver="
if /i "%~2"=="py.exe" set "selectver=-3"
"%candidate%" %selectver% %flags% -c "import sqlite3,ssl,sys; sys.exit(sys.version_info < (3,12))" >nul 2>&1
if not errorlevel 1 set "wb_python=%candidate%"
exit /b

:install
if /i "%arch%"=="AMD64" (
    set "target=x86_64"
    set "digest=8eeb270d51cc9cd544cb6c314719f170b251859b61016ec7915494d016ef5932"
)
if /i "%arch%"=="ARM64" (
    set "target=aarch64"
    set "digest=5c4f730b340221d5513ca9f6490d85e987b7ea295287534bd03a5b4712e0b6db"
)
if not defined target goto failed
set "stage=%root%.runtime\setup-%RANDOM%-%RANDOM%"
mkdir "%stage%" || goto failed
if exist "%archive%" goto verify
echo Downloading Python %build% for this workbench only...
set "archive=%stage%\runtime.tar.gz"
curl.exe -fL --proto "=https" --retry 2 --connect-timeout 15 -o "%archive%" "https://github.com/astral-sh/python-build-standalone/releases/download/20261215/cpython-%build%-%target%-pc-windows-msvc-install_only_stripped.tar.gz" || goto failed

:verify
echo Checking and preparing the local runtime...
powershell.exe -NoProfile -NonInteractive -Command "$ErrorActionPreference='Stop'; $hash=[Security.Cryptography.SHA256]::Create(); $file=[IO.File]::OpenRead($env:archive); try { if ([BitConverter]::ToString($hash.ComputeHash($file)).Replace('-','') -ne $env:digest) { throw 'Python download checksum mismatch' } } finally { $file.Dispose(); $hash.Dispose() }" || goto failed
tar.exe -xzf "%archive%" -C "%stage%" || goto failed
"%stage%\python\python.exe" %flags% -c "import sqlite3, ssl" || goto failed
if exist "%stage%\runtime.tar.gz" del /q "%stage%\runtime.tar.gz"
ren "%stage%" "%runtime%"
if not exist "%localpy%" goto failed

:local
set "wb_python=%localpy%"
set "selectver="
:run
"%wb_python%" %selectver% %flags% "%root%main.py" --open %*
set "result=%errorlevel%"
if not "%result%"=="0" if "%~1"=="" pause
exit /b %result%

:failed
echo Unable to prepare Python. Check your connection and folder permissions, or install Python 3.12+ and retry. 1>&2
if "%~1"=="" pause
exit /b 1
