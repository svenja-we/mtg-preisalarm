"""Offline-Test: simuliert Archidekt, Scryfall, Cardmarket und ntfy über mehrere Tage."""
import json
import sys
import tempfile
import tomllib
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import preisalarm as pa  # noqa: E402

CFG = tomllib.loads((Path(pa.__file__).parent / "config.toml").read_text(encoding="utf-8"))

COLLECTION = [  # (scryfall_id, name, set, modifier, qty)
    ("sid-rhystic", "Rhystic Study", "pcy", "Normal", 1),
    ("sid-rhystic", "Rhystic Study", "pcy", "Normal", 1),   # zweiter Eintrag (anderer Zustand)
    ("sid-sol", "Sol Ring", "c21", "Foil", 1),
    ("sid-bulk", "Elvish Mystic", "c14", "Normal", 4),
    ("sid-etched", "Some Etched", "cmr", "Etched", 1),
    ("sid-token", "Unknown Token", "tc21", "Normal", 1),     # ohne Cardmarket-ID
]
CM = {"sid-rhystic": 1001, "sid-sol": 1002, "sid-bulk": 1003, "sid-etched": 1004}


class FakeNet:
    def __init__(self):
        self.guide = {}
        self.sent = []
        self.scryfall_calls = 0

    def http(self, url, data=None, headers=None, **_):
        if "archidekt.com" in url:
            page = int(url.split("page=")[1])
            per = 4
            rows = COLLECTION[(page - 1) * per: page * per]
            res = [{"quantity": q, "modifier": m, "foil": m == "Foil",
                    "card": {"uid": s, "name": n, "collectorNumber": "1",
                             "edition": {"editioncode": st}}} for s, n, st, m, q in rows]
            nxt = page * per < len(COLLECTION)
            return json.dumps({"count": len(COLLECTION), "results": res,
                               "next": f"x?page={page + 1}" if nxt else None}).encode()
        if "scryfall" in url:
            self.scryfall_calls += 1
            ids = [i["id"] for i in json.loads(data)["identifiers"]]
            found = [{"id": i, "name": i, "set": "xxx", "cardmarket_id": CM[i],
                      "purchase_uris": {"cardmarket": f"https://cm/{CM[i]}"}} for i in ids if i in CM]
            nf = [{"id": i} for i in ids if i not in CM]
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
        pa.DATA = Path(self.tmp.name)
        pa.os.environ["NTFY_TOPIC"] = "test-topic"
        self.net = FakeNet()

    def tearDown(self):
        self.tmp.cleanup()

    def day(self, date, prices):
        self.net.guide = prices
        self.net.sent.clear()
        rc = pa.run(CFG, date, http=self.net.http, sleep=lambda s: None)
        self.assertEqual(rc, 0)
        return list(self.net.sent)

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
        rc = pa.run(CFG, "2026-12-02", http=broken, sleep=lambda s: None)
        self.assertEqual(rc, 0)
        self.assertEqual(len(self.net.sent), 1)
        self.assertIn("Hinweis", self.net.sent[0]["title"])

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
