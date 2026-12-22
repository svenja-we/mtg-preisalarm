"""Offline-Test: simuliert Archidekt, Scryfall, Cardmarket und ntfy über mehrere Tage."""
import json
import sys
import tempfile
import tomllib
import unittest
from unittest import mock
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import preisalarm as pa  # noqa: E402

REAL_CFG = tomllib.loads((Path(pa.__file__).parent / "config.toml").read_text(encoding="utf-8"))
# Standard: eine Sammlung, ohne Wunsch-Decks
CFG = {**{k: v for k, v in REAL_CFG.items() if k != "decks"}, "collections": [{"name": "Ich", "id": 1}]}

MIKA_ID = 222
MIKA = [  # Mikas Sammlung: hat auch Rhystic Study (gleiche Karte wie du) und eine eigene Karte
    ("sid-rhystic", "Rhystic Study", "pcy", "Normal", 3),
    ("sid-mika", "Mikas Karte", "mh2", "Normal", 1),
]
COLLECTION = [  # (scryfall_id, name, set, modifier, qty)
    ("sid-rhystic", "Rhystic Study", "pcy", "Normal", 1),
    ("sid-rhystic", "Rhystic Study", "pcy", "Normal", 1),   # zweiter Eintrag (anderer Zustand)
    ("sid-sol", "Sol Ring", "c21", "Foil", 1),
    ("sid-bulk", "Elvish Mystic", "c14", "Normal", 4),
    ("sid-etched", "Some Etched", "cmr", "Etched", 1),
    ("sid-token", "Unknown Token", "tc21", "Normal", 1),     # ohne Cardmarket-ID
]
CM = {"sid-rhystic": 1001, "sid-sol": 1002, "sid-bulk": 1003, "sid-etched": 1004, "sid-mika": 1005}


FOLDERS = {10: "Besitze", 20: "wunsch", 30: "Home"}
# Decks für die Wunschliste: (id, Name, Ordner-ID, [(scryfall_id, Kartenname, Menge, Kategorie)])
DECKS = [
    (1, "Mein Deck", 10, [("sid-owned", "Arcane Signet", 1, "Ramp"),
                                   ("sid-maybe", "Mana Crypt", 1, "Maybeboard")]),
    (2, "Traumdeck", 20, [
        ("sid-sol-alt", "Sol Ring", 1, "Ramp"),          # anderer Druck als in der Sammlung -> vorhanden
        ("sid-owned", "Arcane Signet", 1, "Ramp"),       # steckt im Besitze-Deck -> vorhanden
        ("sid-maybe", "Mana Crypt", 1, "Ramp"),          # im Besitze-Deck nur Maybeboard -> fehlt
        ("sid-bulk", "Elvish Mystic", 6, "Creature"),    # 4 in der Sammlung -> 2 fehlen
        ("sid-island", "Island", 30, "Land"),            # Standardland zählt nicht
        ("sid-side", "Sideboard-Karte", 1, "Sideboard"),
        ("sid-side", "Sideboard-Karte", 1, "Raus"),      # Kategorie zählt nicht mit
    ]),
    (3, "Anderer Ordner", 30, [("sid-side", "Sideboard-Karte", 1, "Ramp")]),
]
ORACLE = {"sid-sol": "o-sol", "sid-sol-alt": "o-sol", "sid-owned": "o-signet", "sid-maybe": "o-crypt",
          "sid-bulk": "o-mystic", "sid-island": "o-island", "sid-side": "o-side"}
PRINTS = {  # oracle_id -> [(idProduct, Zusatzfelder)]
    "o-crypt": [(2001, {}), (2002, {}), (2003, {"set_type": "memorabilia"}), (2004, {"digital": True})],
    "o-mystic": [(1003, {})],
}


class FakeNet:
    def __init__(self):
        self.guide = {}
        self.sent = []
        self.archidekt_calls = 0
        self.archidekt_ids = []
        self.scryfall_calls = 0
        self.decks_down = False

    def http(self, url, data=None, headers=None, **_):
        if "edhrec.com" in url:
            self.edhrec_calls = getattr(self, "edhrec_calls", []) + [url]
            if "test-commander" not in url:
                raise pa.FetchError("HTTP 404 bei " + url)
            card = lambda i, n, num, syn=0.0: {"id": i, "name": n, "num_decks": num, "potential_decks": 100,
                                               "synergy": syn}
            return json.dumps({"container": {"json_dict": {"cardlists": [
                {"header": "Top Cards", "tag": "topcards", "cardviews": [card("sid-maybe", "Mana Crypt", 80)]},
                {"header": "Artifacts", "tag": "artifacts", "cardviews": [
                    card("sid-maybe", "Mana Crypt", 80), card("sid-sol", "Sol Ring", 95, 0.2),
                    card("sid-owned", "Arcane Signet", 90), card("sid-island", "Island", 99)]}]}}}).encode()
        if "/api/decks/" in url:
            if self.decks_down:
                raise pa.FetchError("HTTP 500")
            if "/folders/" in url:
                return json.dumps({"name": FOLDERS[int(url.rstrip("/").split("/")[-1])]}).encode()
            if "/v3/" in url:
                return json.dumps({"next": None, "results": [
                    {"id": i, "name": n, "parentFolderId": f, "owner": {"username": "Tester"}}
                    for i, n, f, _ in DECKS]}).encode()
            did = int(url.rstrip("/").split("/")[-1])
            cards = next(c for i, _, _, c in DECKS if i == did)
            return json.dumps({
                "categories": [{"name": "Raus", "includedInDeck": False}, {"name": "Ramp", "includedInDeck": True}],
                "cards": [{"quantity": q, "categories": [cat], "card": {"uid": u, "oracleCard": {"name": n}}}
                          for u, n, q, cat in cards]}).encode()
        if "/cards/search" in url:
            oid = url.split("oracleid%3A")[1].split("&")[0]
            return json.dumps({"has_more": False, "data": [
                {"cardmarket_id": pid, "set": "abc", "finishes": ["nonfoil"], **extra}
                for pid, extra in PRINTS.get(oid, [])]}).encode()
        if "archidekt.com" in url:
            self.archidekt_calls += 1
            self.archidekt_ids.append(int(url.split("/collection/")[1].split("/")[0]))
            page = int(url.split("page=")[1])
            per = 4
            source = MIKA if f"/collection/{MIKA_ID}/" in url else COLLECTION
            rows = source[(page - 1) * per: page * per]
            res = [{"quantity": q, "modifier": m, "foil": m == "Foil",
                    "card": {"uid": s, "name": n, "collectorNumber": "1",
                             "edition": {"editioncode": st}}} for s, n, st, m, q in rows]
            nxt = page * per < len(source)
            return json.dumps({"count": len(source), "results": res, "owner": {"username": "Tester"},
                               "next": f"x?page={page + 1}" if nxt else None}).encode()
        if "scryfall" in url:
            self.scryfall_calls += 1
            ids = [i["id"] for i in json.loads(data)["identifiers"]]
            known = [i for i in ids if i in CM or i in ORACLE]
            found = [{"id": i, "name": i, "set": "xxx", "set_name": "Set X", "cardmarket_id": CM.get(i),
                      "rarity": "rare", "color_identity": ["U"],
                      "type_line": "Basic Land — Island" if i == "sid-island" else "Enchantment",
                      "oracle_id": ORACLE.get(i),
                      "image_uris": {"normal": f"https://img/{i}.jpg"},
                      "purchase_uris": {"cardmarket": f"https://cm/{CM.get(i)}"}} for i in known]
            nf = [{"id": i} for i in ids if i not in known]
            return json.dumps({"data": found, "not_found": nf}).encode()
        if "cardmarket" in url:
            rows = [{"idProduct": pid, "idCategory": 1, "trend": p[0], "trend-foil": p[1],
                     "avg7": 0} for pid, p in self.guide.items()]
            rows.append({"idProduct": 999999, "trend": 5})  # fremdes Produkt
            return json.dumps({"version": 1, "createdAt": "x", "priceGuides": rows}).encode()
        if "ntfy" in url:
            self.sent.append(json.loads(data))
            return b"{}"
        raise AssertionError(url)


class Test(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        pa.DATA = Path(self.tmp.name) / "data"
        pa.DOCS = Path(self.tmp.name) / "docs"
        pa.os.environ["NTFY_TOPIC"] = "test-topic"
        self.net = FakeNet()
        self.cfg = CFG

    def two_owners(self):
        self.cfg = {**CFG, "collections": [{"name": "Ich", "id": 1}, {"name": "Mika", "id": MIKA_ID}]}

    def test_real_config_is_valid(self):
        owners = pa.owners_from_config(REAL_CFG)
        self.assertTrue(owners)
        self.assertEqual(len({o["slug"] for o in owners}), len(owners))

    def tearDown(self):
        self.tmp.cleanup()

    def day(self, date, prices, refresh=False):
        self.net.guide = prices
        self.net.sent.clear()
        rc = pa.run(self.cfg, date, http=self.net.http, sleep=lambda s: None, refresh_collection=refresh)
        self.assertEqual(rc, 0)
        return list(self.net.sent)

    def with_decks(self):
        self.cfg = {**CFG, "decks": {"owned_folder": "Besitze", "wishlist_folder": "Wunsch"}}

    def wish(self):
        return json.loads((pa.DOCS / "data.json").read_text())["wishlist"]["ich"]

    def test_wishlist_missing_cards_and_cheapest_print(self):
        self.with_decks()
        guide = {1001: (10.0, None), 1002: (2.0, 5.0), 1003: (0.2, 1.0), 2001: (90.0, None), 2002: (70.0, None),
                 2003: (1.0, None), 2004: (1.0, None)}
        self.day("2026-12-01", guide)
        self.day("2026-12-02", {**guide, 2002: (75.0, None)})
        [deck] = self.wish()
        self.assertEqual((deck["name"], deck["size"]), ("Traumdeck", 39))
        rows = {r["n"]: r for r in deck["cards"]}
        self.assertEqual(set(rows), {"Mana Crypt", "Elvish Mystic"})
        self.assertEqual((rows["Mana Crypt"]["q"], rows["Mana Crypt"]["p"]), (1, 75.0))
        self.assertEqual(rows["Mana Crypt"]["h"], [70.0, 75.0])
        self.assertEqual((rows["Elvish Mystic"]["q"], rows["Elvish Mystic"]["p"]), (2, 0.2))
        [mine] = json.loads((pa.DOCS / "data.json").read_text())["owned"]["ich"]
        self.assertEqual((mine["name"], [(c["n"], c["q"]) for c in mine["cards"]]),
                         ("Mein Deck", [("Arcane Signet", 1)]))     # ohne Maybeboard
        have = {c["n"]: (c["q"], c["src"]) for c in deck["have"]}
        self.assertEqual(have, {"Sol Ring": (1, "Sammlung"), "Arcane Signet": (1, "Mein Deck"),
                                "Elvish Mystic": (4, "Sammlung"), "Island": (30, "Standardland")})
        # Wunschkarten zählen nicht zum Sammlungswert und lösen keinen Alarm aus
        self.assertEqual(self.day("2026-12-03", {**guide, 2002: (500.0, None), 2001: (500.0, None)}), [])
        site = json.loads((pa.DOCS / "data.json").read_text())
        self.assertNotIn("Mana Crypt", [c["n"] for c in site["cards"]])
        # "Für Freunde": frei = nicht im Besitze-Deck und von keinem Wunsch-Deck gebraucht (hier Sol Ring + Rhystic Study)
        free = {(k, o): q for k, o, q in site["free"]}
        self.assertEqual(free[("1001:nonfoil", "ich")], 2)
        self.assertNotIn(("1003:nonfoil", "ich"), free)     # alle 4 Elvish Mystic braucht das Wunsch-Deck

    def test_edhrec_helpers(self):
        self.assertEqual(pa.edhrec_slug(["Galadriel, Light of Valinor"]), "galadriel-light-of-valinor")
        self.assertEqual(pa.edhrec_slug(["Zimone, Quandrix Prodigy // Zimone"]), "zimone-quandrix-prodigy")
        self.assertEqual(pa.edhrec_slug(["Tymna the Weaver", "Thrasios, Triton Hero"]),
                         "thrasios-triton-hero-tymna-the-weaver")
        self.assertEqual(pa.edhrec_slug(["Éowyn, Shieldmaiden"]), "eowyn-shieldmaiden")

    def test_suggestions_from_edhrec(self):
        commander = (4, "Cmd Deck", 10, [("sid-cmdr", "Test Commander", 1, "Commander"),
                                         ("sid-owned", "Arcane Signet", 1, "Ramp")])
        with mock.patch.object(sys.modules[__name__], "DECKS", DECKS + [commander]), \
                mock.patch.dict(ORACLE, {"sid-cmdr": "o-cmdr"}):
            self.with_decks()
            guide = {1002: (2.0, 5.0), 1003: (0.2, 1.0), 2001: (90.0, None), 2002: (70.0, None)}
            self.day("2026-12-01", guide)
            site = json.loads((pa.DOCS / "data.json").read_text())
            [(deck_id, sug)] = site["suggest"]["ich"].items()
            self.assertEqual(deck_id, "4")
            self.assertEqual(sug["cmd"], ["Test Commander"])
            rows = {c["n"]: c for c in sug["cards"]}
            # Arcane Signet steckt im Deck, Island ist ein Standardland: beide fehlen in den Vorschlägen
            self.assertEqual(set(rows), {"sid-maybe", "sid-sol"})   # FakeNet nennt Karten wie ihre ID
            self.assertEqual((rows["sid-sol"]["src"], rows["sid-sol"]["inc"], rows["sid-sol"]["cat"]),
                             ("Sammlung", 0.95, "Artifacts"))
            self.assertEqual((rows["sid-maybe"]["src"], rows["sid-maybe"]["p"], rows["sid-maybe"]["inc"]),
                             (None, 70.0, 0.8))
            # Zweiter Lauf am nächsten Tag: EDHREC kommt aus dem Zwischenspeicher
            calls = len(self.net.edhrec_calls)
            self.day("2026-12-02", guide)
            self.assertEqual(len(self.net.edhrec_calls), calls)
            self.day("2026-12-09", guide)
            self.assertEqual(len(self.net.edhrec_calls), calls + 1)

    def test_edhrec_unknown_commander_is_silent(self):
        warnings = []
        cache = pa.update_edhrec({"nope"}, {}, "2026-12-01", warnings, http=FakeNet().http, sleep=lambda s: None)
        self.assertEqual((cache["nope"]["cards"], warnings), ([], []))

    def test_wish_alarm_when_missing_card_gets_cheaper(self):
        self.with_decks()
        self.cfg = {**self.cfg, "wish_alarm": {"min_decrease_percent": 20, "min_decrease_eur": 1.0}}
        guide = {1003: (0.2, 1.0), 2001: (90.0, None), 2002: (10.0, None)}
        for d in range(1, 4):
            self.assertEqual(self.day(f"2026-12-0{d}", guide), [])
        cheap = {**guide, 2002: (7.0, None)}
        [msg] = self.day("2026-12-04", cheap)
        self.assertIn("Mana Crypt", msg["title"])
        self.assertIn("10,00 € → 7,00 € (-30 %) – für Traumdeck", msg["message"])
        self.assertEqual(self.day("2026-12-05", cheap), [])          # nicht noch einmal
        log = json.loads((pa.DATA / "wish_alerts_log.json").read_text())
        self.assertEqual([x["name"] for x in log], ["Mana Crypt"])

    def test_sell_candidates_keep_deck_cards(self):
        mapping = {s: {"oracle_id": o} for s, o in (("a", "x"), ("a2", "x"), ("b", "y"), ("c", "z"))}
        card = lambda s, price, q: {"scryfall_id": s, "finish": "nonfoil", "owner": "ich", "key": s,
                                    "price": price, "quantity": q}
        cards = [card("a", 30.0, 1), card("a2", 15.0, 1), card("b", 40.0, 3), card("c", 2.0, 1)]
        decks = {"ich": [{"kind": "owned", "cards": [{"scryfall_id": "a", "finish": "nonfoil", "quantity": 1}]},
                         {"kind": "wish", "cards": [{"scryfall_id": "b", "quantity": 1}]}]}
        # "a" steckt im Deck, "a2" (anderer Druck) ist frei, eine "b" ist reserviert, "c" ist zu billig
        self.assertEqual(pa.sell_data(cards, decks, mapping, 10.0),
                         [{"k": "a2", "o": "ich", "q": 1}, {"k": "b", "o": "ich", "q": 2}])

    def test_deck_bound_counts_only_owned_decks(self):
        mapping = {"a": {"oracle_id": "x"}, "b": {"oracle_id": "y"}}
        cards = [{"scryfall_id": s, "finish": "nonfoil", "owner": "ich", "key": s, "price": 1.0, "quantity": 3}
                 for s in ("a", "b")]
        decks = {"ich": [{"kind": "owned", "cards": [{"scryfall_id": "a", "finish": "nonfoil", "quantity": 2}]},
                         {"kind": "wish", "cards": [{"scryfall_id": "b", "quantity": 1}]}]}
        self.assertEqual(pa.deck_bound(cards, decks, mapping), {"a": {"ich": 2}})

    def test_trades_between_collections(self):
        self.with_decks()
        self.cfg = {**self.cfg, "collections": [{"name": "Ich", "id": 1}, {"name": "Mika", "id": MIKA_ID}]}
        decks = {"ich": [{"kind": "wish", "name": "Traumdeck", "cards": []}],
                 "mika": [{"kind": "owned", "name": "Mikas Deck", "cards": [{"scryfall_id": "a", "quantity": 1}]}]}
        mapping = {"a": {"oracle_id": "o-a"}, "b": {"oracle_id": "o-b"}}
        coll = {"ich": [], "mika": [{"scryfall_id": "a", "quantity": 1, "set": "AAA", "finish": "nonfoil"},
                                    {"scryfall_id": "b", "quantity": 3, "set": "BBB", "finish": "foil"}]}
        wish = {"ich": [{"name": "Traumdeck", "missing": [{"oracle_id": "o-a", "name": "A", "quantity": 1},
                                                        {"oracle_id": "o-b", "name": "B", "quantity": 2}]}]}
        [t] = pa.trade_list(wish, decks, coll, mapping)   # A steckt in Mikas Deck, nur B ist übrig
        self.assertEqual((t["from"], t["to"], t["name"], t["quantity"], t["sets"]),
                         ("mika", "ich", "B", 2, ["BBB Foil"]))
        self.day("2026-12-01", {1003: (0.2, 1.0)})
        self.assertIsInstance(json.loads((pa.DOCS / "data.json").read_text())["trades"], list)

    def test_wishlist_keeps_last_decks_if_archidekt_fails(self):
        self.with_decks()
        guide = {1003: (0.2, 1.0), 2001: (90.0, None)}
        self.day("2026-12-01", guide)
        self.net.decks_down = True
        sent = self.day("2026-12-02", guide)
        self.assertIn("Decks nicht lesbar", sent[0]["message"])
        self.assertEqual([d["name"] for d in self.wish()], ["Traumdeck"])

    def test_full_flow(self):
        base = {1001: (10.0, 30.0), 1002: (2.0, 5.0), 1003: (0.2, 1.0), 1004: (None, 8.0)}
        # 7 ruhige Tage
        for d in range(1, 8):
            sent = self.day(f"2026-12-0{d}", base)
            self.assertEqual(sent, [], f"Tag {d}: kein Alarm erwartet")
        self.assertEqual(self.net.scryfall_calls, 1, "Mapping sollte gecacht werden")

        # Tag 8: Rhystic +50 % (+5 €) -> Alarm; Sol Ring Foil +100 % aber nur +5 € -> Alarm;
        # Bulk 0,20 -> 0,90: +350 %, aber unter 1 € und < 3 € -> kein Alarm
        # Etched 8 -> 10: +25 % -> kein Alarm
        spike = {1001: (15.0, 30.0), 1002: (2.0, 10.0), 1003: (0.9, 1.0), 1004: (None, 10.0)}
        sent = self.day("2026-12-08", spike)
        self.assertEqual(len(sent), 1)
        msg = sent[0]
        self.assertIn("2 Karten", msg["title"])
        self.assertIn("2× Rhystic Study (PCY)", msg["message"])      # Mengen zusammengefasst
        self.assertIn("Sol Ring (C21, Foil)", msg["message"])
        self.assertIn("10,00 € → 15,00 € (+50 %)", msg["message"])
        self.assertNotIn("Elvish", msg["message"])
        self.assertNotIn("Etched", msg["message"])
        print("\n--- Beispiel-Nachricht ---\n" + msg["title"] + "\n" + msg["message"])

        # Tag 9: Preis bleibt hoch -> kein erneuter Alarm (Cooldown)
        self.assertEqual(self.day("2026-12-09", spike), [])
        # Tag 10: Rhystic springt nochmal deutlich (15 -> 25) -> neuer Alarm nur für Rhystic
        spike2 = dict(spike); spike2[1001] = (25.0, 30.0)
        sent = self.day("2026-12-10", spike2)
        self.assertEqual(len(sent), 1)
        self.assertIn("Rhystic Study", sent[0]["title"])
        self.assertEqual(sent[0]["click"], "https://cm/1001")

        # Verlauf & Wertverlauf
        hist = json.loads((pa.DATA / "history.json").read_text())
        self.assertEqual(len(hist["dates"]), 10)
        self.assertEqual(hist["prices"]["1001:nonfoil"][-1], 25.0)
        self.assertEqual(hist["prices"]["1004:foil"][0], 8.0)   # Etched als Foil bewertet
        csv = (pa.DATA / "wert_verlauf.csv").read_text().splitlines()
        self.assertEqual(len(csv), 11)
        # Tag 1: 2*10 + 5 + 4*0.2 + 8 = 33.80
        self.assertTrue(csv[1].startswith("2026-12-01;33.80;4;1"), csv[1])

    BASE = {1001: (10.0, 30.0), 1002: (2.0, 5.0), 1003: (0.2, 1.0), 1004: (None, 8.0), 1005: (4.0, 4.0)}

    def test_two_collections_one_message_with_owners(self):
        self.two_owners()
        for d in range(1, 8):
            self.assertEqual(self.day(f"2026-12-0{d}", self.BASE), [])
        # Beide Sammlungen wurden geladen, Preisverlauf ist pro Karte gemeinsam
        self.assertEqual(sorted(set(self.net.archidekt_ids)), [1, MIKA_ID])
        hist = json.loads((pa.DATA / "history.json").read_text())
        self.assertEqual(len(hist["prices"]["1001:nonfoil"]), 7)
        # Rhystic (du 2×, Mika 3×) +50 %, Mikas Karte 4 -> 8 € (+100 %)
        sent = self.day("2026-12-08", {**self.BASE, 1001: (15.0, 30.0), 1005: (8.0, 8.0)})
        self.assertEqual(len(sent), 1, "alle Sammlungen in EINER Nachricht")
        msg = sent[0]["message"]
        self.assertIn("5× Rhystic Study (PCY) – Ich 2×, Mika 3×", msg)
        self.assertIn("Mikas Karte (MH2) – Mika", msg)
        self.assertIn("davon Ich +10,00 € · Mika +19,00 €", msg)   # 2×5 ; 3×5 + 1×4
        log = json.loads((pa.DATA / "alerts_log.json").read_text())
        self.assertEqual({tuple(x["owners"]) for x in log}, {("ich", "mika"), ("mika",)})
        # Übersichtsseite: Mengen pro Besitzer, Wert pro Sammlung
        site = json.loads((pa.DOCS / "data.json").read_text())
        self.assertEqual([o["id"] for o in site["owners"]], ["ich", "mika"])
        rh = next(c for c in site["cards"] if c["n"] == "Rhystic Study")
        self.assertEqual((rh["q"], rh["o"]), (5, {"ich": 2, "mika": 3}))
        self.assertEqual(site["value_by_owner"]["mika"][-1], ["2026-12-08", 3 * 15.0 + 8.0])
        self.assertEqual(site["value_by_owner"]["ich"][-1][1] + site["value_by_owner"]["mika"][-1][1],
                         site["value"][-1][1])

    def test_single_collection_message_has_no_owner(self):
        for d in range(1, 8):
            self.day(f"2026-12-0{d}", self.BASE)
        sent = self.day("2026-12-08", {**self.BASE, 1001: (15.0, 30.0)})
        self.assertNotIn("Ich", sent[0]["message"])
        self.assertNotIn("davon", sent[0]["message"])

    def test_refresh_only_one_collection(self):
        self.two_owners()
        self.day("2026-12-01", self.BASE)
        self.net.archidekt_ids.clear()
        self.net.guide = self.BASE
        pa.run(self.cfg, "2026-12-02", http=self.net.http, sleep=lambda s: None,
               refresh_collection=True, only={"mika"})
        self.assertEqual(set(self.net.archidekt_ids), {MIKA_ID})
        meta = json.loads((pa.DATA / "collection_meta.json").read_text())
        self.assertEqual((meta["ich"]["loaded"], meta["mika"]["loaded"]), ("2026-12-01", "2026-12-02"))
        with self.assertRaises(ValueError):
            pa.run(self.cfg, "2026-12-03", http=self.net.http, sleep=lambda s: None,
                   refresh_collection=True, only={"gibtsnicht"})

    def test_new_friend_added_later_and_broken_friend_does_not_stop_run(self):
        self.day("2026-12-01", self.BASE)                  # nur du
        self.two_owners()                                   # Mika kommt dazu
        self.day("2026-12-02", self.BASE)
        self.assertIn(MIKA_ID, self.net.archidekt_ids)      # Mika wird automatisch erstmalig geladen
        site = json.loads((pa.DOCS / "data.json").read_text())
        # Tag 1 gehörte komplett dir, ab Tag 2 gibt es beide
        self.assertEqual(len(site["value_by_owner"]["ich"]), 2)
        self.assertEqual(len(site["value_by_owner"]["mika"]), 1)
        # Mikas Archidekt ist kaputt, es gibt aber einen Stand -> Warnung, Lauf geht weiter
        orig = self.net.http

        def broken(url, **kw):
            if f"/collection/{MIKA_ID}/" in url:
                raise pa.FetchError("HTTP 404")
            return orig(url, **kw)
        self.net.guide = self.BASE
        self.net.sent.clear()
        rc = pa.run(self.cfg, "2026-12-03", http=broken, sleep=lambda s: None, refresh_collection=True)
        self.assertEqual(rc, 0)
        self.assertIn("Mika: Archidekt nicht lesbar", self.net.sent[0]["message"])

    def test_legacy_files_are_migrated(self):
        self.day("2026-12-01", self.BASE)
        # alten Dateistand von vor der Umstellung nachbauen
        (pa.DATA / "collection_ich.json").rename(pa.DATA / "collection.json")
        (pa.DATA / "collection_meta.json").write_text('{"loaded":"2026-12-01","entries":4}')
        self.net.archidekt_calls = 0
        self.day("2026-12-02", self.BASE)
        self.assertEqual(self.net.archidekt_calls, 0, "gespeicherter Stand muss weiter genutzt werden")
        self.assertFalse((pa.DATA / "collection.json").exists())
        meta = json.loads((pa.DATA / "collection_meta.json").read_text())
        self.assertEqual(meta["ich"]["loaded"], "2026-12-01")

    def test_rerun_same_day_does_not_duplicate(self):
        base = {1001: (10.0, 30.0), 1002: (2.0, 5.0), 1003: (0.2, 1.0), 1004: (None, 8.0)}
        self.day("2026-12-01", base)
        self.day("2026-12-01", base)
        hist = json.loads((pa.DATA / "history.json").read_text())
        self.assertEqual(hist["dates"], ["2026-12-01"])

    def test_archidekt_down_uses_last_snapshot(self):
        base = {1001: (10.0, 30.0), 1002: (2.0, 5.0), 1003: (0.2, 1.0), 1004: (None, 8.0)}
        self.day("2026-12-01", base)
        orig = self.net.http

        def broken(url, **kw):
            if "archidekt" in url:
                raise pa.FetchError("HTTP 503")
            return orig(url, **kw)
        self.net.guide = base
        self.net.sent.clear()
        rc = pa.run(CFG, "2026-12-02", http=broken, sleep=lambda s: None, refresh_collection=True)
        self.assertEqual(rc, 0)
        self.assertEqual(len(self.net.sent), 1)
        self.assertIn("Hinweis", self.net.sent[0]["title"])

    def test_collection_only_loaded_on_request(self):
        base = {1001: (10.0, 30.0), 1002: (2.0, 5.0), 1003: (0.2, 1.0), 1004: (None, 8.0)}
        self.day("2026-12-01", base)                 # erster Lauf: kein Stand -> lädt
        first = self.net.archidekt_calls
        self.assertGreater(first, 0)
        self.day("2026-12-02", base)                 # normaler Lauf: keine Abfrage
        self.day("2026-12-03", base)
        self.assertEqual(self.net.archidekt_calls, first)
        self.day("2026-12-04", base, refresh=True)   # Haken gesetzt: lädt neu
        self.assertGreater(self.net.archidekt_calls, first)
        meta = json.loads((pa.DATA / "collection_meta.json").read_text())
        self.assertEqual(meta["ich"]["loaded"], "2026-12-04")

    def test_site_data(self):
        base = {1001: (10.0, 30.0), 1002: (2.0, 5.0), 1003: (0.2, 1.0), 1004: (None, 8.0)}
        for d in range(1, 8):
            self.day(f"2026-12-0{d}", base)
        self.day("2026-12-08", {**base, 1001: (15.0, 30.0)})
        site = json.loads((pa.DOCS / "data.json").read_text())
        self.assertEqual(len(site["dates"]), 8)
        self.assertEqual(len(site["value"]), 8)
        self.assertEqual(len(site["alerts"]), 1)
        top = site["cards"][0]
        self.assertEqual(top["n"], "Rhystic Study")          # 2 × 15 € = höchster Gesamtwert
        self.assertEqual(top["q"], 2)
        self.assertEqual(top["img"], "https://img/sid-rhystic.jpg")
        self.assertEqual(top["h"][-1], 15.0)
        self.assertEqual(top["t"], "Enchantment")
        self.assertEqual(len(site["cards"]), 4)

    def test_mapping_upgrade_refetches_old_entries(self):
        old = {"sid-sol": {"cm": 1002, "name": "Sol Ring", "set": "C21", "checked": "2026-12-01"}}
        coll = [{"scryfall_id": "sid-sol"}]
        m = pa.update_mapping(coll, old, "2026-12-02", http=self.net.http, sleep=lambda s: None)
        self.assertEqual(m["sid-sol"]["v"], pa.MAP_VERSION)
        self.assertEqual(m["sid-sol"]["img"], "https://img/sid-sol.jpg")

    def test_main_type(self):
        self.assertEqual(pa.main_type("Artifact Creature — Golem"), "Creature")
        self.assertEqual(pa.main_type("Legendary Planeswalker — Jace"), "Planeswalker")
        self.assertEqual(pa.main_type("Basic Land — Island"), "Land")
        self.assertEqual(pa.main_type("Instant // Sorcery"), "Instant")

    def test_history_pruning(self):
        h = {"dates": [], "prices": {}}
        for i in range(1, 31):
            h = pa.update_history(h, f"2026-11-{i:02d}", {"a": 1.0}, keep_days=10)
        self.assertEqual(h["dates"][0], "2026-11-20")
        self.assertEqual(len(h["prices"]["a"]), len(h["dates"]))

    def test_429_retry(self):
        import urllib.error, io
        calls = {"n": 0}
        real = pa.urllib.request.urlopen

        class Resp(io.BytesIO):
            def __enter__(self): return self
            def __exit__(self, *a): pass

        def fake_urlopen(req, timeout=0):
            calls["n"] += 1
            if calls["n"] < 3:
                raise urllib.error.HTTPError(req.full_url, 429, "Too Many", {"Retry-After": "1"}, None)
            return Resp(b'{"ok":1}')
        pa.urllib.request.urlopen = fake_urlopen
        try:
            waits = []
            out = pa.http_request("https://archidekt.com/x", sleep=waits.append)
        finally:
            pa.urllib.request.urlopen = real
        self.assertEqual(out, b'{"ok":1}')
        self.assertEqual(waits, [1.0, 1.0])


if __name__ == "__main__":
    unittest.main(verbosity=2)
