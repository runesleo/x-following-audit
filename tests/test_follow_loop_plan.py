import datetime as dt
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
import follow_loop_plan as flp  # noqa: E402

TODAY = dt.date(2026, 2, 5)


def acc(h, **kw):
    return {"handle": h, "last_post_days": 1, "verdict": "keep", "confidence": "high", "contribution": 0, **kw}


class Unfollow(unittest.TestCase):
    def plan(self, following, actions=()):
        return [x["handle"] for x in flp.build({}, following, [], list(actions), TODAY)["unfollow"]]

    def test_rules(self):
        self.assertEqual(self.plan([acc("old", last_post_days=90), acc("off", verdict="offtopic"),
                                    acc("unsure", verdict="offtopic", confidence="medium"),
                                    acc("twice", verdict="spam", confidence="medium", prev_verdict="spam"),
                                    acc("relay_ok", verdict="relay", contribution=2), acc("relay", verdict="relay"),
                                    acc("noisy", noise_days=3), acc("fine")]),
                         ["old", "off", "twice", "relay", "noisy"])

    def test_protected_never(self):
        self.assertEqual(self.plan([acc("boss", last_post_days=999, protected=True)]), [])

    def test_probation_window(self):
        f = lambda days, src="proven": {"at": (TODAY - dt.timedelta(days=days)).isoformat(), "handle": "n",
                                        "action": "follow", "ok": True, "source": src}
        self.assertEqual(self.plan([acc("n")], [f(35)]), ["n"])
        self.assertEqual(self.plan([acc("n")], [f(10)]), [])
        self.assertEqual(self.plan([acc("n")], [f(35, "official")]), [])
        self.assertEqual(self.plan([acc("n", contribution=1)], [f(35)]), [])


class Follow(unittest.TestCase):
    def test_priority_dedup_caps(self):
        cands = [{"handle": "q", "source": "quoted"}, {"handle": "o", "source": "official"},
                 {"handle": "p", "source": "project"}, {"handle": "have", "source": "project"},
                 {"handle": "o", "source": "proven"}, {"handle": "x", "source": "unknown"}]
        plan = flp.build({"following_cap": 10}, [acc("have")], cands, [], TODAY)
        self.assertEqual([x["handle"] for x in plan["follow"]], ["p", "o", "q"])
        plan = flp.build({"following_cap": 2}, [acc("have")], cands, [], TODAY)
        self.assertEqual([x["handle"] for x in plan["follow"]], ["p"])
        used = [{"at": TODAY.isoformat(), "handle": "z", "action": "follow", "ok": True}] * 4
        plan = flp.build({"following_cap": 10}, [acc("have")], cands, used, TODAY)
        self.assertEqual([x["handle"] for x in plan["follow"]], ["p"])


class Cli(unittest.TestCase):
    def test_samples_json_is_clean(self):
        s = ROOT / "samples/loop"
        out = subprocess.run([sys.executable, str(ROOT / "scripts/follow_loop_plan.py"), "--config", str(s / "config.sample.json"),
                              "--following", str(s / "following.sample.json"), "--candidates", str(s / "candidates.sample.json"),
                              "--actions", str(s / "actions.sample.jsonl"), "--today", "2026-02-05"],
                             capture_output=True, text=True, check=True).stdout
        plan = json.loads(out)
        self.assertEqual(len(plan["unfollow"]), 4)
        self.assertEqual(plan["follow"][0]["handle"], "project_offic")


def action(handle, kind="follow", at="2026-01-01", ok=True):
    return {"handle": handle, "action": kind, "at": at, "source": "proven", "ok": ok}


class PlannerSafety(unittest.TestCase):
    def test_handles(self):
        for invalid in (None, 123, True, [], {}, "@", "a b", "a-b", "a" * 16):
            self.assertEqual(flp.normalize_handle(invalid), "")
        self.assertEqual(flp.normalize_handle("  @Alice_1\t"), "Alice_1")
        candidates = [{"handle": h, "source": "official"} for h in ("alice", " @Bob ", "BOB")]
        plan = flp.build({}, [acc(" @Alice ", last_post_days=90)], candidates, [], TODAY)
        self.assertEqual([x["handle"] for x in plan["unfollow"]], ["Alice"])
        self.assertEqual([x["handle"] for x in plan["follow"]], ["Bob"])

    def test_protection_and_duplicates_before_cap(self):
        rows = [acc("boss", verdict="spam"), acc(" @BOSS ", protected=1),
                acc("Boss", protected=False, verdict="spam"), acc("a"), acc("@A", verdict="spam"),
                acc("a", last_post_days=90), acc("b", verdict="spam")]
        plan = flp.build({"unfollow_daily": 2}, rows, [], [], TODAY)
        self.assertEqual([x["handle"] for x in plan["unfollow"]], ["A", "b"])

    def test_probation_action_order(self):
        follow = action(" @ALIce ", at="2026-01-01T11:00:00Z")
        older = action("alice", "unfollow", "2026-01-01T12:00:00+02:00")
        newer = action("@alice", "unfollow", "2026-01-01T12:00:00")
        tied = action("Alice", "unfollow", follow["at"])
        bad = action("alice", "unfollow", "bad")
        for records, expected in [
            ([follow, action("alice", "unfollow", "2026-01-02", False)], True),
            ([follow, action("alice", "unfollow", "2026-01-02", 1)], True),
            ([follow, older], True), ([newer, follow], False),
            ([action("alice", "unfollow", "2026-01-02"), follow], False),
            ([follow, tied], False), ([tied, follow], True),
            ([follow, bad], True), ([bad, follow], True), ([action("alice", at=None)], False),
            ([newer, action("alice", at="bad"), follow], False),
        ]:
            with self.subTest(records=records):
                plan = flp.build({}, [acc("Alice")], [], records, TODAY)
                self.assertEqual(bool(plan["unfollow"]), expected)

    def test_iso_action_times(self):
        for at, micros in [("2026-01-01T12:00:00.1Z", 100000), ("2026-01-01T12:00:00.12z", 120000),
                           ("2026-01-01T12:00:00.1234567+00:00", 123456), ("20260101T120000Z", 0)]:
            with self.subTest(at=at):
                self.assertEqual(flp.action_time(at), dt.datetime(2026, 1, 1, 12, microsecond=micros,
                                                                  tzinfo=dt.timezone.utc))
                plan = flp.build({}, [acc("x")], [], [action("x", at=at)], TODAY)
                self.assertIn("35 days", plan["unfollow"][0]["reason"])
        self.assertEqual(flp.action_time("2026-01-01"), dt.datetime(2026, 1, 1, tzinfo=dt.timezone.utc))

    def test_daily_quota_uses_parsed_date(self):
        for kind in ("follow", "unfollow"):
            for at, used in [("2026-02-05bad", 0), ("20260205T120000Z", 1), ("20260205", 1),
                             ("2026-02-05T00:00:00.1Z", 1), ("2026-02-05T00:00:00.1234567+02:00", 1)]:
                with self.subTest(kind=kind, at=at):
                    self.assertEqual(flp.completed_today([action("x", kind, at)], kind, TODAY), used)

    def test_capacity_counts_distinct_valid_handles(self):
        rows = [acc("Alice"), acc(" @ALICE "), acc("bad-name"), acc(None)]
        candidates = [{"handle": h, "source": "project"} for h in ("alice", "bob", "cat")]
        plan = flp.build({"following_cap": 2}, rows, candidates, [], TODAY)
        self.assertEqual(plan["following"], 1)
        self.assertEqual([x["handle"] for x in plan["follow"]], ["bob"])

    def test_daily_limits(self):
        rows = [acc(h, verdict="spam") for h in "abc"]
        candidates = [{"handle": h, "source": "project"} for h in "def"]
        records = [action(" @Z ", kind, at, ok) for kind in ("follow", "unfollow")
                   for at, ok in (("2026-02-05T12:00:00Z", True), ("2026-02-04", True),
                                  ("2026-02-05", False), ("2026-02-05", "true"), (None, True))]
        for limit, expected in ((2, 1), (1, 0), (0, 0), (-1, 0)):
            plan = flp.build({"follow_daily": 2, "unfollow_daily": limit}, rows, candidates, records, TODAY)
            self.assertEqual(len(plan["unfollow"]), expected)
            self.assertEqual(len(plan["follow"]), 1)
        self.assertEqual(flp.unfollow_plan(rows, [], dict(flp.DEFAULTS, unfollow_daily=-1), TODAY), [])

    def test_non_dicts_and_invalid_fields(self):
        junk = [None, 0, False, "oops", []]
        rows = [acc(None), acc(42), acc("A")]
        candidates = [{"handle": None, "source": "project"}, {"handle": "bad", "source": []},
                      {"handle": "B", "source": "official"}]
        records = [action(None), action({}), action("@a")]
        clean = flp.build({"following_cap": 3}, rows, candidates, records, TODAY)
        self.assertEqual(flp.build({"following_cap": 3}, junk + rows, junk + candidates, junk + records, TODAY), clean)
        self.assertEqual(clean["unfollow"][0]["handle"], "A")
        self.assertEqual(clean["follow"][0]["handle"], "B")

    def test_account_numbers(self):
        retained = acc("useful", verdict="relay", contribution="1_000")
        self.assertEqual(flp.build({}, [retained], [], [], TODAY)["unfollow"], [])
        self.assertEqual(flp.number("1_000.5"), 1000.5)
        for bad in (True, False, None, [], {}, "oops", "NaN", "inf", float("inf"), float("nan")):
            with self.subTest(bad=bad):
                rows = [acc("x", last_post_days=bad, noise_days=bad),
                        acc("y", verdict="relay", contribution=bad)]
                plan = flp.build({"inactive_days": 0, "noise_days": 1}, rows, [], [], TODAY)
                self.assertEqual([x["handle"] for x in plan["unfollow"]], ["y"])
        rows = [acc("a", last_post_days="90"), acc("b", noise_days="3.5"),
                acc("c", contribution="1", verdict="relay"), acc("d", contribution=0.5, noise_days=4)]
        cfg = {"inactive_days": "60", "noise_days": 3.5, "unfollow_daily": "2",
               "following_cap": 10.0, "follow_daily": "1", "probation_days": ["30", "45"]}
        self.assertEqual([x["handle"] for x in flp.build(cfg, rows, [], [], TODAY)["unfollow"]], ["a", "b"])

    def test_invalid_config(self):
        for key in ("inactive_days", "noise_days", "follow_daily", "unfollow_daily", "following_cap"):
            for bad in (None, True, "bad", float("inf"), [], {}):
                with self.subTest(key=key, bad=bad), self.assertRaisesRegex(ValueError, key):
                    flp.build({key: bad}, [], [], [], TODAY)
        for window in (None, "12", [1], [1, 2, 3], [2, 1], [False, 3], [0, "x"]):
            with self.assertRaisesRegex(ValueError, "probation_days"):
                flp.build({"probation_days": window}, [], [], [], TODAY)
        with self.assertRaisesRegex(ValueError, "follow_daily"):
            flp.build({"follow_daily": 1.5}, [], [], [], TODAY)


class CliSafety(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "input.json"
        self.following = Path(directory.name) / "following.json"
        self.following.write_text("[]", encoding="utf-8")

    def invoke(self, *args):
        return subprocess.run([sys.executable, str(ROOT / "scripts/follow_loop_plan.py"),
                               "--following", str(self.following), *args], capture_output=True, text=True)

    def test_reader_defaults(self):
        for path in (None, ""):
            self.assertEqual(flp.read_json(path, []), [])
            self.assertEqual(flp.read_jsonl(path), [])
        self.path.write_text('{"a": 1}', encoding="utf-8")
        self.assertEqual(flp.read_json(self.path, None), {"a": 1})

    def test_first_run_actions(self):
        result = self.invoke("--actions", str(self.path))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["following"], 0)
        self.assertFalse(self.path.exists())
        result = self.invoke("--actions", str(self.path.parent))
        self.assertEqual(result.returncode, 2)
        self.assertNotIn("Traceback", result.stderr)

    def test_json_reasons(self):
        candidates = [{"handle": h, "source": "project", "why": why}
                      for h, why in zip("abcde", [float("inf"), float("-inf"), float("nan"), None, 42])]
        self.path.write_text(json.dumps(candidates), encoding="utf-8")
        result = self.invoke("--candidates", str(self.path))
        self.assertEqual(result.returncode, 0, result.stderr)
        plan = json.loads(result.stdout, parse_constant=self.fail)
        self.assertEqual([x["why"] for x in plan["follow"]], ["", "", "", "", "42"])

    def test_cli_errors(self):
        for flag, content, message in [
            ("--today", "2026-02-30", "error"),
            ("--following", None, "input.json"), ("--config", None, "input.json"),
            ("--candidates", None, "input.json"),
            ("--following", "[", "input.json"), ("--following", "{}", "array"),
            ("--candidates", "null", "array"), ("--config", "[]", "object"),
            ("--config", '{"probation_days":[45,30]}', "probation_days"),
            ("--config", '{"inactive_days":"oops"}', "inactive_days"),
        ]:
            with self.subTest(flag=flag, content=content):
                path = self.path if content is not None else self.path.with_name("missing-input.json")
                if flag != "--today" and content is not None:
                    path.write_text(content, encoding="utf-8")
                result = self.invoke(flag, content if flag == "--today" else str(path))
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertEqual(result.stdout, "")
                self.assertEqual(len(result.stderr.splitlines()), 1)
                self.assertIn(message, result.stderr)
                self.assertNotIn("Traceback", result.stderr)

    def test_markdown_and_jsonl(self):
        why = "first  part \r\n- second\t\vthird\u2028end"
        self.path.write_text(json.dumps([{"handle": "@a", "source": "project", "why": why}]), encoding="utf-8")
        log = self.path.with_suffix(".jsonl")
        log.write_text('null\n42\n[]\n"str"\nbad\n' + json.dumps(action("@B")), encoding="utf-8")
        self.following.write_text('[{"handle":"b"}]', encoding="utf-8")
        args = ("--today", TODAY.isoformat(), "--candidates", str(self.path), "--actions", str(log))
        result = self.invoke(*args, "--format", "md")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("- @b: followed 35 days ago", result.stdout)
        self.assertIn("- @a [project] first  part - second third end\n", result.stdout)
        self.assertEqual(json.loads(self.invoke(*args).stdout)["follow"][0]["why"], why)


if __name__ == "__main__":
    unittest.main()
