import json, tempfile, time, os, unittest
from monitor import Store, parse_entry

A = "U: 100001 ( SITE-A) A: 2026-12-21 10:00:00.000 P25 RF "
S = A + "RF voice transmission from 1234567 to TG 2001"
E = A + "RF end of transmission, 2.0 seconds, BER: 0.1%"
T = "U: 100001 ( SITE-A) I: (RF) P25, TDU (Simple Terminator Data Unit), total frames: 9, bits: 11097, undecodable LC: 0, errors: 14, BER: 0.1262%"
FE = "I: (MSTR) P25, Call End, peer = 100001, ssrc = 100001, sysId = $001, netId = $BB800, srcId = 1234567, dstId = 2001, duration = 2, streamId = 5, fromUpstream = 0"

class T1(unittest.TestCase):
    def setUp(self): self.s = Store(":memory:", {"ber_sites": []}, None)
    def test_call(self):
        self.s.feed(100, S); st = self.s.state()
        self.assertEqual((len(st["talkers"]), st["talkers"][0]["src"], st["heard"]), (1, 1234567, []))
        self.s.feed(102, E); self.s.feed(102.01, T); st = self.s.state()
        self.assertEqual(st["talkers"], []); h = st["heard"][0]
        self.assertEqual((h["ber"], h["duration"], h["lost"], h["dst"]), (0.1262, 2.0, False, 2001))
    def test_zero_only_site_is_na(self):
        self.s.feed(100, S); self.s.feed(102, E.replace("0.1%", "0.0%"))
        self.assertIsNone(self.s.state()["heard"][0]["ber"])
        self.s.settings["ber_sites"] = [100001]
        self.assertEqual(self.s.state()["heard"][0]["ber"], 0.0)
    def test_tdu_before_end_and_with_timestamp(self):
        for i, t in enumerate((T, T.replace("I: (RF)", "I: 2026-12-19T18:21:52.887 (RF)"))):
            b = 100 * (i + 1); self.s.feed(b, S); self.s.feed(b + 2, t); self.s.feed(b + 2.0002, E)
            self.assertEqual(self.s.state()["heard"][0]["ber"], 0.1262)
            self.s.feed(b + 50, S); self.s.feed(b + 52, E); self.s.feed(b + 52.002, t)
            self.assertEqual(self.s.state()["heard"][0]["ber"], 0.1262)
    def test_late_tdu_ignored(self):
        self.s.feed(100, S); self.s.feed(102, E); self.s.feed(110, T)
        self.assertEqual(self.s.state()["heard"][0]["ber"], 0.1)
    def test_encrypted_and_lost(self):
        self.s.feed(100, S.replace("RF voice", "RF encrypted voice")); self.assertTrue(self.s.state()["talkers"][0]["encrypted"])
        self.s.feed(104, A + "transmission lost, loss watchdog timeout, 3.1 seconds, BER: 2.5%, loss count: 4")
        h = self.s.state()["heard"][0]; self.assertEqual((h["lost"], h["ber"], h["duration"]), (True, 2.5, 3.1))
    def test_missing_end(self):
        self.s.feed(100, S); self.s.feed(103, FE); self.s.read_at = 0; self.s.expire(105); self.assertEqual(len(self.s.state()["talkers"]), 1)
        self.s.expire(109); h = self.s.state()["heard"][0]; self.assertEqual((h["lost"], h["duration"], h["ber"]), (True, 3.0, None))
        self.s.feed(200, S); self.s.read_at = 0; self.s.expire(501); self.assertEqual(self.s.state()["talkers"], [])
    def test_history_not_expired_while_catching_up(self):
        now = time.time(); self.s.feed(now - 9000, S); self.s.expire(now); self.assertIn(100001, self.s.active)
        self.s.expire(now + 60); self.assertEqual(self.s.active, {})
    def test_restart_no_duplicates(self):
        p = os.path.join(tempfile.mkdtemp(), "t.db")
        for _ in range(2):
            s = Store(p, {}, None); s.feed(100, S); s.save("c1"); self.assertIsNone(s.meta("cursor"))
            s.feed(102, E); s.feed(102.1, T); s.save("c2"); self.assertEqual(s.meta("cursor"), "c2")
            self.assertEqual(len(s.state()["heard"]), 1); s.db.execute("DELETE FROM meta"); s.db.commit(); s.db.close()
    def test_names(self):
        d = tempfile.mkdtemp(); p, q = os.path.join(d, "c.json"), os.path.join(d, "n.json")
        json.dump({"1234567": "N0CALL"}, open(p, "w"))
        s = Store(":memory:", {}, p, q); s.feed(100, S); t = s.state()["talkers"][0]
        self.assertEqual((t["callsign"], t["name"]), ("N0CALL", None))  # names file not there yet
        json.dump({"1234567": "Pat"}, open(q, "w")); self.assertEqual(s.state()["talkers"][0]["name"], "Pat")
        s.feed(102, E); self.assertEqual(s.state()["heard"][0]["name"], "Pat")
        open(q, "w").write("{bad"); os.utime(q, (1, 1)); self.assertEqual(s.state()["heard"][0]["name"], "Pat")
    def test_quiet_site_listed_but_not_heard(self):
        net = A.replace("P25 RF", "P25 Net") + "network voice transmission from 1 to TG 2"
        self.s.feed(50, net); self.assertEqual([(x["peer"], x["heard"]) for x in self.s.state()["sites"]], [(100001, None)])
        self.s.feed(100, S); self.s.feed(102, E); self.s.feed(200, net)
        self.assertEqual(self.s.state()["sites"][0]["heard"], 102)
    def test_site_shows_ber_of_last_call(self):
        ber = lambda: self.s.state()["sites"][0]["ber"]
        self.s.feed(100, S); self.assertIsNone(ber())
        self.s.feed(102, E.replace("0.1%", "2.5%")); self.assertEqual(ber(), 2.5)
        self.s.feed(200, S); self.s.feed(202, E); self.assertEqual(ber(), 0.1)
        self.s.sites[100001]["ber_seen"] = 0; self.assertIsNone(ber())  # site without reliable BER
    def test_rejected(self):
        R = A + "RF voice rejection from 5 to TG 2099"
        self.s.feed(100, S); self.s.feed(102, E.replace("0.1%", "2.5%")); self.s.feed(200, R); st = self.s.state()
        h = st["heard"][0]; self.assertEqual((h["src"], h["dst"], h["group"], h["duration"], h["ber"]), (5, 2099, True, None, None))
        self.assertEqual((st["talkers"], st["sites"][0]["heard"], st["sites"][0]["ber"]), ([], 200, 2.5))
        self.s.feed(300, S); self.s.feed(301, R); self.assertEqual(len(self.s.state()["talkers"]), 1)  # ongoing call unaffected
        self.s.feed(303, E); self.assertEqual(self.s.state()["heard"][0]["duration"], 2.0)
    def test_patch_call(self):
        P = "U: 009000001 ( PATCH-A) I: %s(HOST) %sP25, call %s, srcId = %d, dstId = %d"
        for i, t in enumerate(("", "2026-12-28 07:09:36.794 ", "2026-12-28T07:15:08.843 ")):
            b = 100 * (i + 1)
            self.s.feed(b, P % (t, "MMDVM ", "start", 0, 0)); self.assertEqual(self.s.state()["talkers"][0]["peer"], 9000001)
            self.s.feed(b + 2, P % (t, "MMDVM ", "end", 1234567, 2001) + ", dur = 2s"); st = self.s.state(); h = st["heard"][0]
            self.assertEqual((st["talkers"], len(st["heard"])), ([], i + 1))  # IDs come from the end line
            self.assertEqual((h["src"], h["dst"], h["group"], h["duration"], h["ber"], h["lost"]), (1234567, 2001, True, 2.0, None, False))
            self.s.feed(b + 50, P % (t, "", "start", 5, 2001)); self.assertEqual(self.s.state()["talkers"], [])  # network to MMDVM
        self.assertEqual(self.s.state()["sites"][0]["heard"], 302)
    def test_radio_filter(self):
        self.s.names["callsign"] = {"1234567": "N0CALL"}
        self.s.feed(50, S.replace("1234567", "42")); self.s.feed(52, E)
        for b in range(100, 1300, 10): self.s.feed(b, S); self.s.feed(b + 2, E)
        st = self.s.state(); self.assertEqual((len(st["heard"]), {c["src"] for c in st["heard"]}), (100, {1234567}))
        self.assertEqual(st["radios"], [{"src": 1234567, "callsign": "N0CALL"}, {"src": 42, "callsign": None}])
        self.assertEqual([c["end"] for c in self.s.heard(42)], [52])  # older than the newest 100 calls
        self.assertEqual((len(self.s.heard(1234567)), self.s.heard(7)), (100, []))
    def test_ignored_lines(self):
        for m in ("junk", A.replace("P25 RF", "P25 Net") + "network voice transmission from 1 to TG 2"):
            self.s.feed(1, m)
        self.assertEqual((self.s.state()["talkers"], self.s.state()["heard"]), ([], [])); self.assertIsNone(parse_entry("{bad"))
unittest.main(argv=["x"], verbosity=1)
