@echo off
chcp 65001 > nul
echo.
echo ======================================================
echo           URUCHAMIANIE MOODLE SCRAPERA
echo ======================================================
echo.
if not exist .venv (
    echo [BŁĄD] Wirtualne środowisko .venv nie istnieje.
    echo Uruchom polecenia instalacyjne z sekcji Instalacja w pliku README.md.
    echo.
    pause
    exit /b
)
.\.venv\Scripts\python.exe moodle_scraper.py
echo.
echo Naciśnij dowolny klawisz, aby zamknąć okno...
pause > nul
