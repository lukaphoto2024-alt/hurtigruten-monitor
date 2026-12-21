"""Virtual clock and isolated functions: no transports, order files or live configuration."""
import ast
import datetime as dt
import json
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

from rounds import (confirm_roster, deliver_pending, destinations, plan, prune_pending,
                    record_submission, RosterUnavailable, summary, timing_lines, track_round)
from safety import complete


def isolated_functions(names, env):
    source = Path(__file__).resolve().parents[1] / "monitor.py"
    funcs = [node for node in ast.parse(source.read_text(encoding="utf-8")).body
             if isinstance(node, ast.FunctionDef) and node.name in names]
    assert len(funcs) == len(names)
    exec(compile(ast.Module(body=funcs, type_ignores=[]), "isolated-priority", "exec"), env)
    return env


class MessageTests(unittest.TestCase):
    def setUp(self):
        env = isolated_functions({"alarm_text", "_md"}, {
            "OP_SHORT": {"hurtigruten": "Operator A", "havila": "Operator B"}})
        self.message = env["alarm_text"]
        self.hit = dict(op="havila", route="A-B", date="2031-03-08", time="13:15", ship="F", price=450)

    def test_no_cross_sailing_price(self):
        for field, other in (("op", "hurtigruten"), ("date", "2031-03-09"), ("route", "A-C"),
                             ("time", "13:16"), ("ship", "Other")):
            with self.subTest(field=field):
                title, body = self.message({}, [self.hit, {**self.hit, field: other, "price": 123}])
                self.assertIn("Operator B", title)
                self.assertIn("13:15", title)
                self.assertIn("450 NOK", body)
                self.assertNotIn("123 NOK", body)
                self.assertNotIn("http", body)
                self.assertNotIn("🚨", title)

    def test_lowest_within_same_sailing(self):
        _, body = self.message({}, [self.hit, dict(self.hit, price=390)])
        self.assertIn("390 NOK", body)

    def test_missing_price_not_borrowed(self):
        _, body = self.message({}, [dict(self.hit, price=None), dict(self.hit, route="C-D")])
        self.assertIn("价格以官网为准", body)
        self.assertNotIn("NOK", body)


class PriorityTests(unittest.TestCase):
    def setUp(self):
        self.state = {"customers": {}}
        self.events = []
        self.now = 0
        self.fail = set()
        self.offers = {"A": [{"route": "one", "price": 10}], "B": [{"route": "two", "price": 20}]}
        self.rows = [{"id": cid, "operators": ["op"], "notify": {"email": [cid + "@example.invalid"]}}
                     for cid in ("A", "B")]

        def send(cid, channel, leg, route):
            self.assertEqual(channel, {"email": [cid + "@example.invalid"]})
            self.assertEqual(route, self.offers[cid][0]["route"])
            self.events.append((cid, leg, self.now))
            self.now += 1 if leg == "short" else 20
            return (cid, leg) not in self.fail, []

        def routine(row, *args, daily):
            self.events.append((row["id"], "routine", self.now))
            self.now += 30

        self.env = isolated_functions({"check"}, {
            "dt": dt, "BEIJING": dt.timezone.utc, "time": SimpleNamespace(monotonic=lambda: self.now),
            "oslo_today": lambda: dt.date(2031, 1, 1), "load_state": lambda: self.state,
            "save_state": Mock(), "log": Mock(), "prune_pending": prune_pending,
            "is_active": lambda c, day: not c.get("paused"), "RunHealth": Mock,
            "CHECK_INTERVAL_MIN": 5, "FAIL_ALERT_AFTER": 3, "FAIL_ALERT_EVERY": 18,
            "record_round": lambda *args: False, "OPERATORS": {"op": "Example"},
            "Fetcher": lambda: Mock(requests_made=1), "fetch_all": lambda *args: {},
            "confirm_roster": confirm_roster, "_fetch_main_roster": lambda: "fixed",
            "end_notices": Mock(), "track_round": track_round, "daily_report": Mock(return_value=False),
            "hits_for": lambda row, voyages: self.offers[row["id"]], "hit_key": lambda h: h["route"],
            "_key_op": lambda key: "op", "complete": complete, "plan": plan,
            "destinations": destinations, "deliver_pending": deliver_pending,
            "alarm_text": lambda c, offers: ("short", offers[0]["route"]),
            "alert_text": lambda c, offers: ("detail", offers[0]["route"]),
            "notify": send, "record_submission": record_submission, "customer_notices": routine,
            "service_alert": Mock(return_value=(True, []))})

    def test_short_before_any_details_or_reports(self):
        self.assertTrue(self.env["check"](self.rows, "fixed"))
        self.assertEqual(self.events[:4], [("A", "short", 0), ("B", "short", 1),
                                          ("A", "detail", 2), ("B", "detail", 22)])
        self.assertTrue(all(event[1] == "routine" for event in self.events[4:]))
        timings = self.state["period"]["mail_timing"]
        self.assertEqual(timings["short"]["max_ms"], 2000)
        self.assertEqual(timings["detail"]["accepted"], 2)
        self.assertNotIn("example.invalid", json.dumps(timings))

    def test_failure_isolated_and_retry_only_missing_parts(self):
        self.fail = {("A", "short"), ("B", "detail")}
        self.env["check"](self.rows, "fixed")
        self.env["service_alert"].assert_called_once()
        self.events.clear()
        self.fail.clear()
        self.env["check"](self.rows, "fixed")
        self.assertEqual([e[:2] for e in self.events if e[1] != "routine"], [("A", "short"), ("B", "detail")])
        stats = self.state["period"]
        self.assertEqual((stats["alerts"], stats["retries"], stats["mail_errors"]), (2, 2, 2))
        self.assertEqual(stats["mail_timing"]["short"]["failed"], 1)
        self.assertEqual(stats["mail_timing"]["detail"]["failed"], 1)

    def test_changed_roster_suppresses_all_messages(self):
        with self.assertRaises(RosterUnavailable):
            self.env["check"](self.rows, "obsolete")
        self.assertFalse(self.events)
        self.env["end_notices"].assert_not_called()

    def test_sold_out_cancels_retry(self):
        self.fail = {("B", "detail")}
        self.env["check"](self.rows, "fixed")
        self.offers["B"] = []
        self.events.clear()
        self.env["check"](self.rows, "fixed")
        self.assertFalse([e for e in self.events if e[1] != "routine"])

    def test_no_timing_for_non_email(self):
        self.rows[0]["notify"] = {"pushplus": "fixture"}
        self.env["notify"] = Mock(return_value=(True, []))
        self.env["check"](self.rows[:1], "fixed")
        self.assertNotIn("mail_timing", self.state["period"])

    def test_report_samples_and_unknown(self):
        self.assertEqual(timing_lines({}), [])
        stats = {}
        record_submission(stats, "detail", False, 10)
        record_submission(stats, "short", True, 1.2)
        record_submission(stats, "short", True, 2.8)
        lines, _ = summary(stats, 0, 15)
        text = "\n".join(lines)
        self.assertIn("平均 2.0 秒，最慢 2.8 秒", text)
        self.assertIn("失败 1 次；暂无成功样本", text)
        self.assertIn("不代表收件或购票", text)
