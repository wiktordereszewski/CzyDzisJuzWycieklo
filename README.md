# Czy dziś już wyciekło?

Minimalistyczna, samoobsługowa strona-mem sprawdzająca, czy dziś potwierdzono nowy wyciek danych w Polsce (lub w dużym globalnym serwisie realnie używanym przez Polaków).

## Jak to działa

1. **GitHub Actions** uruchamia się co 3 godziny w ciągu dnia (plus lekki refresh ok. 00:05 czasu polskiego bez wywoływania LLM, żeby przestawić kafelek `og.png` po północy).
2. `scripts/check_leaks.py` pobiera świeże wpisy z bezpośrednich kanałów RSS (`scripts/feeds.json` — portale security + Have I Been Pwned + największe polskie portale tech/biznes/news z lokalnym pre-filtrem słów kluczowych) z ostatnich 48 godzin i przekazuje je do **Gemini API** (`gemini-3.5-flash-lite`).
   - Domyślnie (`SEARCH_GROUNDING=off`) skrypt analizuje wyłącznie pobrane RSS-y, dzięki czemu działa w 100% na darmowym tierze bez błędów `429`. Jeśli podepniesz billing, możesz przełączyć `SEARCH_GROUNDING` na `auto` (lub `on`).
   - Zapisywane są wyłącznie **potwierdzone** wycieki danych ze **zweryfikowanym linkiem** (obecnym w RSS lub w wynikach groundingu) i z ostatnich 2 dni.
3. `data/leaks.json` jest commitowany do `main` **tylko wtedy**, gdy pojawi się nowy wyciek (zero śmieciowych commitów w historii).
4. `scripts/build_site.py` kopiuje statyczny frontend (`site/`, w tym lokalne fonty `.woff2` — zero zapytań do Google Fonts) do `dist/`, wstrzykuje listę źródeł z `scripts/feeds.json`, generuje dynamiczny obrazek `og.png` (`1200x630`), uzupełnia meta tagi Open Graph i publikuje wszystko na **GitHub Pages**.

## Szybkie uruchomienie na GitHubie (4 kroki)

1. **Wypchnij repo na GitHuba** (gałąź `main`).
2. **Włącz GitHub Pages:** `Settings → Pages → Build and deployment → Source: GitHub Actions`.
3. **Dodaj klucz Gemini API:**
   - Wygeneruj klucz w [Google AI Studio](https://aistudio.google.com/apikey).
   - W repo wejdź w `Settings → Secrets and variables → Actions → New repository secret`.
   - Nazwa: `GEMINI_API_KEY`, wartość: Twój klucz.
4. **Odpal pierwszy skan:** zakładka `Actions → Sprawdź wycieki i wdróż stronę → Run workflow`.

### Opcjonalne zmienne repo (`Settings → Secrets and variables → Actions → Variables`)

| Zmienna | Domyślna | Opis |
| --- | --- | --- |
| `SEARCH_GROUNDING` | `off` | `off` (tylko bezpośrednie RSS-y, zalecane na Free tier i ze względu na ToS), `auto` lub `on`. |
| `GEMINI_MODEL` | `gemini-3.5-flash-lite` | Nadpisanie identyfikatora modelu Gemini. |

### Własna domena (opcjonalnie)

Dodaj w katalogu głównym plik `CNAME` z samą nazwą domeny (np. `czydzisjuzwycieklo.pl`) i ustaw rekordy DNS zgodnie z instrukcją GitHub Pages. `build_site.py` skopiuje `CNAME` do `dist/` i użyje go w tagach Open Graph.

## Jak cofnąć fałszywy alarm

1. Otwórz `data/leaks.json`.
2. Usuń błędny obiekt z tablicy `"leaks"`.
3. Dodaj jego `"id"` (albo `"sourceUrl"`) do tablicy `"ignored"`, żeby bot nie dodał go ponownie przy kolejnym uruchomieniu.
4. Zrób commit — workflow sam przebuduje i wdroży stronę bez wołania Gemini.

## Podgląd lokalny

```bash
python scripts/build_site.py --out dist
python -m http.server 8000 -d dist
```

Następnie otwórz `http://localhost:8000/`.
Możesz też testować samo pobieranie RSS-ów bez klucza API:

```bash
python scripts/check_leaks.py --dry-run-rss
```

Oraz uruchomić testy jednostkowe:

```bash
python -m unittest discover -s scripts -p "test_*.py" -v
```
