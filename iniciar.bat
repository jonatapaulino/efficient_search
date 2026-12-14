@echo off
cd /d %~dp0
docker info >nul 2>&1
if errorlevel 1 (
  echo.
  echo [ERRO] O Docker nao respondeu. Abra o Docker Desktop, espere ele ficar
  echo        pronto e rode este arquivo de novo.
  pause
  exit /b 1
)
if not exist .env (
  echo .env nao encontrado - criando a partir do .env.example, com senhas novas...
  powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0ferramentas\criar-env.ps1"
  if not exist .env copy .env.example .env >nul
)
echo ==========================================
echo   Coletor de Dados Publicos - subindo o sistema
echo ==========================================
docker compose up -d
if errorlevel 1 (
  echo.
  echo [ERRO] Falha ao subir. O Docker Desktop esta aberto?
  pause
  exit /b 1
)
echo.
echo Sistema no ar! Painel: http://localhost:8000/ui
echo (os PDFs baixados caem em downloads\)
echo.
start http://localhost:8000/ui
pause
