@echo off
setlocal EnableExtensions DisableDelayedExpansion
rem Place beside MammoSoon.exe, or pass the extracted MammoSoon folder.
set "app=%~dp0MammoSoon.exe"
if not exist "%app%" set "app=%~dp0MammoSoon\MammoSoon.exe"
if not exist "%app%" set "app=%~dp0workstation\MammoSoon\MammoSoon.exe"
if not "%~1"=="" set "app=%~f1\MammoSoon.exe"
if not exist "%app%" (
  echo Place this file next to the extracted MammoSoon.exe and run again.
  goto failed
)
ver
echo Synthetic OCR self-test only. No screen capture or config changes.
echo Each run reports two different cursors on the built-in 1400 x 1750 image.
echo The second measurement uses a warmed engine. Compare the same cursor.
set "out=%TEMP%\MammoSoon-check-%RANDOM%-%RANDOM%"
mkdir "%out%" || goto failed
echo Results in "%out%"
echo.
echo [1/2] Current settings, including any backend override
call :measure current
if errorlevel 1 echo Current settings failed. Trying ONNX Runtime independently.
echo.
echo [2/2] ONNX Runtime reference
set "MAMMO_OCR_BACKEND=onnxruntime"
call :measure reference
if errorlevel 1 goto failed
echo.
"%SystemRoot%\System32\findstr.exe" /B /C:"OCR backend: openvino " "%out%\current.txt" >nul 2>nul
if errorlevel 1 (
  echo OpenVINO was not confirmed. Review the current test result.
  goto failed
)
"%SystemRoot%\System32\findstr.exe" /B /C:"SELFTEST PASSED" "%out%\current.txt" >nul || goto failed
echo Both self-tests passed. OpenVINO is active for the first run.
echo For actual latency use the in-app 5MP OCR test on your workstation.
if /I not "%~2"=="--quiet" pause
exit /b 0

:measure
start "" /wait "%app%" --selftest --selftest-out "%out%\%~1.txt"
if errorlevel 1 exit /b 1
if not exist "%out%\%~1.txt" exit /b 1
"%SystemRoot%\System32\findstr.exe" /B /C:"Mammo Soon" /C:"OCR backend:" /C:"SELFTEST" "%out%\%~1.txt"
"%SystemRoot%\System32\findstr.exe" /B /C:"SELFTEST PASSED" "%out%\%~1.txt" >nul || exit /b 1
if "%~1"=="reference" (
  "%SystemRoot%\System32\findstr.exe" /B /C:"OCR backend: onnxruntime " "%out%\reference.txt" >nul || exit /b 1
)
exit /b 0

:failed
echo Check incomplete. See messages above.
if /I not "%~2"=="--quiet" pause
exit /b 1
