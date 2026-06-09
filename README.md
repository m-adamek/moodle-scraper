# Moodle Scraper

Automatyczny scraper materiałów z Moodle/e-uczelnia z logowaniem CAS przez Playwright.

## Instalacja

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m playwright install chromium
```

## Użycie

Pierwsze uruchomienie otworzy przeglądarkę. Zaloguj się ręcznie przez CAS, poczekaj aż Moodle pokaże kurs albo pulpit, wróć do terminala i naciśnij Enter. Sesja zostanie zapisana w `state.json`.

```powershell
.\.venv\Scripts\python.exe moodle_scraper.py `
  --login-url "https://adres-uczelni.example/cas/login" `
  --course-url "https://moodle.example/course/view.php?id=123"
```

Kolejne uruchomienia użyją zapisanej sesji. Gdy sesja wygaśnie:

```powershell
.\.venv\Scripts\python.exe moodle_scraper.py `
  --login-url "https://adres-uczelni.example/cas/login" `
  --course-url "https://moodle.example/course/view.php?id=123" `
  --reset-session
```

## Wynik

Program tworzy katalog `downloads/Nazwa Kursu/`, foldery sekcji Moodle oraz archiwum:

```text
downloads/
  Nazwa Kursu/
    Sekcja 1/
    Sekcja 2/
  Nazwa Kursu.zip
```

Błędy i pominięte zasoby są zapisywane w `downloads/moodle_scraper.log`.

## Uwagi

Moodle bywa mocno konfigurowany przez uczelnie. Jeśli dana instancja używa niestandardowych selektorów sekcji lub linków, najczęściej wystarczy dopisać selektor w `SECTION_SELECTORS`, `SECTION_TITLE_SELECTORS` albo rozszerzyć `looks_like_file_url()`.
