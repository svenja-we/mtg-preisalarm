# MTG Preisalarm

Prüft einmal am Tag deine Archidekt-Sammlung gegen die aktuellen **Cardmarket-Trendpreise**
und schickt dir eine Push-Nachricht aufs Handy, wenn eine Karte stark im Preis steigt.

**So funktioniert es:**
Archidekt (Sammlung) → Scryfall (Cardmarket-Produkt-ID je Druck) → Cardmarket-Preis-Guide (täglich) → Vergleich mit den letzten Tagen → ntfy (Push)

Die Preise kommen direkt aus der öffentlichen Preisliste von Cardmarket, nicht aus Archidekt.
Foil-Karten werden mit dem Foil-Trend bewertet. Etched und andere Sonderfinishes zählen dabei als Foil.

---

## Einrichtung (ca. 10 Minuten)

### 1. ntfy aufs Handy
1. Installiere die App **ntfy** (App Store / Google Play, kostenlos).
2. Tippe auf **+** und abonniere ein Topic mit einem **zufälligen Namen**, z. B. `mtg-preise-` plus
   10 beliebige Buchstaben/Ziffern. Wer den Namen kennt, kann die Nachrichten lesen – also nicht teilen.
3. Server bleibt `ntfy.sh`.

### 2. GitHub-Repo anlegen
1. Auf github.com einloggen → **New repository** → Name z. B. `mtg-preisalarm` → **Private** → *Create*.
2. **Add file → Upload files** und den kompletten Inhalt dieses Ordners hochladen
   (auch den Ordner `.github` – falls dein Betriebssystem ihn versteckt: unter macOS `Cmd+Shift+.`,
   unter Windows „Ausgeblendete Elemente“ einblenden).
   Prüfe danach, dass im Repo die Datei `.github/workflows/preisalarm.yml` zu sehen ist.

### 3. ntfy-Topic als Secret eintragen
Repo → **Settings → Secrets and variables → Actions → New repository secret**
- Name: `NTFY_TOPIC`
- Secret: dein Topic-Name aus Schritt 1

### 4. Schreibrechte für den Workflow
Repo → **Settings → Actions → General → Workflow permissions** → **Read and write permissions** → *Save*.

### 5. Testen
Repo → **Actions** → links **MTG Preisalarm** → **Run workflow**
- erst mit Haken bei *Nur eine Test-Nachricht* → aufs Handy sollte „✅ MTG Preisalarm eingerichtet“ kommen
- dann ohne Haken → der erste echte Lauf (dauert ca. 8–10 Minuten, weil Archidekt langsam abgefragt wird)

Danach läuft es automatisch jeden Morgen.

---

## Gut zu wissen

- **Die ersten Tage gibt es keine Alarme.** Das Skript braucht erst einen Preisverlauf als Vergleich.
  Ab dem 2. Tag wird verglichen, mit voller Aussagekraft nach etwa einer Woche.
- **Alarm-Regel** (in `config.toml` änderbar): mindestens +30 % **und** +3 € gegenüber dem Median der
  letzten 7 Tage, aktueller Preis mindestens 1 €. Dieselbe Karte wird innerhalb von 7 Tagen nur erneut
  gemeldet, wenn sie seitdem noch einmal deutlich gestiegen ist.
- **Zustand und Sprache** unterscheidet der Cardmarket-Preis-Guide nicht. Es ist der allgemeine Trendpreis.
- **Fehler**: Ist Archidekt einmal nicht erreichbar, wird mit dem letzten Stand der Sammlung gerechnet und
  du bekommst einen Hinweis. Schlägt der ganze Lauf fehl, kommt eine ❌-Nachricht (und GitHub schickt eine E-Mail).
- **Kosten**: Bei einem privaten Repo verbraucht der Job ca. 10 Minuten pro Tag, das liegt deutlich im
  kostenlosen Kontingent von GitHub.

## Dateien

| Datei | Inhalt |
|---|---|
| `preisalarm.py` | das Skript (nur Python-Standardbibliothek) |
| `config.toml` | Schwellen, Sammlungs-ID, Optionen |
| `.github/workflows/preisalarm.yml` | täglicher Zeitplan bei GitHub |
| `data/history.json` | Preisverlauf (wird automatisch gepflegt) |
| `data/wert_verlauf.csv` | Gesamtwert der Sammlung pro Tag |
| `data/scryfall_map.json` | Zuordnung Scryfall → Cardmarket (Cache) |
| `data/alert_state.json` | welche Karte wann gemeldet wurde |
| `tests/` | Offline-Tests: `python -m unittest discover tests` |
