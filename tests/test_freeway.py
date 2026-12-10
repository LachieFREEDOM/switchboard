"""freeway/: tiering default, ranker ordering, no raw output in probe files, unknown models are non_private,
per-kind probes and by_kind ranking, router picks (allow-list, probe pass, stale shortlist)."""
import json, os, shutil, sys, tempfile, unittest
ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT_DIR)
from freeway import policy, probe, rank, router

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


ANSWERS = {"add-17-25-v1": "42", "py-len-v1": "7", "passage-count-v1": "31", "json-echo-v1": '{"ok": true, "n": 9}'}


def answer_runner(fail_kind=None, fail_model=None):
    """A 3-argument runner that answers each fixed prompt correctly unless (fail_model, fail_kind) matches."""
    def run(model, timeout, prompt):
        pid = next(k for k, (i, p, _) in probe.PROBES.items() if p == prompt)
        if pid == fail_kind and model == fail_model:
            return "nope", None
        return ANSWERS[probe.PROBES[pid][0]], None
    return run


class TestPerKind(unittest.TestCase):
    def setUp(self):
        self.current = fix("current.sample.json")
        self.cands = rank.load_candidates(self.current)
        self.allow = rank.load_allowlist(fix("allowlist.sample.json"))
        self.rows = policy.load(os.path.join(FIX, "policy.sample.json"))

    def test_every_kind_has_a_fixed_answer_regex(self):
        self.assertEqual(probe.KINDS, ("general", "coding", "research", "file"))
        for k, (pid, prompt, rx) in probe.PROBES.items():
            self.assertTrue(probe.check(ANSWERS[pid], k), k)
            self.assertFalse(probe.check("I think the answer is 12 or 13", k), k)
            self.assertNotIn("/workspace", prompt)  # public text only
        self.assertTrue(probe.check(' ```json\n{"ok": true, "n": 9}\n``` ', "file"))
        self.assertFalse(probe.check('{"ok": false, "n": 9}', "file"))

    def test_probe_all_records_carry_kind_and_two_arg_runners_still_work(self):
        run = probe.probe_all(self.cands, runners={"opencode": answer_runner("coding", "opencode/alpha-free")},
                              kinds=probe.KINDS, now="2026-12-10T07:30:00+11:00")
        recs = {(r["model"], r["kind"]): r for r in run["results"]}
        self.assertEqual(run["prompts"], {k: v[0] for k, v in probe.PROBES.items()})
        for r in run["results"]:
            self.assertEqual(tuple(r), probe.RECORD_KEYS)
        self.assertFalse(recs[("opencode/alpha-free", "coding")]["ok"])
        self.assertTrue(recs[("opencode/alpha-free", "general")]["ok"])
        self.assertTrue(recs[("opencode/bravo-free", "file")]["ok"])
        self.assertEqual(recs[("vendor/delta:free", "research")]["error"], "not_probed")
        legacy = probe.probe_all(self.cands, runners={"opencode": lambda m, t: ("42", None)}, now="2026-12-10T07:30:00+11:00")
        self.assertEqual({r["kind"] for r in legacy["results"]}, {"general"})
        self.assertTrue(all(r["ok"] for r in legacy["results"] if r["ran"]))

    def test_by_kind_uses_that_kinds_probes_and_is_deterministic(self):
        run = probe.probe_all(self.cands, runners={"opencode": answer_runner("coding", "opencode/alpha-free")},
                              kinds=probe.KINDS, now="2026-12-10T07:30:00+11:00")
        v1 = {"run_at": "2026-12-09T07:30:00+11:00", "results": [  # a v1 record without kind counts as general
            {"model": "opencode/alpha-free", "provider": "opencode", "ran": True, "ok": True, "check": True, "latency_s": 2.0, "error": None}]}
        hist = [v1, run]
        bk = rank.by_kind(self.current, None, hist, self.allow, {}, self.rows)
        self.assertEqual(set(bk), set(rank.KINDS))
        gen = {e["model"]: e for e in bk["general"]["top"]}
        self.assertEqual(gen["opencode/alpha-free"]["probe_pass"], "2/2")
        cod = {e["model"]: e for e in bk["coding"]["top"]}
        self.assertEqual(cod["opencode/alpha-free"]["probe_pass"], "0/1")
        self.assertEqual(cod["opencode/bravo-free"]["probe_pass"], "1/1")
        self.assertEqual(set(bk["general"]["pick_order"]), {"opencode/alpha-free", "opencode/bravo-free"})
        order = bk["coding"]["pick_order"]
        self.assertLess(order.index("opencode/bravo-free"), order.index("opencode/alpha-free"))  # alpha failed the coding probe
        self.assertGreater(gen["opencode/alpha-free"]["score"], cod["opencode/alpha-free"]["score"])
        self.assertTrue(all(p["model"] in self.allow for k in bk for p in bk[k]["picks"]))  # routable only
        self.assertEqual(bk, rank.by_kind(self.current, None, hist, self.allow, {}, self.rows))
        sl = rank.shortlist(rank.score_all(self.current, None, hist, self.allow, {}, self.rows), 5, "2026-12-10T07:00:00+11:00", bk, "2026-12-10T07:40:00+11:00")
        self.assertEqual(sl["by_kind"]["coding"]["pick_order"], bk["coding"]["pick_order"])
        self.assertIn("## kind: coding", rank.to_markdown(sl))

    def test_cli_writes_by_kind(self):
        d = tempfile.mkdtemp(prefix="fwtest-")
        self.addCleanup(shutil.rmtree, d)
        rank.main(["--current", os.path.join(FIX, "current.sample.json"), "--changes", os.path.join(FIX, "changes.sample.jsonl"),
                   "--probes", os.path.join(FIX, "probes.sample.jsonl"), "--allowlist", os.path.join(FIX, "allowlist.sample.json"),
                   "--policy", os.path.join(FIX, "policy.sample.json"), "--out-dir", d])
        sl = json.load(open(os.path.join(d, "shortlist.json")))
        self.assertTrue(sl["ranked_at"])
        self.assertEqual(set(sl["by_kind"]), set(rank.KINDS))
        self.assertEqual(sl["by_kind"]["general"]["pick_order"][0], "opencode/alpha-free")


class TestRouter(unittest.TestCase):
    POL = {"freeway": {"enabled": True, "stale_hours": 36}, "free_models": {"opencode": ["opencode/alpha-free", "opencode/bravo-free"],
                                                                            "groq": ["groq/x"], "private_ok": ["opencode/alpha-free"]}}

    def sl(self, hours=1.0, picks=None):
        import datetime
        stamp = (datetime.datetime.now().astimezone() - datetime.timedelta(hours=hours)).isoformat(timespec="seconds")
        picks = picks if picks is not None else [
            {"model": "opencode/alpha-free", "provider": "opencode", "score": 0.9, "probe_pass": "7/7"},
            {"model": "groq/x", "provider": "groq", "score": 0.8, "probe_pass": "1/7"},
            {"model": "opencode/bravo-free", "provider": "opencode", "score": 0.7, "probe_pass": "0/7"},
            {"model": "opencode/charlie-free", "provider": "opencode", "score": 0.6, "probe_pass": "7/7"}]
        return {"ranked_at": stamp, "by_kind": {k: {"pick_order": [p["model"] for p in picks], "picks": picks} for k in rank.KINDS}}

    def test_picks_respect_allowlist_probe_pass_and_order(self):
        res = router.picks(self.sl(), "coding", self.POL)
        self.assertEqual([(p["backend"], p["model"]) for p in res["picks"]], [("opencode", "opencode/alpha-free"), ("groq", "groq/x")])
        self.assertTrue(any("never passed" in r for r in res["reasons"]))      # bravo: 0/7
        self.assertTrue(any("not allow-listed" in r for r in res["reasons"]))  # charlie
        self.assertEqual(res, router.picks(self.sl(1.0), "coding", self.POL) | {"reasons": res["reasons"]})

    def test_stale_missing_and_unknown_kind(self):
        self.assertEqual(router.picks(self.sl(37), "coding", self.POL)["picks"], [])
        self.assertIn("stale", router.picks(self.sl(37), "coding", self.POL)["reasons"][0])
        self.assertIn("no shortlist", router.picks(None, "coding", self.POL)["reasons"][0])
        self.assertIn("not in policy freeway.kinds", router.picks(self.sl(), "security", self.POL)["reasons"][0])
        self.assertEqual(router.picks(self.sl(), "long_context", self.POL)["kind"], "research")
        self.assertIsNone(router.age_hours({}))

    def test_for_job_stays_out_unless_public_text_and_unpinned(self):
        refuse = lambda job, pol, b: None
        base = {"kind": "coding", "public_text": True}
        with tempfile.TemporaryDirectory() as d:
            os.makedirs(os.path.join(d, "state", "freeway"))
            with open(os.path.join(d, "state", "freeway", "shortlist.json"), "w") as f:
                json.dump(self.sl(), f)
            self.assertIsNone(router.for_job(dict(base, public_text=False), self.POL, d, refuse, {"opencode", "groq"}))
            self.assertIsNone(router.for_job(base, dict(self.POL, freeway={"enabled": False}), d, refuse, {"opencode", "groq"}))
            for pin in ("backend", "model", "agent", "studio", "cmd", "fanout"):
                self.assertIsNone(router.for_job(dict(base, **{pin: "x"}), self.POL, d, refuse, {"opencode", "groq"}), pin)
            res = router.for_job(base, self.POL, d, refuse, {"opencode", "groq"})
            self.assertEqual(res["order"], ["opencode", "groq"])
            self.assertEqual(res["models"], {"opencode": ["opencode/alpha-free"], "groq": ["groq/x"]})
            res = router.for_job(dict(base, secrets={"K": "v"}), self.POL, d, refuse, {"opencode", "groq"})
            self.assertEqual(res["order"], []); self.assertIn("--secrets", res["reasons"][0])
            res = router.for_job(base, self.POL, d, lambda job, pol, b: "private path /x", {"opencode", "groq"})
            self.assertEqual(res["models"], {}); self.assertIn("refused, private path", res["reasons"][0])
            res = router.for_job(base, self.POL, d, refuse, {"opencode"})  # no groq adapter
            self.assertEqual(res["order"], ["opencode"])


if __name__ == "__main__":
    unittest.main()
