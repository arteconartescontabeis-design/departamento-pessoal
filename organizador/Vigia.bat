@echo off
rem Modo campanha: mantem o Organizador no ar. Se o aplicativo cair, religa
rem sozinho em 10s, e a retomada automatica recoloca os trabalhos na esteira.
rem Para encerrar de vez: feche ESTA janela (e a do aplicativo, se sobrar).
cd /d "%~dp0"
:loop
rem outro Organizador ja responde? entao outra janela cuida dele — esta nao briga
rem (sem curl: nem todo Windows tem; o PowerShell esta em todos)
powershell -NoProfile -Command "try{$null=Invoke-WebRequest -UseBasicParsing 'http://localhost:8767/api/config' -TimeoutSec 2;exit 0}catch{exit 1}" >nul 2>&1 && goto jatem
taskkill /f /im python.exe >nul 2>&1
timeout /t 2 /nobreak >nul
echo [vigia] pasta: %~dp0
echo [vigia] iniciando o Organizador...
python app.py
echo.
echo [vigia] o aplicativo parou. Reiniciando em 10 segundos...
echo         (feche esta janela agora se quiser encerrar de vez)
timeout /t 10 /nobreak >nul
goto loop

:jatem
echo [vigia] ja ha um Organizador no ar em outra janela — esta aqui pode ser fechada.
pause
exit /b 0
