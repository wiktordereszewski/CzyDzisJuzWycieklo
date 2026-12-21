# Czy dziś już wyciekło?

**[czydzisjuzwycieklo.pl](https://czydzisjuzwycieklo.pl/)**

Minimalistyczna, samoobsługowa strona sprawdzająca, czy dziś potwierdzono nowy wyciek danych w Polsce (lub w dużym globalnym serwisie realnie używanym przez Polaków).

## Jak to działa

1. **GitHub Actions** (wyzwalany punktualnie przez zewnętrzny harmonogram `workflow_dispatch`) uruchamia regularne skany w ciągu dnia oraz nocny refresh `og.png` po północy bez wywoływania LLM.
2. `scripts/check_leaks.py` pobiera wpisy z ostatnich 48 godzin z 15 bezpośrednich polskich kanałów RSS (`scripts/feeds.json`: portale security, CERT Polska oraz duże polskie serwisy tech/biznes/news z lokalnym pre-filtrem słów kluczowych) i przekazuje je do **Gemini API** (`gemini-3.5-flash-lite` z automatycznym retry i fallbackiem na `gemini-3.1-flash-lite`).
   - Każdy nowy kandydat wykryty z RSS przechodzi dodatkowo **2. etap weryfikacji (fact-check pełnej treści artykułu)** — skrypt pobiera artykuł i sprawdza datę faktycznego ujawnienia, potwierdzenie wycieku w treści oraz wpływ na użytkowników w Polsce.
   - Do historii trafiają wyłącznie **potwierdzone, świeże** wycieki danych (bez plotek, DDoS-ów, podsumowań starych incydentów, czystych awarii czy samych podatności CVE) ze **zweryfikowanym linkiem** z pobranych RSS-ów.
3. `data/leaks.json` jest commitowany do `main` **tylko wtedy**, gdy pojawi się nowy wyciek.
4. `scripts/build_site.py` buduje statyczną stronę (`site/`), wstrzykuje aktualną listę źródeł z `scripts/feeds.json`, generuje dynamiczny obrazek `og.png` (`1200x630`), wersjonuje `styles.css`/`app.js` hashem i publikuje całość na **GitHub Pages**.

## Prywatność

- Brak własnych plików cookies, analityki, trackerów i zewnętrznych zasobów (fonty `.woff2` są hostowane lokalnie).
- Hosting zapewnia GitHub Pages (który może zapisywać standardowe logi serwera, w tym adres IP).
- Strona automatycznie cytuje doniesienia monitorowanych mediów z linkiem do źródła i nie publikuje własnych ustaleń.

## Jak cofnąć fałszywy alarm

1. Usuń błędny wpis z tablicy `"leaks"` w `data/leaks.json`.
2. Dodaj jego `"id"` (albo `"sourceUrl"`) do tablicy `"ignored"`, żeby bot nie dodał go ponownie.
3. Zrób commit na `main` (workflow sam przebuduje i wdroży stronę bez wołania Gemini).

## Uruchomienie lokalne i testy

```bash
# Budowa i podgląd lokalny
python scripts/build_site.py --out dist
python -m http.server 8000 -d dist

# Suchy test pobierania RSS (bez klucza API)
python scripts/check_leaks.py --dry-run-rss

# Testy jednostkowe
python -m unittest discover -s scripts -p "test_*.py" -v
```
