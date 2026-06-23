@echo off
setlocal
REM ============================================================
REM  Build ReachMyPC.exe  (single file, cloudflared inside)
REM ------------------------------------------------------------
REM  1. Put cloudflared.exe in THIS folder, next to build.bat.
REM     Download: https://github.com/cloudflare/cloudflared/releases
REM     (the file is "cloudflared-windows-amd64.exe" - rename it
REM      to cloudflared.exe)
REM  2. Double-click this script (or run it from a terminal).
REM  3. The finished exe lands in  dist\ReachMyPC.exe
REM ============================================================

echo Installing build dependencies...
pip install pyinstaller fastapi "uvicorn[standard]" mss pillow pynput pyperclip anyio websockets h11 python-multipart

if exist cloudflared.exe (
  echo Found cloudflared.exe - it will be bundled into the exe.
  set "CF=--add-binary cloudflared.exe;."
) else (
  echo.
  echo WARNING: cloudflared.exe not found in this folder.
  echo The exe will still build, but it will be LAN-only with no
  echo public tunnel. Download cloudflared and re-run to bundle it.
  echo.
  set "CF="
)

echo Building...
pyinstaller --onefile --noconsole --name ReachMyPC --icon ReachMyPC.ico ^
  --add-data "ReachMyPC.ico;." %CF% ^
  --collect-all uvicorn ^
  --collect-all starlette ^
  --collect-all fastapi ^
  --collect-all anyio ^
  --collect-all websockets ^
  --collect-all h11 ^
  --collect-submodules pynput ^
  --collect-submodules pyperclip ^
  --hidden-import anyio._backends._asyncio ^
  --hidden-import multiprocessing ^
  --hidden-import multipart ^
  --hidden-import python_multipart ^
  ReachMyPC.py

echo.
echo ============================================================
echo  Done.  Your single-file app:  dist\ReachMyPC.exe
echo ============================================================
pause
