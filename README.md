# KlinikaMed — System Rezerwacji Wizyt



Aplikacja webowa umożliwiająca pacjentom rezerwację wizyt online w czasie rzeczywistym, symulację płatności (BLIK, karta, płatność na miejscu), zarządzanie grafikiem pracy przez terapeutów oraz administrację personelem i saldami przez administratora.



**Autorzy:** Bartosz Kamiński (284100), Wiktor Frątczak (284144)  

**Technologie:** Python (Flask, SQLAlchemy), MariaDB / MySQL (XAMPP), HTML, CSS, JavaScript



---



## Jak uruchomić projekt



1. **Pobierz repozytorium i utwórz środowisko wirtualne:**

```bash

git clone https://github.com/xVit3Q/Klinika_BazyDanych.git

cd Klinika_BazyDanych

python -m venv .venv

```



2. **Aktywuj środowisko i zainstaluj pakiety:**

```bash

# Windows:
.venv\Scripts\activate

# Linux / macOS:
source .venv/bin/activate

pip install -r requirements.txt

```


3. **Konfiguracja połączenia i konta administratora (`.env`)**

Skopiuj plik wzorcowy `.env.example` do nowego pliku o nazwie `.env` w głównym katalogu projektu:

```bash
# Windows (PowerShell / CMD):
copy .env.example .env

# Linux / macOS:
cp .env.example .env
```


4. **Uruchom bazę danych w XAMPP:**

* Włącz moduł **MySQL** w panelu XAMPP.

* Wejdź w **phpMyAdmin** (`http://localhost/phpmyadmin`) i utwórz pustą bazę danych o nazwie `klinika_db` (kodowanie `utf8mb4_general_ci`).

---

5. **Zasil bazę danymi testowymi i uruchom serwer:**

```bash

python -m app.database.seed --clear --init --yes

python run.py

```

Aplikacja uruchomi się pod adresem: `http://127.0.0.1:5000`



* Domyślny login administratora: **`admin`**

* Domyślne hasło administratora: **`1234`**

* Konto administratora nie jest tworzone przez formularz rejestracji — system rozpoznaje je automatycznie na podstawie wartości wpisanych w pliku `.env`.

## Testy automatyczne
Projekt zawiera zestaw 9 testów automatycznych End-to-End w katalogu `tests/`

1. Pobierz sterownik przeglądarki Chromium
```bash
playwright install chromium
```

2. Uruchom testy
```bash
# Tryb szybki (w tle):
pytest -v

# Tryb z podglądem przeglądarki na żywo:
pytest -v --headed --slowmo 600
```
