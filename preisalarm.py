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
import re
import statistics
import sys
import time
import tomllib
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent
DATA = ROOT / "data"
DOCS = ROOT / "docs"  # wird von GitHub Pages als Website ausgeliefert
USER_AGENT = "mtg-preisalarm/1.0 (privates Sammlungs-Tool)"

ARCHIDEKT_URL = "https://archidekt.com/api/collection/{cid}/?page={page}"
SCRYFALL_COLLECTION_URL = "https://api.scryfall.com/cards/collection"
DECK_LIST_URL = "https://archidekt.com/api/decks/v3/?ownerUsername={user}&ownerexact=true&page={page}"
DECK_URL = "https://archidekt.com/api/decks/{did}/"
FOLDER_URL = "https://archidekt.com/api/decks/folders/{fid}/"
EDHREC_URL = "https://json.edhrec.com/pages/commanders/{slug}.json"
SCRYFALL_PRINTS_URL = "https://api.scryfall.com/cards/search?q=oracleid%3A{oid}&unique=prints"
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


# --------------------------------------------------------------------------- 0. Sammlungen / Besitzer

def slugify(name: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", name.lower().replace("ä", "ae").replace("ö", "oe")
                  .replace("ü", "ue").replace("ß", "ss")).strip("-")
    return slug or "sammlung"


def owners_from_config(cfg: dict) -> list[dict]:
    """[{slug, name, id}] aus [[collections]]; alte Configs mit archidekt.collection_id gehen weiter."""
    cols = cfg.get("collections")
    if not cols:
        cols = [{"name": "Ich", "id": cfg["archidekt"]["collection_id"]}]
    owners, seen = [], set()
    for c in cols:
        slug = slugify(str(c.get("slug") or c["name"]))
        if slug in seen:
            raise ValueError(f"Sammlung '{c['name']}' kommt doppelt vor (gleicher Kurzname '{slug}')")
        seen.add(slug)
        owners.append({"slug": slug, "name": str(c["name"]), "id": int(c["id"])})
    return owners


def load_collection(owner: dict, is_first: bool) -> list[dict]:
    """Gespeicherter Stand einer Sammlung. Übernimmt die alte data/collection.json für die erste."""
    name = f"collection_{owner['slug']}.json"
    coll = load_json(name, None)
    if coll is None:
        legacy = DATA / "collection.json"
        if is_first and legacy.exists():
            coll = load_json("collection.json", [])
            save_json(name, coll)
            legacy.unlink()
        else:
            coll = []
    return coll


def load_meta(owners: list[dict]) -> dict:
    """{slug: {"loaded": Datum, "entries": n}}; das alte flache Format gehört der ersten Sammlung."""
    meta = load_json("collection_meta.json", {})
    if "loaded" in meta:
        meta = {owners[0]["slug"]: meta}
    return meta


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
        if m is None or ((m.get("cm") or "v" in m) and m.get("v", 1) < MAP_VERSION):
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
            mapping[card["id"]] = scryfall_entry(card, today)
        for nf in body.get("not_found", []):
            if nf.get("id"):
                mapping[nf["id"]] = {"cm": None, "checked": today}
        sleep(0.15)  # Scryfall bittet um 50–100 ms Abstand
    return mapping


MAP_VERSION = 3  # 2: Bild, Farbe, Seltenheit, Typ für die Seite; 3: Oracle-ID für die Wunsch-Decks


def scryfall_entry(card: dict, today: str) -> dict:
    faces = card.get("card_faces") or []
    imgs = card.get("image_uris") or (faces[0].get("image_uris") if faces else None) or {}
    type_line = card.get("type_line") or (faces[0].get("type_line") if faces else "") or ""
    colors = card.get("color_identity")
    return {
        "v": MAP_VERSION,
        "cm": card.get("cardmarket_id"),
        "name": card.get("name"),
        "set": (card.get("set") or "").upper(),
        "set_name": card.get("set_name"),
        "url": (card.get("purchase_uris") or {}).get("cardmarket"),
        "img": imgs.get("normal"),
        "colors": "".join(colors) if colors is not None else "",
        "rarity": card.get("rarity"),
        "type": main_type(type_line),
        "oracle_id": card.get("oracle_id") or (faces[0].get("oracle_id") if faces else None),
        "basic": "Basic" in type_line.split("—")[0],
        "checked": today,
    }


def main_type(type_line: str) -> str:
    left = type_line.split("—")[0].split("//")[0]
    for t in ("Creature", "Planeswalker", "Battle", "Instant", "Sorcery", "Artifact",
              "Enchantment", "Land"):
        if t in left:
            return t
    return "Sonstiges"


# --------------------------------------------------------------------------- 2b. Decks (Besitz / Wunsch)

def fetch_json(url: str, http=http_request) -> dict:
    try:
        return json.loads(http(url))
    except json.JSONDecodeError as e:
        raise FetchError(f"{short(url)}: keine JSON-Antwort") from e


def main_board(deck: dict) -> list[dict]:
    """[{scryfall_id, name, quantity}] ohne Maybeboard, Sideboard und nicht mitgezählte Kategorien."""
    excluded = {"maybeboard", "sideboard"} | {
        c["name"].lower() for c in deck.get("categories") or [] if not c.get("includedInDeck", True)}
    out = []
    for e in deck.get("cards") or []:
        cats = e.get("categories") or []
        card = e.get("card") or {}
        if e.get("deletedAt") or not card.get("uid") or (cats and cats[0].lower() in excluded):
            continue
        row = {"scryfall_id": card["uid"], "finish": finish_of(e),
               "name": (card.get("oracleCard") or {}).get("name", "?"),
               "quantity": int(e.get("quantity") or 1)}
        if any(c.lower() == "commander" for c in cats):
            row["cmd"] = True
        out.append(row)
    return out


def folder_name(folder_id: int, http=http_request) -> str:
    """Name eines öffentlichen Deck-Ordners; leer, wenn der Ordner nicht (mehr) öffentlich ist."""
    try:
        return fetch_json(FOLDER_URL.format(fid=folder_id), http).get("name") or ""
    except FetchError as e:
        if "HTTP 404" in str(e):
            return ""
        raise


def fetch_decks(username: str, folders: dict[str, str], page_delay: float,
                http=http_request, sleep=time.sleep) -> list[dict]:
    """Öffentliche Decks aus einem der Ordner. folders = {"owned": Ordnername, "wish": Ordnername}."""
    wanted = {name.strip().lower(): kind for kind, name in folders.items()}
    listed, page = [], 1
    while True:
        body = fetch_json(DECK_LIST_URL.format(user=urllib.parse.quote(username), page=page), http)
        listed += [d for d in body.get("results", [])
                   if ((d.get("owner") or {}).get("username") or "").lower() == username.lower()]
        if not body.get("next"):
            break
        page += 1
        sleep(page_delay)
    kinds: dict[int, str | None] = {}
    for fid in sorted({d["parentFolderId"] for d in listed if d.get("parentFolderId")}):
        sleep(page_delay)
        kinds[fid] = wanted.get(folder_name(fid, http).strip().lower())
    decks = []
    for d in listed:
        kind = kinds.get(d.get("parentFolderId"))
        if kind:
            sleep(page_delay)
            cards = main_board(fetch_json(DECK_URL.format(did=d["id"]), http))
            decks.append({"id": d["id"], "name": d["name"], "kind": kind, "cards": cards,
                          "img": d.get("customFeatured") or d.get("featured") or None})
    return decks


def load_decks(owner: dict, meta: dict, cfg: dict, warnings: list[str],
               http=http_request, sleep=time.sleep) -> list[dict]:
    """Decks frisch von Archidekt; klappt das nicht, der gespeicherte Stand."""
    slug = owner["slug"]
    name = f"decks_{slug}.json"
    delay = cfg["archidekt"]["page_delay_seconds"]
    try:
        info = meta.setdefault(slug, {})
        if not info.get("username"):
            body = fetch_json(ARCHIDEKT_URL.format(cid=owner["id"], page=1), http)
            user = (body.get("owner") or {}).get("username")
            if not user:
                raise FetchError("Benutzername nicht gefunden")
            info["username"] = user
        folders = {"owned": cfg["decks"]["owned_folder"], "wish": cfg["decks"]["wishlist_folder"]}
        decks = fetch_decks(info["username"], folders, delay, http=http, sleep=sleep)
        save_json(name, decks)
        log(f"  Decks von {owner['name']}: {sum(d['kind'] == 'owned' for d in decks)} im Besitz, "
            f"{sum(d['kind'] == 'wish' for d in decks)} auf der Wunschliste")
        return decks
    except FetchError as e:
        warnings.append(f"{owner['name']}: Decks nicht lesbar ({e}) – nutze den gespeicherten Stand.")
        log("  " + warnings[-1])
        return load_json(name, [])


# --------------------------------------------------------------------------- 2c. Kartenvorschläge (EDHREC)

EDHREC_CURATED = {"New Cards", "Top Cards", "High Lift Cards", "High Synergy Cards"}


def edhrec_slug(names: list[str]) -> str:
    """Adresse der EDHREC-Seite: Namen klein, ohne Sonderzeichen, Partner alphabetisch hintereinander."""
    parts = []
    for n in names:
        n = unicodedata.normalize("NFKD", n.split("//")[0]).encode("ascii", "ignore").decode().lower()
        parts.append("-".join(re.sub(r"[^a-z0-9 -]", "", n).split()))
    return "-".join(sorted(parts))


def deck_commanders(deck: dict) -> list[str]:
    return [c["name"] for c in deck["cards"] if c.get("cmd")]


def parse_edhrec(raw: bytes, limit: int = 150) -> dict:
    """{decks, cards: [{id (Scryfall), n, inc (Anteil der Decks), syn (Synergie), cat}]}, beliebteste zuerst."""
    body = json.loads(raw)
    lists = body.get("container", {}).get("json_dict", {}).get("cardlists") or []
    curated = {"newcards", "topcards", "highliftcards", "highsynergycards"}
    cards: dict[str, dict] = {}
    for lst in sorted(lists, key=lambda x: x.get("tag") in curated):  # Typ-Listen zuerst, damit "cat" der Kartentyp ist
        for v in lst.get("cardviews") or []:
            pot = v.get("potential_decks") or 0
            if v.get("id") and pot and v["id"] not in cards:
                cards[v["id"]] = {"id": v["id"], "n": v.get("name", "?"), "cat": lst.get("header", ""),
                                  "inc": round((v.get("num_decks") or 0) / pot, 3),
                                  "syn": round(v.get("synergy") or 0, 3)}
    top = sorted(cards.values(), key=lambda c: -c["inc"])[:limit]
    return {"decks": max((v.get("potential_decks") or 0
                          for lst in lists for v in lst.get("cardviews") or []), default=0), "cards": top}


def update_edhrec(slugs: set[str], cache: dict, today: str, warnings: list[str],
                  http=http_request, sleep=time.sleep, recheck_days: int = 7) -> dict:
    """cache[slug] = {"checked": Datum, "decks": n, "cards": [...]}; höchstens einmal pro Woche je Commander."""
    today_d = dt.date.fromisoformat(today)
    todo = sorted(s for s in slugs if s not in cache
                  or (today_d - dt.date.fromisoformat(cache[s]["checked"])).days >= recheck_days)
    if todo:
        log(f"  EDHREC: {len(todo)} Commander abfragen")
    failed = []
    for slug in todo:
        try:
            cache[slug] = {"checked": today, **parse_edhrec(http(EDHREC_URL.format(slug=slug)))}
        except FetchError as e:
            if "HTTP 404" in str(e):   # Commander nicht auf EDHREC: stillschweigend, in einer Woche erneut
                cache[slug] = {"checked": today, "decks": 0, "cards": []}
            else:
                failed.append(slug)
        except json.JSONDecodeError:
            failed.append(slug)
        sleep(1.0)
    if failed:
        warnings.append(f"EDHREC: keine Vorschläge für {len(failed)} Commander ({', '.join(failed[:3])}"
                        f"{' …' if len(failed) > 3 else ''}).")
    return cache


def suggestions(decks: list[dict], collection: list[dict], mapping: dict, edhrec: dict,
                per_deck: int = 100) -> dict[int, list[dict]]:
    """Je Deck mit Commander: beliebte EDHREC-Karten, die noch nicht im Deck stehen.
    "src" sagt, woher du die Karte schon hast (Sammlung / anderes Besitze-Deck), sonst None."""
    in_collection = count_by_oracle(collection, mapping)
    deck_names: dict[str, list[str]] = {}
    for d in decks:
        if d["kind"] == "owned":
            for oid in count_by_oracle(d["cards"], mapping):
                deck_names.setdefault(oid, []).append(d["name"])
    out = {}
    for d in decks:
        names = deck_commanders(d)
        entry = edhrec.get(edhrec_slug(names)) if names else None
        if not entry:
            continue
        in_deck = set(count_by_oracle(d["cards"], mapping))
        rows = []
        for c in entry["cards"]:
            m = mapping.get(c["id"]) or {}
            oid = m.get("oracle_id")
            if not oid or oid in in_deck or m.get("basic"):
                continue
            others = [n for n in deck_names.get(oid, []) if n != d["name"]]
            src = "Sammlung" if in_collection.get(oid) else ", ".join(others) if others else None
            cat = m.get("type", "") if c["cat"] in EDHREC_CURATED else c["cat"]   # "Top Cards" sagt nichts über die Karte
            rows.append({"oracle_id": oid, "name": m.get("name") or c["n"], "inc": c["inc"], "syn": c["syn"],
                         "cat": cat, "img": m.get("img"), "src": src})
            if len(rows) >= per_deck:
                break
        out[d["id"]] = {"commander": names, "decks": entry["decks"], "cards": rows}
    return out


def count_by_oracle(cards: list[dict], mapping: dict) -> dict[str, int]:
    out: dict[str, int] = {}
    for c in cards:
        oid = (mapping.get(c["scryfall_id"]) or {}).get("oracle_id")
        if oid:
            out[oid] = out.get(oid, 0) + c["quantity"]
    return out


def missing_cards(decks: list[dict], collection: list[dict], mapping: dict) -> list[dict]:
    """Je Wunsch-Deck: welche Karten (Oracle-ID) fehlen und welche schon da sind (mit Herkunft).
    Standardländer gelten immer als vorhanden."""
    in_collection = count_by_oracle(collection, mapping)
    owned = [d for d in decks if d["kind"] == "owned"]
    in_decks = count_by_oracle([c for d in owned for c in d["cards"]], mapping)
    deck_names: dict[str, list[str]] = {}
    for d in owned:
        for oid in count_by_oracle(d["cards"], mapping):
            deck_names.setdefault(oid, []).append(d["name"])
    out = []
    for d in decks:
        if d["kind"] != "wish":
            continue
        info, missing, present = {}, [], []
        for c in d["cards"]:
            m = mapping.get(c["scryfall_id"]) or {}
            if m.get("oracle_id"):
                info[m["oracle_id"]] = (c["name"], m)
        for oid, need in count_by_oracle(d["cards"], mapping).items():
            name, m = info[oid]
            have = need if m.get("basic") else min(need, max(in_collection.get(oid, 0), in_decks.get(oid, 0)))
            if need > have:
                missing.append({"oracle_id": oid, "name": name, "quantity": need - have})
            if have:
                source = ("Standardland" if m.get("basic") else
                          "Sammlung" if in_collection.get(oid) else ", ".join(deck_names[oid]))
                present.append({"name": name, "quantity": have, "img": m.get("img"), "source": source})
        out.append({"id": d["id"], "name": d["name"], "img": d.get("img"),
                    "size": sum(c["quantity"] for c in d["cards"]), "missing": missing, "present": present})
    return out


def trade_list(wishlist: dict, decks: dict, collections: dict, mapping: dict) -> list[dict]:
    """Wer kann wem was geben? Gesucht: fehlt in einem Wunsch-Deck. Tauschbar: Exemplare aus der
    Sammlung der anderen Person, die in keinem ihrer Besitze-Decks stecken."""
    spare, printings = {}, {}
    for slug, coll in collections.items():
        bound = count_by_oracle([c for d in decks.get(slug, []) if d["kind"] == "owned" for c in d["cards"]],
                                mapping)
        spare[slug] = {o: n - bound.get(o, 0) for o, n in count_by_oracle(coll, mapping).items()
                       if n > bound.get(o, 0)}
        for c in coll:
            m = mapping.get(c["scryfall_id"]) or {}
            if m.get("oracle_id"):
                label = c["set"] + (" Foil" if c["finish"] == "foil" else "")
                printings.setdefault((slug, m["oracle_id"]), {})[label] = m.get("img")
    out = []
    for taker, wish_decks in wishlist.items():
        wanted: dict[str, dict] = {}
        for d in wish_decks:
            for c in d["missing"]:
                w = wanted.setdefault(c["oracle_id"], {"name": c["name"], "quantity": 0, "decks": []})
                w["quantity"] += c["quantity"]
                w["decks"].append(d["name"])
        for giver, have in spare.items():
            if giver == taker:
                continue
            for oid, w in wanted.items():
                if have.get(oid):
                    sets = printings.get((giver, oid), {})
                    out.append({"from": giver, "to": taker, "oracle_id": oid, "name": w["name"],
                                "quantity": min(w["quantity"], have[oid]), "decks": w["decks"],
                                "sets": sorted(sets), "img": next((i for i in sets.values() if i), None)})
    return out


def fetch_prints(oracle_id: str, http=http_request, sleep=time.sleep) -> list[dict]:
    """Alle käuflichen Papier-Drucke einer Karte mit Cardmarket-ID."""
    url, out = SCRYFALL_PRINTS_URL.format(oid=oracle_id), []
    while url:
        body = fetch_json(url, http)
        for c in body.get("data", []):
            if (not c.get("cardmarket_id") or c.get("digital") or c.get("oversized")
                    or c.get("set_type") == "memorabilia" or c.get("border_color") == "gold"):
                continue
            faces = c.get("card_faces") or []
            imgs = c.get("image_uris") or (faces[0].get("image_uris") if faces else None) or {}
            finishes = c.get("finishes") or ["nonfoil"]
            out.append({"cm": c["cardmarket_id"], "s": (c.get("set") or "").upper(), "img": imgs.get("normal"),
                        "u": (c.get("purchase_uris") or {}).get("cardmarket"),
                        "f": sorted({"nonfoil" if f == "nonfoil" else "foil" for f in finishes})})
        url = body.get("next_page") if body.get("has_more") else None
        sleep(0.5)  # Scryfall erlaubt bei der Suche nur wenige Abrufe pro Sekunde
    return out


def update_prints(oracle_ids: set[str], prints: dict, today: str, warnings: list[str],
                  http=http_request, sleep=time.sleep, recheck_days: int = 30, limit: int | None = None) -> dict:
    """prints[oracle_id] = {"checked": Datum, "prints": [...]}"""
    today_d = dt.date.fromisoformat(today)
    todo = sorted(o for o in oracle_ids if o not in prints
                  or (today_d - dt.date.fromisoformat(prints[o]["checked"])).days >= recheck_days)
    if limit is not None and len(todo) > limit:
        log(f"  Scryfall: {len(todo)} Karten offen, heute {limit} davon (der Rest kommt an den nächsten Tagen)")
        todo = todo[:limit]
    elif todo:
        log(f"  Scryfall: Drucke für {len(todo)} Karten suchen")
    failed = 0
    for oid in todo:
        try:
            prints[oid] = {"checked": today, "prints": fetch_prints(oid, http=http, sleep=sleep)}
        except FetchError:
            failed += 1
    if failed:
        warnings.append(f"Für {failed} fehlende Karten konnte Scryfall keine Drucke liefern.")
    return prints


def cheapest_print(prints: list[dict], guide: dict) -> dict | None:
    """Günstigster Trend über alle Drucke und Finishes."""
    offers = [{**p, "price": (guide.get(p["cm"]) or {}).get(f)} for p in prints for f in p["f"]]
    offers = [o for o in offers if o["price"] is not None]
    return min(offers, key=lambda o: o["price"]) if offers else None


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

def merge_owners(cards: list[dict]) -> list[dict]:
    """Fasst gleiche Karten (Produkt + Finish) aus mehreren Sammlungen zusammen.
    Ergebnis: Menge = Summe, "owners" = {slug: Menge} in Reihenfolge der Sammlungen."""
    merged: dict[str, dict] = {}
    for c in cards:
        m = merged.get(c["key"])
        if m is None:
            m = merged[c["key"]] = {**c, "quantity": 0, "owners": {}}
        m["quantity"] += c["quantity"]
        owner = c.get("owner", "")
        m["owners"][owner] = m["owners"].get(owner, 0) + c["quantity"]
    return list(merged.values())


def find_alerts(cards: list[dict], history: dict, state: dict, today: str, cfg: dict) -> list[dict]:
    a = cfg["alarm"]
    pct, eur, min_price = a["min_increase_percent"], a["min_increase_eur"], a["min_price_eur"]
    today_d = dt.date.fromisoformat(today)
    alerts = []
    for c in merge_owners(cards):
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


def find_wish_alerts(wishlist: dict, offers: dict, history: dict, state: dict, today: str, cfg: dict) -> list[dict]:
    """Fehlende Wunschkarten, die deutlich günstiger geworden sind (Vergleich: Median der Vortage)."""
    a = cfg["wish_alarm"]
    pct, eur, days = a["min_decrease_percent"], a["min_decrease_eur"], cfg["alarm"]["baseline_days"]
    today_d = dt.date.fromisoformat(today)

    def fell(before, now):
        return before - now >= eur and (before - now) / before * 100 >= pct

    wanted: dict[str, dict] = {}
    for slug, decks in wishlist.items():
        for d in decks:
            for c in d["missing"]:
                w = wanted.setdefault(c["oracle_id"], {"name": c["name"], "decks": [], "owners": []})
                w["decks"].append(d["name"])
                if slug not in w["owners"]:
                    w["owners"].append(slug)
    alerts = []
    for oid, w in wanted.items():
        key, best = f"w:{oid}", offers.get(oid)
        base = baseline(history, key, today, days)
        if not best or not base or not fell(base, best["price"]):
            continue
        prev = state.get(key)
        if prev and (today_d - dt.date.fromisoformat(prev["date"])).days < cfg["alarm"]["cooldown_days"] \
                and not fell(prev["price"], best["price"]):
            continue
        alerts.append({**w, "key": key, "set": best["s"], "url": best.get("u"), "price": best["price"],
                       "baseline": base, "change_pct": (best["price"] - base) / base * 100})
    alerts.sort(key=lambda x: x["price"] - x["baseline"])
    return alerts


def build_wish_message(alerts: list[dict], max_cards: int, names: dict | None = None) -> tuple[str, str]:
    n = len(alerts)
    title = (f"💸 {alerts[0]['name']} {alerts[0]['change_pct']:.0f} %" if n == 1
             else f"💸 {n} Wunschkarten günstiger")
    lines = []
    for c in alerts[:max_cards]:
        who = f" ({', '.join(names.get(o, '?') for o in c['owners'])})" if names else ""
        lines.append(f"{c['name']} ({c['set']}): {fmt_eur(c['baseline'])} → {fmt_eur(c['price'])} "
                     f"({c['change_pct']:.0f} %) – für {', '.join(c['decks'])}{who}")
    if n > max_cards:
        lines.append(f"… und {n - max_cards} weitere")
    return title, "\n".join(lines)


def fmt_eur(v: float) -> str:
    return f"{v:,.2f} €".replace(",", "X").replace(".", ",").replace("X", ".")


def card_label(c: dict, names: dict | None = None) -> str:
    """names = {slug: Anzeigename}; nur bei mehreren Sammlungen übergeben -> Besitzer dahinter."""
    fin = FINISH_LABEL[c["finish"]]
    extra = f", {fin}" if fin else ""
    qty = f"{c['quantity']}× " if c["quantity"] > 1 else ""
    label = f"{qty}{c['name']} ({c['set']}{extra})"
    owners = c.get("owners") or {}
    if names and owners:
        if len(owners) == 1:
            label += f" – {names.get(next(iter(owners)), '?')}"
        else:
            label += " – " + ", ".join(f"{names.get(o, '?')} {q}×" for o, q in owners.items())
    return label


def build_alert_message(alerts: list[dict], max_cards: int, names: dict | None = None) -> tuple[str, str]:
    n = len(alerts)
    title = (f"📈 {alerts[0]['name']} +{alerts[0]['change_pct']:.0f} %" if n == 1
             else f"📈 {n} Karten stark gestiegen")
    lines = []
    for c in alerts[:max_cards]:
        lines.append(f"{card_label(c, names)}: {fmt_eur(c['baseline'])} → {fmt_eur(c['price'])} "
                     f"(+{c['change_pct']:.0f} %)")
    if n > max_cards:
        lines.append(f"… und {n - max_cards} weitere")
    gain = sum((c["price"] - c["baseline"]) * c["quantity"] for c in alerts)
    lines.append(f"Wertzuwachs dieser Karten: +{fmt_eur(gain)}")
    if names:
        per_owner: dict[str, float] = {}
        for c in alerts:
            for o, q in (c.get("owners") or {}).items():
                per_owner[o] = per_owner.get(o, 0.0) + (c["price"] - c["baseline"]) * q
        if per_owner:
            lines.append("davon " + " · ".join(f"{names.get(o, '?')} +{fmt_eur(v)}" for o, v in per_owner.items()))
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

def run(cfg: dict, today: str, http=http_request, sleep=time.sleep, refresh_collection: bool = False,
        only: set[str] | None = None) -> int:
    """only = Kurznamen der Sammlungen, die beim Neuladen berücksichtigt werden (None = alle)."""
    warnings = []
    owners = owners_from_config(cfg)
    multi = len(owners) > 1
    names = {o["slug"]: o["name"] for o in owners}
    only = {x.strip().lower() for x in only} if only else None
    if only:
        unknown = only - {o["slug"] for o in owners} - {o["name"].lower() for o in owners}
        if unknown:
            raise ValueError(f"Unbekannte Sammlung: {', '.join(sorted(unknown))} "
                             f"(bekannt: {', '.join(o['name'] for o in owners)})")

    # 1. Sammlungen – nur auf Wunsch neu von Archidekt laden, sonst gespeicherten Stand nutzen
    meta = load_meta(owners)
    collections: dict[str, list[dict]] = {}
    first_error = None
    for i, o in enumerate(owners):
        slug, who = o["slug"], (f"'{o['name']}' " if multi else "")
        coll = load_collection(o, i == 0)
        wanted = refresh_collection and (only is None or slug in only or o["name"].lower() in only)
        if wanted or not coll:
            why = "auf Wunsch" if wanted else "noch kein gespeicherter Stand vorhanden"
            log(f"1/5 Sammlung {who}von Archidekt laden ({why}) …")
            try:
                fresh = fetch_collection(o["id"], cfg["archidekt"]["page_delay_seconds"], http=http, sleep=sleep)
                if not fresh:
                    raise FetchError("Archidekt lieferte eine leere Sammlung")
                coll = fresh
                save_json(f"collection_{slug}.json", coll)
                meta[slug] = {**meta.get(slug, {}), "loaded": today, "entries": len(coll)}
            except FetchError as e:
                first_error = first_error or e
                if coll:
                    warnings.append(f"{o['name'] + ': ' if multi else ''}Archidekt nicht lesbar ({e}) "
                                    f"– nutze den gespeicherten Stand.")
                else:
                    warnings.append(f"{o['name'] + ': ' if multi else ''}Archidekt nicht lesbar ({e}) "
                                    f"und noch kein gespeicherter Stand – Sammlung wird übersprungen.")
                log("  " + warnings[-1])
        else:
            log(f"1/5 Gespeicherte Sammlung {who}nutzen (Stand {meta.get(slug, {}).get('loaded', 'unbekannt')}, "
                f"{len(coll)} Karten/Finishes) – Archidekt wird nicht abgefragt")
        collections[slug] = coll
    if not any(collections.values()):
        raise first_error or FetchError("Keine Sammlung vorhanden")

    # 1b. Decks aus den Ordnern Besitze/Wunsch (wenige Abrufe, deshalb bei jedem Lauf)
    decks: dict[str, list[dict]] = {}
    if cfg.get("decks"):
        for o in owners:
            decks[o["slug"]] = load_decks(o, meta, cfg, warnings, http=http, sleep=sleep)
    save_json("collection_meta.json", meta, pretty=True)

    # 1c. Kartenvorschläge von EDHREC für Decks mit Commander (höchstens einmal pro Woche je Commander)
    edhrec: dict = {}
    if cfg.get("decks") and (cfg.get("suggestions") or {}).get("enabled", True):
        slugs = {edhrec_slug(deck_commanders(d)) for ds in decks.values() for d in ds if deck_commanders(d)}
        cache = load_json("edhrec.json", {})
        edhrec = update_edhrec(slugs, {k: v for k, v in cache.items() if k in slugs}, today, warnings,
                               http=http, sleep=sleep)
        save_json("edhrec.json", edhrec)

    # 2. Zuordnung (einmal für alle Sammlungen)
    log("2/5 Cardmarket-IDs über Scryfall zuordnen …")
    everything = [e for coll in collections.values() for e in coll]
    everything += [c for ds in decks.values() for d in ds for c in d["cards"]]
    everything += [{"scryfall_id": c["id"]} for e in edhrec.values() for c in e["cards"]]
    mapping = update_mapping(everything, load_json("scryfall_map.json", {}), today, http=http, sleep=sleep)
    save_json("scryfall_map.json", mapping)
    wishlist = {slug: missing_cards(ds, collections.get(slug, []), mapping) for slug, ds in decks.items()}
    missing_ids = {c["oracle_id"] for ds in wishlist.values() for d in ds for c in d["missing"]}
    prints = load_json("prints_map.json", {})
    if missing_ids:
        prints = update_prints(missing_ids, prints, today, warnings, http=http, sleep=sleep)
    suggest = {slug: suggestions(ds, collections.get(slug, []), mapping, edhrec) for slug, ds in decks.items()}
    sugg_ids = {c["oracle_id"] for per in suggest.values() for e in per.values() for c in e["cards"]
                if not c["src"]}
    if sugg_ids - missing_ids:
        prints = update_prints(sugg_ids - missing_ids, prints, today, warnings, http=http, sleep=sleep, limit=400)
    if missing_ids or sugg_ids:
        save_json("prints_map.json", prints)

    # 3. Preis-Guide
    log("3/5 Cardmarket-Preis-Guide laden …")
    wanted_ids = {m["cm"] for m in mapping.values() if m.get("cm")}
    wanted_ids |= {p["cm"] for o in missing_ids | sugg_ids for p in (prints.get(o) or {}).get("prints", [])}
    guide, created = parse_price_guide(http(PRICE_GUIDE_URL, headers={"Accept": "*/*"}), wanted_ids)
    log(f"  Preis-Guide vom {created}: {len(guide)} deiner Produkte gefunden")

    cards, prices_today, unmapped, unpriced = [], {}, 0, 0
    owner_total = {o["slug"]: 0.0 for o in owners}
    for slug, coll in collections.items():
        for c in coll:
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
            owner_total[slug] += price * c["quantity"]
            cards.append({**c, "owner": slug, "key": key, "cm": cm, "price": price, "url": m.get("url")})

    # 4. Verlauf + Alarme (Alarme gegen den Verlauf VOR heute prüfen)
    log("4/5 Verlauf aktualisieren und Alarme prüfen …")
    history = load_json("history.json", {"dates": [], "prices": {}})
    state = load_json("alert_state.json", {})
    alerts = find_alerts(cards, history, state, today, cfg)
    offers = {o: cheapest_print((prints.get(o) or {}).get("prints", []), guide) for o in missing_ids}
    sugg_offers = {o: cheapest_print((prints.get(o) or {}).get("prints", []), guide) for o in sugg_ids}
    wish_prices = {f"w:{o}": best["price"] for o, best in offers.items() if best}
    wish_alerts = (find_wish_alerts(wishlist, offers, history, state, today, cfg)
                   if cfg.get("wish_alarm") else [])
    history = update_history(history, today, {**prices_today, **wish_prices}, cfg["history"]["keep_days"])
    save_json("history.json", history)

    total = sum(owner_total.values())
    write_summary(today, total, len(cards), unmapped + unpriced)
    write_owner_values(today, owner_total)
    per = f" ({', '.join(f'{names[s]} {fmt_eur(v)}' for s, v in owner_total.items())})" if multi else ""
    log(f"  Sammlungswert (Trend): {fmt_eur(total)}{per} – {len(cards)} Karten bewertet, "
        f"{unmapped} ohne Cardmarket-ID, {unpriced} ohne Preis")

    # 5. Benachrichtigen
    log("5/5 Benachrichtigungen …")
    if alerts:
        title, msg = build_alert_message(alerts, cfg["alarm"]["max_cards_in_message"], names if multi else None)
        log(f"  {len(alerts)} Alarm(e):\n" + msg)
        notify(cfg, title, msg, tags=["chart_with_upwards_trend"], priority=4,
               click=alerts[0].get("url") if len(alerts) == 1 else None, http=http)
        for a_ in alerts:
            state[a_["key"]] = {"date": today, "price": a_["price"]}
        save_json("alert_state.json", state, pretty=True)
        alert_log = [x for x in load_json("alerts_log.json", []) if x["date"] != today]
        alert_log += [{"date": today, "key": a_["key"], "name": a_["name"], "set": a_["set"],
                       "finish": a_["finish"], "from": round(a_["baseline"], 2), "to": a_["price"],
                       "owners": list(a_["owners"])}
                      for a_ in alerts]
        save_json("alerts_log.json", alert_log[-500:], pretty=True)
    else:
        log("  Keine auffälligen Preissprünge.")
        if cfg["ntfy"].get("daily_summary"):
            notify(cfg, "MTG Preisalarm: alles ruhig",
                   f"Sammlungswert: {fmt_eur(total)}{per} ({len(cards)} Karten bewertet)", tags=["card_index"],
                   priority=2, http=http)

    if wish_alerts:
        title, msg = build_wish_message(wish_alerts, cfg["alarm"]["max_cards_in_message"], names if multi else None)
        log(f"  {len(wish_alerts)} Wunschkarte(n) günstiger:\n" + msg)
        notify(cfg, title, msg, tags=["money_with_wings"], priority=4,
               click=wish_alerts[0].get("url") if len(wish_alerts) == 1 else None, http=http)
        for a_ in wish_alerts:
            state[a_["key"]] = {"date": today, "price": a_["price"]}
        save_json("alert_state.json", state, pretty=True)
        wish_log = [x for x in load_json("wish_alerts_log.json", []) if x["date"] != today]
        wish_log += [{"date": today, "name": a_["name"], "set": a_["set"], "from": round(a_["baseline"], 2),
                      "to": a_["price"], "owners": a_["owners"], "decks": a_["decks"]} for a_ in wish_alerts]
        save_json("wish_alerts_log.json", wish_log[-500:], pretty=True)

    if warnings and cfg["ntfy"].get("notify_on_error"):
        notify(cfg, "⚠️ MTG Preisalarm: Hinweis", "\n".join(warnings), tags=["warning"], http=http)

    build_site_data(cards, mapping, history, today, created, unmapped + unpriced, owners, meta,
                    wishlist_data(wishlist, offers, history) if cfg.get("decks") else None,
                    trade_data(trade_list(wishlist, decks, collections, mapping), offers)
                    if cfg.get("decks") and multi else None,
                    owned_data(decks, mapping, guide) if cfg.get("decks") else None,
                    sell_data(cards, decks, mapping, cfg["sell"]["min_price_eur"])
                    if cfg.get("decks") and cfg.get("sell") else None,
                    deck_bound(cards, decks, mapping) if cfg.get("decks") else None,
                    suggest_data(suggest, sugg_offers) if edhrec else None,
                    [[r["k"], r["o"], r["q"]] for r in sell_data(cards, decks, mapping, 0)]
                    if cfg.get("decks") else None)
    return 0


def wishlist_data(wishlist: dict, offers: dict, history: dict) -> dict:
    """{Sammlung: [Deck mit fehlenden Karten samt günstigstem Preis und Verlauf]} für die Seite."""
    out = {}
    for slug, decks in wishlist.items():
        out[slug] = []
        for d in decks:
            rows = []
            for c in d["missing"]:
                best = offers.get(c["oracle_id"]) or {}
                rows.append({"n": c["name"], "q": c["quantity"], "p": best.get("price"), "s": best.get("s"),
                             "img": best.get("img"), "u": best.get("u"),
                             "h": history["prices"].get(f"w:{c['oracle_id']}", [])})
            rows.sort(key=lambda r: -(r["p"] or 0) * r["q"])
            have = [{"n": c["name"], "q": c["quantity"], "img": c["img"], "src": c["source"]}
                    for c in sorted(d["present"], key=lambda c: c["name"])]
            out[slug].append({"id": d["id"], "name": d["name"], "img": d["img"], "size": d["size"],
                              "cards": rows, "have": have})
    return out


def suggest_data(suggest: dict, offers: dict) -> dict:
    """{Sammlung: {Deck-ID: {cmd, n, cards}}} für die Seite; Preis nur für Karten, die du noch nicht hast."""
    out = {}
    for slug, per in suggest.items():
        out[slug] = {}
        for did, e in per.items():
            rows = []
            for c in e["cards"]:
                best = offers.get(c["oracle_id"]) or {}
                rows.append({"n": c["name"], "img": c["img"] or best.get("img"), "inc": c["inc"], "syn": c["syn"],
                             "cat": c["cat"], "src": c["src"], "p": best.get("price"), "s": best.get("s"),
                             "u": best.get("u")})
            out[slug][str(did)] = {"cmd": e["commander"], "n": e["decks"], "cards": rows}
    return out


def trade_data(trades: list[dict], offers: dict) -> list[dict]:
    rows = []
    for t in trades:
        best = offers.get(t["oracle_id"]) or {}
        rows.append({"from": t["from"], "to": t["to"], "n": t["name"], "q": t["quantity"], "p": best.get("price"),
                     "img": t["img"], "sets": t["sets"], "decks": t["decks"]})
    return sorted(rows, key=lambda r: (-(r["p"] or 0) * r["q"], r["n"]))


def owned_data(decks: dict, mapping: dict, guide: dict) -> dict:
    """{Sammlung: [Besitze-Deck mit allen Karten und dem Preis genau des eingetragenen Drucks]}."""
    out = {}
    for slug, owner_decks in decks.items():
        out[slug] = []
        for d in owner_decks:
            if d["kind"] != "owned":
                continue
            rows: dict[tuple, dict] = {}
            for c in d["cards"]:
                m = mapping.get(c["scryfall_id"]) or {}
                finish = c.get("finish", "nonfoil")
                prices = guide.get(m.get("cm")) or {}
                price = prices.get(finish)
                if price is None:  # z. B. Druck, den es nur als Foil gibt
                    price = prices.get("foil" if finish == "nonfoil" else "nonfoil")
                row = rows.setdefault((c["scryfall_id"], finish), {
                    "n": c["name"], "q": 0, "p": price, "s": m.get("set"), "f": 1 if finish == "foil" else 0,
                    "img": m.get("img"), "u": m.get("url")})
                row["q"] += c["quantity"]
            out[slug].append({"id": d["id"], "name": d["name"], "img": d.get("img"),
                              "cards": sorted(rows.values(), key=lambda r: (-(r["p"] or 0) * r["q"], r["n"]))})
    return out


def sell_data(cards: list[dict], decks: dict, mapping: dict, min_price: float) -> list[dict]:
    """[{k, o, q}]: wertvolle Karten, die in keinem Besitze-Deck stecken und kein Wunsch-Deck braucht."""
    out = []
    for slug in {c["owner"] for c in cards}:
        owned = [c for d in decks.get(slug, []) if d["kind"] == "owned" for c in d["cards"]]
        wished = [c for d in decks.get(slug, []) if d["kind"] == "wish" for c in d["cards"]]
        mine = sorted((c for c in cards if c["owner"] == slug), key=lambda c: c["price"])
        free = [c["quantity"] for c in mine]

        def reserve(oid, amount, exact=None):
            for i, c in enumerate(mine):   # günstigste Drucke zuerst
                if amount and (mapping.get(c["scryfall_id"]) or {}).get("oracle_id") == oid \
                        and (exact is None or (c["scryfall_id"], c["finish"]) == exact):
                    used = min(free[i], amount)
                    free[i] -= used
                    amount -= used
            return amount

        open_need: dict[str, int] = {}
        for c in owned:   # zuerst genau der Druck aus dem Deck
            oid = (mapping.get(c["scryfall_id"]) or {}).get("oracle_id")
            if oid:
                rest = reserve(oid, c["quantity"], (c["scryfall_id"], c.get("finish", "nonfoil")))
                open_need[oid] = open_need.get(oid, 0) + rest
        for oid, n in count_by_oracle(wished, mapping).items():
            open_need[oid] = open_need.get(oid, 0) + n
        for oid, n in open_need.items():
            reserve(oid, n)
        out += [{"k": c["key"], "o": slug, "q": q} for c, q in zip(mine, free) if q and c["price"] >= min_price]
    return sorted(out, key=lambda r: (r["o"], r["k"]))


def deck_bound(cards: list[dict], decks: dict, mapping: dict) -> dict[str, dict[str, int]]:
    """{Kartenschlüssel: {Sammlung: Exemplare, die in einem Besitze-Deck stecken}}."""
    owned = {slug: [d for d in ds if d["kind"] == "owned"] for slug, ds in decks.items()}
    free: dict[tuple, int] = {}
    for r in sell_data(cards, owned, mapping, 0):
        free[r["k"], r["o"]] = free.get((r["k"], r["o"]), 0) + r["q"]
    total: dict[tuple, int] = {}
    for c in cards:
        total[c["key"], c["owner"]] = total.get((c["key"], c["owner"]), 0) + c["quantity"]
    out: dict[str, dict[str, int]] = {}
    for (key, owner), n in total.items():
        bound = n - free.get((key, owner), 0)
        if bound > 0:
            out.setdefault(key, {})[owner] = bound
    return out


def build_site_data(cards: list[dict], mapping: dict, history: dict, today: str,
                    guide_created: str | None, missing: int, owners: list[dict], meta: dict,
                    wishlist: dict | None = None, trades: list | None = None,
                    owned: dict | None = None, sell: list | None = None,
                    bound: dict | None = None, suggest: dict | None = None,
                    free: list | None = None) -> None:
    """Schreibt docs/data.json für die Übersichtsseite."""
    by_key: dict[str, dict] = {}
    for c in cards:
        m = mapping.get(c["scryfall_id"]) or {}
        row = by_key.get(c["key"])
        if row is None:
            row = by_key[c["key"]] = {
                "k": c["key"], "n": c["name"], "s": c["set"], "sn": m.get("set_name") or c["set"],
                "cn": c.get("collector_number", ""), "f": 1 if c["finish"] == "foil" else 0,
                "q": 0, "o": {}, "p": c["price"], "img": m.get("img"), "u": m.get("url"),
                "c": m.get("colors", ""), "r": m.get("rarity", ""), "t": m.get("type", "Sonstiges"),
                "h": history["prices"].get(c["key"], []),
            }
        row["q"] += c["quantity"]
        row["o"][c["owner"]] = row["o"].get(c["owner"], 0) + c["quantity"]
        if bound and c["key"] in bound:
            row["d"] = bound[c["key"]]
    value_rows = []
    p = DATA / "wert_verlauf.csv"
    if p.exists():
        for line in p.read_text(encoding="utf-8").splitlines()[1:]:
            d, v, *_ = line.split(";")
            value_rows.append([d, float(v)])
    # Wert pro Sammlung. Tage vor Einführung mehrerer Sammlungen gehören komplett der ersten.
    owner_values = load_json("wert_verlauf_owner.json", {})
    value_by_owner: dict[str, list] = {o["slug"]: [] for o in owners}
    for d, total in value_rows:
        if d in owner_values:
            for slug, v in owner_values[d].items():
                if slug in value_by_owner:
                    value_by_owner[slug].append([d, v])
        else:
            value_by_owner[owners[0]["slug"]].append([d, total])
    site = {
        "generated": today,
        "guide": guide_created,
        "owners": [{"id": o["slug"], "name": o["name"], "loaded": (meta.get(o["slug"]) or {}).get("loaded")}
                   for o in owners],
        "missing": missing,
        "dates": history["dates"],
        "value": value_rows,
        "value_by_owner": value_by_owner,
        "alerts": load_json("alerts_log.json", [])[-100:],
        "cards": sorted(by_key.values(), key=lambda x: -x["p"] * x["q"]),
        "wishlist": wishlist,
        "trades": trades,
        "owned": owned,
        "sell": sell,
        "wish_alerts": load_json("wish_alerts_log.json", [])[-50:],
        "suggest": suggest,
        "free": free,
    }
    DOCS.mkdir(parents=True, exist_ok=True)
    (DOCS / "data.json").write_text(json.dumps(site, ensure_ascii=False, separators=(",", ":")),
                                    encoding="utf-8")
    log(f"  Übersichtsseite: {len(by_key)} Karten in docs/data.json")


def write_summary(today: str, total: float, priced: int, missing: int) -> None:
    p = DATA / "wert_verlauf.csv"
    rows = p.read_text(encoding="utf-8").splitlines() if p.exists() else ["datum;wert_eur;karten_bewertet;ohne_preis"]
    rows = [r for r in rows if not r.startswith(today + ";")]
    rows.append(f"{today};{total:.2f};{priced};{missing}")
    DATA.mkdir(parents=True, exist_ok=True)
    p.write_text("\n".join(rows) + "\n", encoding="utf-8")


def write_owner_values(today: str, owner_total: dict[str, float]) -> None:
    """data/wert_verlauf_owner.json: {Datum: {Sammlung: Wert}}"""
    values = load_json("wert_verlauf_owner.json", {})
    values[today] = {slug: round(v, 2) for slug, v in owner_total.items()}
    save_json("wert_verlauf_owner.json", values, pretty=True)


def main() -> int:
    ap = argparse.ArgumentParser(description="MTG Preisalarm")
    ap.add_argument("--test-notification", action="store_true", help="nur eine Test-Nachricht an ntfy schicken")
    ap.add_argument("--sammlung-laden", action="store_true",
                    help="Sammlung(en) neu von Archidekt laden (sonst wird der gespeicherte Stand genutzt)")
    ap.add_argument("--nur", action="append", default=[], metavar="NAME",
                    help="mit --sammlung-laden: nur diese Sammlung neu laden (mehrfach möglich, z. B. --nur mika)")
    args = ap.parse_args()
    cfg = tomllib.loads((ROOT / "config.toml").read_text(encoding="utf-8"))

    if args.test_notification:
        notify(cfg, "✅ MTG Preisalarm eingerichtet", "Die Benachrichtigungen kommen an.", tags=["tada"])
        return 0

    today = dt.datetime.now(dt.timezone.utc).date().isoformat()
    try:
        return run(cfg, today, refresh_collection=args.sammlung_laden, only=set(args.nur) or None)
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
