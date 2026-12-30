@echo off
title Chartbot with the agent in a browser window
cd /d "%~dp0"
call python -c "import langgraph.checkpoint.sqlite, langchain_core, playwright, mcp, fastapi, uvicorn" 2>nul
if errorlevel 1 (
  echo Some Python packages are missing. Press a key to install the ones in requirements.txt, or close this window to cancel.
  pause >nul
  call python -m pip install -r requirements.txt
  if errorlevel 1 (pause & exit /b 1)
)
rem The key is asked for here and only kept in memory while this window is open.
powershell -NoProfile -Command ^
  "$env:AGENT_WINDOW = 'on';" ^
  "if (-not $env:GROQ_API_KEY -and -not $env:GEMINI_API_KEY -and -not $env:AGENT_PROVIDER) {" ^
  "  $key = Read-Host 'Paste your Groq key (it stays hidden)' -AsSecureString;" ^
  "  $env:GROQ_API_KEY = [Net.NetworkCredential]::new('', $key).Password;" ^
  "  $key = Read-Host 'Optional: a Gemini key takes over when Groq reaches its limit (press Enter to skip)' -AsSecureString;" ^
  "  if ($key.Length) { $env:GEMINI_API_KEY = [Net.NetworkCredential]::new('', $key).Password } };" ^
  "Start-Job { for ($i = 0; $i -lt 90; $i++) { try { Invoke-WebRequest -UseBasicParsing http://127.0.0.1:8000/api/health | Out-Null; Start-Process http://127.0.0.1:8000/agent; break } catch { Start-Sleep 1 } } } | Out-Null;" ^
  "python -m uvicorn app.main:app --host 127.0.0.1 --port 8000"
pause
