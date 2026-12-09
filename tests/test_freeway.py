"""freeway/: tiering default, ranker ordering, no raw output in probe files, unknown models are non_private."""
import json, os, shutil, sys, tempfile, unittest
ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT_DIR)
from freeway import policy, probe, rank

FIX = os.path.join(ROOT_DIR, "freeway", "fixtures")


def fix(name):
    with open(os.path.join(FIX, name)) as f:
        return json.load(f)


class TestPolicy(unittest.TestCase):
    def test_unknown_model_is_non_private(self):
        rows = policy.load()  # the shipped table
        tier, row = policy.lookup("vendor/never-heard-of-it:free", rows)
        self.assertEqual((tier, row), ("non_private", None))
        self.assertEqual(policy.lookup("opencode/alpha-free", [])[0], "non_private")

    def test_lookup_is_exact_id(self):
        rows = policy.load(os.path.join(FIX, "policy.sample.json"))
        self.assertEqual(policy.lookup("opencode/alpha-free", rows)[0], "zdr")
        self.assertEqual(policy.lookup("opencode/bravo-free", rows)[0], "no_training")
        self.assertEqual(policy.lookup("opencode/alpha-free-v2", rows)[0], "non_private")
        self.assertEqual(policy.lookup("alpha-free", rows)[0], "non_private")

    def test_shipped_table_rows_are_sourced(self):
        for r in policy.load():
            self.assertTrue(r["doc_url"].startswith("https://"), r)
            self.assertLess(len(r["quote"].split()), 50, r)
            if r["tier"] == "non_private" and "ambiguous" in r.get("note", "").lower():
                self.assertTrue(r["note"])

    def test_no_model_in_two_rows(self):
        seen = {}
        for r in policy.load():
            for m in r["model_ids"]:
                self.assertNotIn(m, seen, f"{m} tiered twice")
                seen[m] = r["tier"]
        self.assertGreaterEqual(len(seen), 10)

    def test_ambiguous_rows_are_non_private_with_a_note(self):
        for r in policy.load():
            if "ambiguous" in r.get("note", "").lower():
                self.assertEqual(r["tier"], "non_private", r["model_ids"])

    def test_bad_rows_rejected(self):
        d = tempfile.mkdtemp(prefix="fwtest-")
        self.addCleanup(shutil.rmtree, d)
        p = os.path.join(d, "p.json")
        good = {"provider": "x", "model_ids": ["m"], "tier": "zdr", "doc_url": "https://e.org", "quote": "q",
                "checked_on": "2026-12-10"}
        for bad in ({"doc_url": ""}, {"tier": "private_ok"}, {"quote": "word " * 50}):
            json.dump({"rows": [{**good, **bad}]}, open(p, "w"))
            with self.assertRaises(ValueError):
                policy.load(p)


class TestRanker(unittest.TestCase):
    def setUp(self):
        self.current = fix("current.sample.json")
        self.changes = rank.read_jsonl(os.path.join(FIX, "changes.sample.jsonl"))
        self.probes = rank.read_jsonl(os.path.join(FIX, "probes.sample.jsonl"))
        self.allow = rank.load_allowlist(fix("allowlist.sample.json"))
        self.rows = policy.load(os.path.join(FIX, "policy.sample.json"))

    def scored(self):
        return rank.score_all(self.current, self.changes, self.probes, self.allow, fix("context.sample.json"), self.rows)

    def test_availability_from_changes(self):
        av = rank.availability(self.current, self.changes)
        self.assertEqual(av["opencode/alpha-free"], (7, 7))
        self.assertEqual(av["opencode/charlie-free"], (5, 7))  # added 6 Dec
        self.assertEqual(av["vendor/echo:free"], (2, 7))       # added 9 Dec
        self.assertEqual(av["vendor/foxtrot:free"], (5, 7))    # removed 9 Dec
        self.assertEqual(rank.availability(self.current)["vendor/echo:free"], (1, 1))  # no history: tonight only

    def test_ordering(self):
        s = self.scored()
        self.assertEqual([e["model"] for e in s], ["opencode/alpha-free", "opencode/bravo-free", "opencode/charlie-free",
                                                   "vendor/delta:free", "vendor/echo:free"])
        self.assertEqual([e["rank"] for e in s], [1, 2, 3, 4, 5])
        self.assertAlmostEqual(s[0]["score"], 0.9165, places=3)
        self.assertNotIn("vendor/foxtrot:free", [e["model"] for e in s])  # not listed tonight

    def test_ties_break_on_id_and_are_stable(self):
        cur = {"fetched_at": "2026-12-10T07:00:00+11:00", "sources": {"openrouter_free": ["b/x:free", "a/x:free"]}}
        self.assertEqual([e["model"] for e in rank.score_all(cur)], ["a/x:free", "b/x:free"])
        self.assertEqual(self.scored(), self.scored())

    def test_allowlist_gates_routing(self):
        s = {e["model"]: e for e in self.scored()}
        self.assertTrue(s["opencode/alpha-free"]["routable"])
        self.assertFalse(s["opencode/charlie-free"]["routable"])  # private_ok is not an allow-list
        self.assertFalse(s["vendor/delta:free"]["routable"])

    def test_shortlist_tiers_and_pick_order(self):
        sl = rank.shortlist(self.scored(), top=5)
        self.assertEqual([e["model"] for e in sl["tiers"]["zdr"]["top"]], ["opencode/alpha-free"])
        self.assertEqual([e["model"] for e in sl["tiers"]["no_training"]["top"]], ["opencode/bravo-free"])
        self.assertEqual(len(sl["tiers"]["non_private"]["top"]), 3)
        self.assertEqual(sl["tiers"]["non_private"]["pick_order"], [])  # nothing routable there
        entries = [{"model": "or/a", "provider": "openrouter", "routable": True},
                   {"model": "groq/b", "provider": "groq", "routable": True},
                   {"model": "oc/c", "provider": "opencode", "routable": True},
                   {"model": "oc/d", "provider": "opencode", "routable": False}]
        self.assertEqual(rank.pick_order(entries), ["oc/c", "groq/b", "or/a"])

    def test_cli_writes_json_and_markdown(self):
        d = tempfile.mkdtemp(prefix="fwtest-")
        self.addCleanup(shutil.rmtree, d)
        rank.main(["--current", os.path.join(FIX, "current.sample.json"), "--changes", os.path.join(FIX, "changes.sample.jsonl"),
                   "--probes", os.path.join(FIX, "probes.sample.jsonl"), "--allowlist", os.path.join(FIX, "allowlist.sample.json"),
                   "--policy", os.path.join(FIX, "policy.sample.json"), "--out-dir", d])
        sl = json.load(open(os.path.join(d, "shortlist.json")))
        self.assertEqual(sl["tiers"]["zdr"]["top"][0]["model"], "opencode/alpha-free")
        self.assertIn("| opencode/alpha-free |", open(os.path.join(d, "shortlist.md")).read())


class TestCheckPolicy(unittest.TestCase):
    def test_quote_must_be_on_a_200_page(self):
        from freeway import check_policy
        rows = policy.load(os.path.join(FIX, "policy.sample.json"))
        pages = {"https://example.org/privacy": (200, "<p>Zero   retention,\nno training.</p><p>Other text.</p>")}
        res = check_policy.check(rows, fetcher=lambda u: pages.get(u, (404, "")))
        self.assertEqual([r["quote_found"] for r in res], [True, False])  # whitespace collapsed; 2nd quote absent
        res = check_policy.check(rows, fetcher=lambda u: (404, "Zero retention, no training. Not used for training."))
        self.assertFalse(any(r["quote_found"] for r in res))


class TestProbe(unittest.TestCase):
    SECRET = "RAW-MODEL-REPLY-SENTINEL 4242"

    def test_check_is_regex_on_fixed_answer(self):
        self.assertTrue(probe.check("42"))
        self.assertTrue(probe.check(" 42.\n"))
        self.assertFalse(probe.check("17 + 25 = 42"))
        self.assertFalse(probe.check("43"))
        self.assertFalse(probe.check(None))

    def test_no_raw_output_in_records_or_files(self):
        runners = {"opencode": lambda m, t: (self.SECRET if m.endswith("alpha-free") else "42", None)}
        cands = rank.load_candidates(fix("current.sample.json"))
        run = probe.probe_all(cands, runners=runners, now="2026-12-10T07:30:00+11:00")
        for r in run["results"]:
            self.assertEqual(tuple(r), probe.RECORD_KEYS)
            self.assertNotIsInstance(r["latency_s"], str)
        self.assertNotIn("RAW-MODEL-REPLY", json.dumps(run))
        res = {r["model"]: r for r in run["results"]}
        self.assertFalse(res["opencode/alpha-free"]["ok"])  # failed the check, text still dropped
        self.assertTrue(res["opencode/bravo-free"]["ok"])
        self.assertEqual(res["vendor/delta:free"]["error"], "not_probed")
        self.assertFalse(res["vendor/delta:free"]["ran"])

    def test_cli_files_hold_scores_only(self):
        d = tempfile.mkdtemp(prefix="fwtest-")
        self.addCleanup(shutil.rmtree, d)
        orig = dict(probe.RUNNERS)
        probe.RUNNERS["opencode"] = lambda m, t: (self.SECRET, "some provider said: " + self.SECRET)
        self.addCleanup(lambda: (probe.RUNNERS.clear(), probe.RUNNERS.update(orig)))
        out, hist = os.path.join(d, "p.json"), os.path.join(d, "h.jsonl")
        probe.main(["--current", os.path.join(FIX, "current.sample.json"), "--out", out, "--history", hist])
        for p in (out, hist):
            text = open(p).read()
            self.assertNotIn("SENTINEL", text)
            self.assertNotIn("provider said", text)
        self.assertEqual({r["error"] for r in json.load(open(out))["results"] if r["ran"]}, {"provider_error"})


if __name__ == "__main__":
    unittest.main()
