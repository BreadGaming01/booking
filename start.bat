@echo off
setlocal
cd /d "%~dp0"
echo == Chaddinox launcher ==

set "PY=python"
where py >nul 2>nul && set "PY=py -3"
%PY% --version >nul 2>nul
if errorlevel 1 (
  echo Python 3.10 or newer is required. Install it from https://python.org
  exit /b 1
)

if not exist .venv (
  echo Creating virtual environment...
  %PY% -m venv .venv
)
call .venv\Scripts\activate.bat

echo Installing dependencies...
python -m pip install --quiet --upgrade pip
python -m pip install --quiet -r requirements.txt

if not exist .env (
  echo Creating .env from .env.example...
  copy .env.example .env >nul
)
python -c "import pathlib,secrets; p=pathlib.Path('.env'); s=p.read_text(encoding='utf-8'); s=s.replace('SECRET_KEY=change-me-to-a-long-random-string','SECRET_KEY='+secrets.token_hex(32)); p.write_text(s,encoding='utf-8')"

if not exist static\uploads\posters mkdir static\uploads\posters

echo Initializing database...
python -c "from app import create_app; create_app()"

echo.
echo Chaddinox is ready at http://127.0.0.1:5000
echo Press Ctrl+C to stop.
echo.
python app.py
endlocal
