# LocalActions — macOS workflow runner

Lokalny prototyp runnera workflow GitHub Actions. Aplikacja Flask działa wyłącznie na `127.0.0.1`, analizuje YAML, klonuje wskazane repozytorium (jeśli nie ma lokalnej kopii), uruchamia ograniczony zestaw komend Swift/Xcode i udostępnia znalezione artefakty do pobrania.

## Wymagania

- macOS
- Python 3.10+
- Git
- Xcode lub Xcode Command Line Tools (zależnie od projektu)

## Uruchomienie

```bash
git clone https://github.com/Eksemekse-dev/Workflow-runner-Mac-os-.git
cd Workflow-runner-Mac-os-
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
python app.py
```

Otwórz w przeglądarce: http://127.0.0.1:5000

## Obsługiwany zakres prototypu

- Workflow musi zawierać joby z `runs-on: macos-...`.
- Obsługiwane komendy: `swift build`, `swift test` oraz wybrane polecenia `xcodebuild`.
- `actions/checkout`, `actions/setup-python`, `actions/setup-node` i `maxim-lobanov/setup-xcode` są rozpoznawane, ale nie są wykonywane.
- Nieobsługiwane akcje, skrypty i operatory powłoki są zgłaszane podczas analizy.
- Repozytorium jest klonowane do katalogu `repositories/` tylko wtedy, gdy lokalna kopia nie istnieje. Istniejąca kopia nie jest automatycznie aktualizowana.
- Artefakty `.dmg`, `.pkg`, `.ipa`, `.zip`, `.app` i `.xcarchive` są wykrywane po buildzie; katalogi aplikacji są pakowane do ZIP.

## Ważne

To nie jest pełna implementacja GitHub Actions. Akcje `uses`, cache, macierze, sekrety, zmienne środowiskowe, zależności między jobami i pełna semantyka workflow nie są jeszcze obsługiwane.

Uruchamiaj buildy wyłącznie dla repozytoriów, których kodowi ufasz. Sam proces kompilacji może wykonywać kod dostarczony przez projekt (np. pluginy Swift Package Manager). Serwer jest ograniczony do loopback i nie powinien być wystawiany do sieci.

## Struktura

- `app.py` — backend Flask, walidacja workflow, proces builda i pobieranie artefaktów
- `templates/index.html` — interfejs
- `static/style.css` — style
- `static/app.js` — analiza, logi i status builda
- `repositories/` — lokalne kopie repozytoriów
- `builds/` — spakowane artefakty aplikacji
