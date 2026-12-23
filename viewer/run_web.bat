@echo off
chcp 65001 >nul
title 페이지 캡처 뷰어
set "PY="
python -c "import sys; sys.exit(sys.version_info < (3,9))" >nul 2>nul && set "PY=python"
if not defined PY py -3 -c "import sys; sys.exit(sys.version_info < (3,9))" >nul 2>nul && set "PY=py -3"
if not defined PY (
  echo [안내] Python 3.9 이상이 필요합니다.
  echo   1. https://www.python.org/downloads/ 에서 받아 설치하세요.
  echo   2. 설치 첫 화면에서 "Add python.exe to PATH" 를 꼭 체크하세요.
  echo   3. 설치한 뒤 이 파일을 다시 더블클릭하세요.
  pause
  exit /b 1
)
%PY% "%~dp0viewer.py"
if errorlevel 1 pause
