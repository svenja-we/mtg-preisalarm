# MTG Preisalarm

Prüft einmal am Tag deine Archidekt-Sammlung gegen die aktuellen **Cardmarket-Trendpreise**,
schickt dir eine Push-Nachricht aufs Handy, wenn eine Karte stark im Preis steigt, und baut eine
**Übersichtsseite** mit Kartenbildern, Wertverlauf, Gewinnern/Verlierern und Statistiken.

**So funktioniert es:**
Archidekt (Sammlung, nur auf Wunsch) → Scryfall (Cardmarket-ID, Bild, Farbe, Typ) → Cardmarket-Preis-Guide (täglich)
→ Vergleich mit den letzten Tagen → ntfy (Push) + Übersichtsseite (GitHub Pages)

Die Preise kommen direkt aus der öffentlichen Preisliste von Cardmarket, nicht aus Archidekt.
Foil-Karten werden mit dem Foil-Trend bewertet. Etched und andere Sonderfinishes zählen dabei als Foil.

---

## Einrichtung (ca. 15 Minuten)

### 1. ntfy aufs Handy
1. Installiere die App **ntfy** (App Store / Google Play, kostenlos).
2. Tippe auf **+** und abonniere ein Topic mit einem **zufälligen Namen**, z. B. `mtg-preise-` plus
   10 beliebige Buchstaben/Ziffern. Wer den Namen kennt, kann die Nachrichten lesen – also nicht teilen.
3. Server bleibt `ntfy.sh`.

### 2. GitHub-Repo anlegen
1. Auf github.com einloggen → **New repository** → Name z. B. `mtg-preisalarm` → **Public** → *Create*.
   (Öffentlich, damit GitHub Pages kostenlos ist. Der ntfy-Name bleibt als Secret trotzdem unsichtbar.)
2. **Add file → Upload files** und den kompletten Inhalt dieses Ordners hochladen
   (auch den Ordner `.github` – falls dein Betriebssystem ihn versteckt: unter macOS `Cmd+Shift+.`,
   unter Windows „Ausgeblendete Elemente“ einblenden).
   Prüfe danach, dass im Repo die Dateien `.github/workflows/preisalarm.yml` und `docs/index.html` zu sehen sind.

### 3. ntfy-Topic als Secret eintragen
Repo → **Settings → Secrets and variables → Actions → New repository secret**
- Name: `NTFY_TOPIC`
- Secret: dein Topic-Name aus Schritt 1

### 4. Schreibrechte für den Workflow
Repo → **Settings → Actions → General → Workflow permissions** → **Read and write permissions** → *Save*.

### 5. Übersichtsseite einschalten
Repo → **Settings → Pages** → *Source*: **Deploy from a branch** → Branch **main**, Ordner **/docs** → *Save*.
Nach ein bis zwei Minuten steht oben die Adresse, z. B. `https://DEIN-NAME.github.io/mtg-preisalarm/`.
Die Seite zeigt Daten, sobald der erste Lauf (Schritt 6) durch ist.

### 6. Testen und erster Lauf
Repo → **Actions** → links **MTG Preisalarm** → **Run workflow**
- erst mit Haken bei *Nur eine Test-Nachricht* → aufs Handy sollte „✅ MTG Preisalarm eingerichtet“ kommen
- dann mit Haken bei **Sammlung neu laden** → der erste echte Lauf (ca. 8–10 Minuten)

Danach läuft es automatisch jeden Morgen.

---

## Sammlung aktualisieren

Der tägliche automatische Lauf liest die Sammlung **nicht** neu ein, sondern rechnet mit dem zuletzt
gespeicherten Stand deiner Sammlung. Wenn du Karten in Archidekt hinzugefügt oder entfernt hast:

**Actions → MTG Preisalarm → Run workflow → Haken bei „Sammlung neu laden“ → Run workflow**

Bei mehreren Sammlungen werden standardmäßig alle neu geladen. Um nur eine neu zu laden, trägst du zusätzlich
ihren Namen (z. B. `mika`) im Feld „nur_sammlung“ ein.

## Wunsch-Decks

Lege in Archidekt zwei Deck-Ordner an: **Besitze** für deine vorhandenen Decks und **Wunsch** für die,
die du dir holen möchtest, und verschiebe die Decks hinein (direkt in den Ordner, nicht in Unterordner).
Ordner und Decks müssen öffentlich sein, private und ungelistete werden nicht gefunden. Die Ordnernamen
kannst du in `config.toml` unter `[decks]` ändern.

Deine vorhandenen Decks stehen im Reiter **Meine Decks**, mit Wert und allen Karten.
Die Übersichtsseite zeigt außerdem je Wunsch-Deck die fehlenden Karten, ihre Kosten und den Verlauf:

- Gezählt wird nur das Main Board (mit Commander), ohne Maybeboard und Sideboard. Standardländer zählen nicht.
- Vorhanden ist eine Karte, wenn sie in der Sammlung oder in einem Besitze-Deck steckt, egal in welchem Druck.
- Preis ist der günstigste Cardmarket-Trend über alle Drucke (Foil oder Nonfoil).
- Jedes Wunsch-Deck wird für sich gerechnet. Brauchen zwei dieselbe Karte, zählt sie zweimal.
- Die Decks werden bei jedem Lauf neu gelesen, die Sammlung weiterhin nur auf Wunsch.

## Kartenvorschläge (EDHREC)

Für jedes Deck mit Commander (Karte in der Archidekt-Kategorie „Commander“) in „Besitze“ und „Wunsch“ zeigt die Seite
Vorschläge: beliebte Karten dieses Commanders auf EDHREC, die noch nicht im Deck stehen. Bei Wunsch-Decks unter
„Vorschläge“ im Kartenfilter, bei Meine Decks über den Schalter „Vorschläge“.

- Jede Karte zeigt, ob du sie schon hast (Sammlung oder anderes Besitze-Deck) oder was die günstigste Version kostet.
- Filter: Alle / Schon vorhanden / Fehlen, Sortierung nach Beliebtheit oder Synergie.
- Die Daten kommen aus den öffentlichen JSON-Dateien von EDHREC (keine offizielle Schnittstelle). Pro Commander
  gibt es höchstens eine Abfrage pro Woche (`data/edhrec.json`). Ändert EDHREC das Format, fehlen nur die Vorschläge.
- Preise für neue Vorschläge werden schrittweise geholt (höchstens 400 Karten pro Lauf), bis dahin steht „Preis folgt“.
- Ausschalten: in `config.toml` unter `[suggestions]` `enabled = false`.

## Preisalarm für Wunschkarten

Wird eine fehlende Karte aus einem Wunsch-Deck deutlich günstiger (Standard: mindestens 20 % **und** 1 €
unter dem Median der letzten 7 Tage), kommt eine eigene ntfy-Nachricht 💸. Die Werte stehen in
`config.toml` unter `[wish_alarm]`. Die ersten Alarme sind erst möglich, wenn ein Preisverlauf da ist.

## Verkaufskandidaten

Der Reiter **Verkaufen** zeigt Karten ab 10 € (`[sell]` in `config.toml`), die in keinem Besitze-Deck
stecken und von keinem Wunsch-Deck gebraucht werden. Ohne `Besitze`-Ordner zählt die ganze Sammlung als frei.

## Tauschbörse

Bei mehreren Sammlungen zeigt die Seite, wer wem eine fehlende Karte geben kann:

- **Gesucht** ist, was in einem Deck im Ordner `Wunsch` fehlt.
- **Tauschbar** ist, was die andere Person in der Sammlung hat und in keinem Deck in `Besitze` steckt.
  Ohne `Besitze`-Ordner gilt deshalb ihre ganze Sammlung als tauschbar.
- Maßgeblich ist der zuletzt eingelesene Stand der Sammlung.

## Mehrere Sammlungen (z. B. Freunde)

In `config.toml` steht pro Sammlung ein `[[collections]]`-Block (Name + Archidekt-ID, die Sammlung muss dort
öffentlich sein). Aktuell: **Ich** und **Mika**. Weitere Freunde: Block kopieren, Name und ID ändern.

- **Nachricht:** Alle Sammlungen laufen durch dieselbe Prüfung und kommen in **einer** ntfy-Nachricht. Dahinter
  steht, wem die Karte gehört (`– Mika` bzw. `– Ich 2×, Mika 3×`), plus der Wertzuwachs pro Person.
- **Übersichtsseite:** Oben schaltest du zwischen *Alle / Ich / Mika* um. Das filtert alles (Wert, Verlauf, Bewegungen,
  Galerie, Aufschlüsselung, Alarme). Die Auswahl steht in der Adresse, z. B. `…/?sammlung=mika`.
- Eine neu hinzugefügte Sammlung wird beim nächsten Lauf automatisch einmal eingelesen.
- Ist eine Sammlung nicht erreichbar, läuft der Rest trotzdem, und du bekommst einen Hinweis.

Oben auf der Übersichtsseite steht, wann die Sammlung zuletzt eingelesen wurde.
(Ausnahme: Gibt es noch gar keinen gespeicherten Stand, lädt der Lauf sie einmal automatisch.)

## Gut zu wissen

- **Die ersten Tage gibt es keine Alarme und kaum Bewegungen auf der Seite.** Das Skript braucht erst
  einen Preisverlauf als Vergleich. Ab dem 2. Tag wird verglichen, mit voller Aussagekraft nach etwa einer Woche.
- **Alarm-Regel** (in `config.toml` änderbar): mindestens +30 % **und** +3 € gegenüber dem Median der
  letzten 7 Tage, aktueller Preis mindestens 1 €. Dieselbe Karte wird innerhalb von 7 Tagen nur erneut
  gemeldet, wenn sie seitdem noch einmal deutlich gestiegen ist.
- **Zustand und Sprache** unterscheidet der Cardmarket-Preis-Guide nicht. Es ist der allgemeine Trendpreis.
- **Fehler**: Ist Archidekt beim Neuladen nicht erreichbar, wird mit dem gespeicherten Stand gerechnet und
  du bekommst einen Hinweis. Schlägt der ganze Lauf fehl, kommt eine ❌-Nachricht (und GitHub schickt eine E-Mail).
- **Kosten**: In einem öffentlichen Repo sind GitHub Actions und GitHub Pages kostenlos.
- **Öffentlich heißt**: Wer die Adresse der Seite oder des Repos kennt, sieht deine Sammlung mit Preisverlauf.

## Dateien

| Datei | Inhalt |
|---|---|
| `preisalarm.py` | das Skript (nur Python-Standardbibliothek) |
| `config.toml` | Schwellen, Sammlungs-ID, Optionen |
| `.github/workflows/preisalarm.yml` | täglicher Zeitplan bei GitHub, Haken „Sammlung neu laden“ |
| `docs/index.html` | die Übersichtsseite |
| `docs/data.json` | Daten für die Seite (wird automatisch erzeugt) |
| `data/collection_<name>.json` | gespeicherter Stand je Sammlung |
| `data/wert_verlauf_owner.json` | Gesamtwert pro Sammlung und Tag |
| `data/history.json` | Preisverlauf (60 Tage) |
| `data/wert_verlauf.csv` | Gesamtwert der Sammlung pro Tag |
| `data/scryfall_map.json` | Zuordnung Scryfall → Cardmarket, Bilder, Farben (Cache) |
| `data/alert_state.json`, `data/alerts_log.json` | welche Karte wann gemeldet wurde |
| `tests/` | Offline-Tests: `python -m unittest discover tests` |
