#!/usr/bin/env python3
"""MTG Preisalarm.

Lädt die öffentliche Archidekt-Sammlung, ordnet jede Karte über Scryfall ihrer
Cardmarket-Produkt-ID zu, holt den täglichen Cardmarket-Preis-Guide und schickt
über ntfy eine Nachricht, wenn eine Karte stark im Preis gestiegen ist.

Nur Python-Standardbibliothek, keine Installation nötig (Python 3.11+).
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import statistics
import sys
import time
import tomllib
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent
DATA = ROOT / "data"
USER_AGENT = "mtg-preisalarm/1.0 (privates Sammlungs-Tool)"

ARCHIDEKT_URL = "https://archidekt.com/api/collection/{cid}/?page={page}"
SCRYFALL_COLLECTION_URL = "https://api.scryfall.com/cards/collection"
PRICE_GUIDE_URL = "https://downloads.s3.cardmarket.com/productCatalog/priceGuide/price_guide_1.json"

FINISH_LABEL = {"nonfoil": "", "foil": "Foil"}


class FetchError(RuntimeError):
    pass


# --------------------------------------------------------------------------- HTTP

def http_request(url: str, *, data: bytes | None = None, headers: dict | None = None,
                 timeout: int = 120, retries: int = 6, sleep=time.sleep) -> bytes:
    """GET/POST mit Wiederholung bei 429 und Serverfehlern."""
    hdrs = {"User-Agent": USER_AGENT, "Accept": "application/json"}
    hdrs.update(headers or {})
    last_err = None
    for attempt in range(retries):
        req = urllib.request.Request(url, data=data, headers=hdrs,
                                     method="POST" if data is not None else "GET")
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.read()
        except urllib.error.HTTPError as e:
            last_err = e
            if e.code == 429 or e.code >= 500:
                retry_after = e.headers.get("Retry-After") if e.headers else None
                try:
                    wait = float(retry_after) if retry_after else 30.0 * (attempt + 1)
                except ValueError:
                    wait = 30.0 * (attempt + 1)
                log(f"  HTTP {e.code} bei {short(url)} – warte {wait:.0f}s (Versuch {attempt + 1}/{retries})")
                sleep(min(wait, 300))
                continue
            raise FetchError(f"HTTP {e.code} bei {short(url)}") from e
        except (urllib.error.URLError, TimeoutError) as e:
            last_err = e
            log(f"  Netzwerkfehler bei {short(url)}: {e} – neuer Versuch")
            sleep(10.0 * (attempt + 1))
    raise FetchError(f"{short(url)} nicht erreichbar: {last_err}")


def short(url: str) -> str:
    return url.split("?")[0][:90]


def log(msg: str) -> None:
    print(msg, flush=True)


# --------------------------------------------------------------------------- Daten-Dateien

def load_json(name: str, default):
    p = DATA / name
    if p.exists():
        return json.loads(p.read_text(encoding="utf-8"))
    return default


def save_json(name: str, obj, *, pretty: bool = False) -> None:
    DATA.mkdir(parents=True, exist_ok=True)
    p = DATA / name
    tmp = p.with_suffix(".tmp")
    if pretty:
        tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=1, sort_keys=True), encoding="utf-8")
    else:
        tmp.write_text(json.dumps(obj, ensure_ascii=False, separators=(",", ":"), sort_keys=True),
                       encoding="utf-8")
    tmp.replace(p)


# --------------------------------------------------------------------------- 1. Archidekt

def finish_of(entry: dict) -> str:
    """Archidekt 'modifier' (Normal/Foil/Etched/...) -> nonfoil | foil."""
    mod = (entry.get("modifier") or "").lower()
    if entry.get("foil") or (mod and mod != "normal"):
        return "foil"  # Etched & Co. werden wie Foil bewertet
    return "nonfoil"


def fetch_collection(collection_id: int, page_delay: float, http=http_request, sleep=time.sleep) -> list[dict]:
    """Alle Einträge der Sammlung, zusammengefasst pro (Scryfall-ID, Finish)."""
    page, items, expected = 1, {}, None
    while True:
        raw = http(ARCHIDEKT_URL.format(cid=collection_id, page=page))
        try:
            body = json.loads(raw)
        except json.JSONDecodeError as e:
            raise FetchError(f"Archidekt Seite {page}: keine JSON-Antwort") from e
        expected = body.get("count", expected)
        for e in body.get("results", []):
            card = e.get("card") or {}
            uid = card.get("uid")
            if not uid:
                continue
            fin = finish_of(e)
            key = f"{uid}:{fin}"
            if key not in items:
                items[key] = {
                    "scryfall_id": uid,
                    "finish": fin,
                    "quantity": 0,
                    "name": card.get("name") or (card.get("oracleCard") or {}).get("name", "?"),
                    "set": ((card.get("edition") or {}).get("editioncode") or "").upper(),
                    "collector_number": card.get("collectorNumber", ""),
                }
            items[key]["quantity"] += int(e.get("quantity") or 1)
        if page % 20 == 0:
            log(f"  Archidekt: Seite {page} gelesen")
        if not body.get("next"):
            break
        page += 1
        sleep(page_delay)
    total_rows = sum(1 for _ in items)
    log(f"  Archidekt: {page} Seiten, {expected} Einträge, {total_rows} verschiedene Karten/Finishes")
    return list(items.values())


# --------------------------------------------------------------------------- 2. Scryfall-Zuordnung

def update_mapping(collection: list[dict], mapping: dict, today: str,
                   http=http_request, sleep=time.sleep, recheck_days: int = 30) -> dict:
    """Ergänzt mapping[scryfall_id] = {cm, name, set, url, checked}."""
    today_d = dt.date.fromisoformat(today)
    todo = []
    for c in collection:
        sid = c["scryfall_id"]
        m = mapping.get(sid)
        if m is None:
            todo.append(sid)
        elif m.get("cm") is None:
            checked = dt.date.fromisoformat(m.get("checked", "2000-01-01"))
            if (today_d - checked).days >= recheck_days:
                todo.append(sid)
    todo = sorted(set(todo))
    if not todo:
        return mapping
    log(f"  Scryfall: {len(todo)} Karten nachschlagen")
    for i in range(0, len(todo), 75):
        chunk = todo[i:i + 75]
        payload = json.dumps({"identifiers": [{"id": s} for s in chunk]}).encode()
        body = json.loads(http(SCRYFALL_COLLECTION_URL, data=payload,
                               headers={"Content-Type": "application/json"}))
        for card in body.get("data", []):
            mapping[card["id"]] = {
                "cm": card.get("cardmarket_id"),
                "name": card.get("name"),
                "set": (card.get("set") or "").upper(),
                "url": (card.get("purchase_uris") or {}).get("cardmarket"),
                "checked": today,
            }
        for nf in body.get("not_found", []):
            if nf.get("id"):
                mapping[nf["id"]] = {"cm": None, "checked": today}
        sleep(0.15)  # Scryfall bittet um 50–100 ms Abstand
    return mapping


# --------------------------------------------------------------------------- 3. Cardmarket-Preise

def parse_price_guide(raw: bytes, wanted_ids: set[int]) -> tuple[dict, str | None]:
    """-> ({idProduct: {"nonfoil": trend, "foil": trend-foil}}, createdAt)"""
    body = json.loads(raw)
    rows = body.get("priceGuides") if isinstance(body, dict) else body
    if not isinstance(rows, list):
        raise FetchError("Preis-Guide hat ein unerwartetes Format")
    out = {}
    for r in rows:
        pid = r.get("idProduct")
        if pid not in wanted_ids:
            continue
        out[pid] = {
            "nonfoil": positive(r.get("trend")),
            "foil": positive(r.get("trend-foil", r.get("trendFoil"))),
        }
    created = body.get("createdAt") if isinstance(body, dict) else None
    return out, created


def positive(v):
    try:
        v = float(v)
    except (TypeError, ValueError):
        return None
    return round(v, 2) if v > 0 else None


# --------------------------------------------------------------------------- 4. Verlauf

def update_history(history: dict, today: str, prices_today: dict[str, float], keep_days: int) -> dict:
    """history = {"dates": [...], "prices": {key: [preis|None pro Datum]}}"""
    dates = history.setdefault("dates", [])
    prices = history.setdefault("prices", {})
    if today in dates:
        idx = dates.index(today)
    else:
        dates.append(today)
        idx = len(dates) - 1
        for arr in prices.values():
            arr.append(None)
    for key, p in prices_today.items():
        arr = prices.setdefault(key, [None] * len(dates))
        arr[idx] = p
    # alte Tage abschneiden
    cutoff = (dt.date.fromisoformat(today) - dt.timedelta(days=keep_days)).isoformat()
    drop = sum(1 for d in dates if d < cutoff)
    if drop:
        history["dates"] = dates[drop:]
        for k in list(prices):
            prices[k] = prices[k][drop:]
            if all(v is None for v in prices[k]):
                del prices[k]
    return history


def baseline(history: dict, key: str, today: str, days: int) -> float | None:
    """Median der letzten `days` Tage vor heute."""
    arr = history["prices"].get(key)
    if not arr:
        return None
    vals = [p for d, p in zip(history["dates"], arr) if d < today and p is not None]
    vals = vals[-days:]
    return statistics.median(vals) if vals else None


# --------------------------------------------------------------------------- 5. Alarme

def find_alerts(cards: list[dict], history: dict, state: dict, today: str, cfg: dict) -> list[dict]:
    a = cfg["alarm"]
    pct, eur, min_price = a["min_increase_percent"], a["min_increase_eur"], a["min_price_eur"]
    today_d = dt.date.fromisoformat(today)
    alerts = []
    for c in cards:
        key, now = c["key"], c["price"]
        if now is None or now < min_price:
            continue
        base = baseline(history, key, today, a["baseline_days"])
        if not base:
            continue
        if not (now - base >= eur and (now - base) / base * 100 >= pct):
            continue
        prev = state.get(key)
        if prev:
            days_since = (today_d - dt.date.fromisoformat(prev["date"])).days
            if days_since < a["cooldown_days"]:
                p0 = prev["price"]
                if not (now - p0 >= eur and (now - p0) / p0 * 100 >= pct):
                    continue
        alerts.append({**c, "baseline": base, "change_pct": (now - base) / base * 100})
    alerts.sort(key=lambda x: (x["price"] - x["baseline"]) * x["quantity"], reverse=True)
    return alerts


def fmt_eur(v: float) -> str:
    return f"{v:,.2f} €".replace(",", "X").replace(".", ",").replace("X", ".")


def card_label(c: dict) -> str:
    fin = FINISH_LABEL[c["finish"]]
    extra = f", {fin}" if fin else ""
    qty = f"{c['quantity']}× " if c["quantity"] > 1 else ""
    return f"{qty}{c['name']} ({c['set']}{extra})"


def build_alert_message(alerts: list[dict], max_cards: int) -> tuple[str, str]:
    n = len(alerts)
    title = (f"📈 {alerts[0]['name']} +{alerts[0]['change_pct']:.0f} %" if n == 1
             else f"📈 {n} Karten stark gestiegen")
    lines = []
    for c in alerts[:max_cards]:
        lines.append(f"{card_label(c)}: {fmt_eur(c['baseline'])} → {fmt_eur(c['price'])} "
                     f"(+{c['change_pct']:.0f} %)")
    if n > max_cards:
        lines.append(f"… und {n - max_cards} weitere")
    gain = sum((c["price"] - c["baseline"]) * c["quantity"] for c in alerts)
    lines.append(f"Wertzuwachs dieser Karten: +{fmt_eur(gain)}")
    return title, "\n".join(lines)


# --------------------------------------------------------------------------- ntfy

def notify(cfg: dict, title: str, message: str, *, tags=None, priority: int = 3,
           click: str | None = None, http=http_request) -> None:
    topic = os.environ.get("NTFY_TOPIC", "").strip()
    if not topic:
        log(f"[ntfy nicht eingerichtet] {title}\n{message}")
        return
    payload = {"topic": topic, "title": title, "message": message[:3900],
               "priority": priority, "tags": tags or []}
    if click:
        payload["click"] = click
    headers = {"Content-Type": "application/json"}
    token = os.environ.get("NTFY_TOKEN", "").strip()
    if token:
        headers["Authorization"] = f"Bearer {token}"
    http(cfg["ntfy"]["server"].rstrip("/"), data=json.dumps(payload).encode(), headers=headers, retries=3)
    log(f"  ntfy gesendet: {title}")


# --------------------------------------------------------------------------- Ablauf

def run(cfg: dict, today: str, http=http_request, sleep=time.sleep) -> int:
    warnings = []

    # 1. Sammlung
    log("1/5 Sammlung von Archidekt laden …")
    try:
        collection = fetch_collection(cfg["archidekt"]["collection_id"],
                                      cfg["archidekt"]["page_delay_seconds"], http=http, sleep=sleep)
        if not collection:
            raise FetchError("Archidekt lieferte eine leere Sammlung")
        save_json("collection.json", collection)
    except FetchError as e:
        collection = load_json("collection.json", [])
        if not collection:
            raise
        warnings.append(f"Archidekt nicht lesbar ({e}) – nutze den Stand vom letzten Lauf.")
        log("  " + warnings[-1])

    # 2. Zuordnung
    log("2/5 Cardmarket-IDs über Scryfall zuordnen …")
    mapping = update_mapping(collection, load_json("scryfall_map.json", {}), today, http=http, sleep=sleep)
    save_json("scryfall_map.json", mapping)

    # 3. Preis-Guide
    log("3/5 Cardmarket-Preis-Guide laden …")
    wanted = {m["cm"] for m in mapping.values() if m.get("cm")}
    guide, created = parse_price_guide(http(PRICE_GUIDE_URL, headers={"Accept": "*/*"}), wanted)
    log(f"  Preis-Guide vom {created}: {len(guide)} deiner Produkte gefunden")

    cards, prices_today, unmapped, unpriced = [], {}, 0, 0
    for c in collection:
        m = mapping.get(c["scryfall_id"]) or {}
        cm = m.get("cm")
        if not cm:
            unmapped += 1
            continue
        price = (guide.get(cm) or {}).get(c["finish"])
        if price is None:
            unpriced += 1
            continue
        key = f"{cm}:{c['finish']}"
        prices_today[key] = price
        cards.append({**c, "key": key, "cm": cm, "price": price, "url": m.get("url")})

    # 4. Verlauf + Alarme (Alarme gegen den Verlauf VOR heute prüfen)
    log("4/5 Verlauf aktualisieren und Alarme prüfen …")
    history = load_json("history.json", {"dates": [], "prices": {}})
    state = load_json("alert_state.json", {})
    alerts = find_alerts(cards, history, state, today, cfg)
    history = update_history(history, today, prices_today, cfg["history"]["keep_days"])
    save_json("history.json", history)

    total = sum(c["price"] * c["quantity"] for c in cards)
    write_summary(today, total, len(cards), unmapped + unpriced)
    log(f"  Sammlungswert (Trend): {fmt_eur(total)} – {len(cards)} Karten bewertet, "
        f"{unmapped} ohne Cardmarket-ID, {unpriced} ohne Preis")

    # 5. Benachrichtigen
    log("5/5 Benachrichtigungen …")
    if alerts:
        title, msg = build_alert_message(alerts, cfg["alarm"]["max_cards_in_message"])
        log(f"  {len(alerts)} Alarm(e):\n" + msg)
        notify(cfg, title, msg, tags=["chart_with_upwards_trend"], priority=4,
               click=alerts[0].get("url") if len(alerts) == 1 else None, http=http)
        for a_ in alerts:
            state[a_["key"]] = {"date": today, "price": a_["price"]}
        save_json("alert_state.json", state, pretty=True)
    else:
        log("  Keine auffälligen Preissprünge.")
        if cfg["ntfy"].get("daily_summary"):
            notify(cfg, "MTG Preisalarm: alles ruhig",
                   f"Sammlungswert: {fmt_eur(total)} ({len(cards)} Karten bewertet)", tags=["card_index"],
                   priority=2, http=http)

    if warnings and cfg["ntfy"].get("notify_on_error"):
        notify(cfg, "⚠️ MTG Preisalarm: Hinweis", "\n".join(warnings), tags=["warning"], http=http)
    return 0


def write_summary(today: str, total: float, priced: int, missing: int) -> None:
    p = DATA / "wert_verlauf.csv"
    rows = p.read_text(encoding="utf-8").splitlines() if p.exists() else ["datum;wert_eur;karten_bewertet;ohne_preis"]
    rows = [r for r in rows if not r.startswith(today + ";")]
    rows.append(f"{today};{total:.2f};{priced};{missing}")
    DATA.mkdir(parents=True, exist_ok=True)
    p.write_text("\n".join(rows) + "\n", encoding="utf-8")


def main() -> int:
    ap = argparse.ArgumentParser(description="MTG Preisalarm")
    ap.add_argument("--test-notification", action="store_true", help="nur eine Test-Nachricht an ntfy schicken")
    args = ap.parse_args()
    cfg = tomllib.loads((ROOT / "config.toml").read_text(encoding="utf-8"))

    if args.test_notification:
        notify(cfg, "✅ MTG Preisalarm eingerichtet", "Die Benachrichtigungen kommen an.", tags=["tada"])
        return 0

    today = dt.datetime.now(dt.timezone.utc).date().isoformat()
    try:
        return run(cfg, today)
    except Exception as e:  # noqa: BLE001 – jede Störung soll gemeldet werden
        log(f"FEHLER: {e}")
        if cfg["ntfy"].get("notify_on_error"):
            try:
                notify(cfg, "❌ MTG Preisalarm: Lauf fehlgeschlagen", str(e)[:500], tags=["x"], priority=3)
            except Exception as e2:  # noqa: BLE001
                log(f"  Fehlermeldung konnte nicht gesendet werden: {e2}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
