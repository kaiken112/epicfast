@echo off
rem Builds the Windows app people can run without Python:
rem   dist\epicfast\epicfast.exe   the app (keep the folder together)
rem   dist\epicfast.zip            the same folder, zipped, to share
rem   dist\epicfast-setup.exe      the installer (installs Inno Setup via winget if it's missing)
setlocal
cd /d "%~dp0"
taskkill /f /im epicfast.exe >nul 2>&1
if not exist .venv\Scripts\python.exe ( echo Create the venv first: python -m venv .venv ^& .venv\Scripts\activate ^& pip install -e . & exit /b 1 )
call .venv\Scripts\activate
python -m pip install -q pyinstaller qrcode || exit /b 1
python -m PyInstaller --noconfirm --clean --windowed --name epicfast ^
  --icon epicfast\gui\static\epicfast.ico ^
  --add-data "epicfast\gui\static;epicfast\gui\static" ^
  --collect-all legendary --hidden-import Cryptodome.Cipher.AES --hidden-import Cryptodome.Hash.SHA1 ^
  tools\epicfast_app.py || exit /b 1
if exist dist\epicfast.zip del dist\epicfast.zip
powershell -NoProfile -Command "Compress-Archive -Path dist\epicfast -DestinationPath dist\epicfast.zip" || exit /b 1
set ISCC=
call :findiscc
if not defined ISCC (
  echo Installing Inno Setup ^(needed to make the installer^)...
  winget install -e --id JRSoftware.InnoSetup --silent --accept-package-agreements --accept-source-agreements
  call :findiscc
)
if defined ISCC ( "%ISCC%" installer.iss || exit /b 1 ) else ( echo Couldn't get Inno Setup - skipping the installer. The zip is ready. )
echo.
echo Built: %cd%\dist\epicfast\epicfast.exe
echo Share: %cd%\dist\epicfast.zip  (or dist\epicfast-setup.exe if it was built)
endlocal
exit /b 0

:findiscc
for %%p in ("%ProgramFiles(x86)%\Inno Setup 6\ISCC.exe" "%ProgramFiles%\Inno Setup 6\ISCC.exe" "%LOCALAPPDATA%\Programs\Inno Setup 6\ISCC.exe") do if exist %%p set ISCC=%%~p
exit /b 0
