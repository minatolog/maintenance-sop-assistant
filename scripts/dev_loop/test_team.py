import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx

import team
from dispatch import dispatch
from meter import build
from test_meter import ev, tc


class TeamTest(unittest.TestCase):
    def setUp(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.root = Path(tmp)
        self.enterContext(patch.object(team, "RUNS", self.root))
        self.enterContext(
            patch.dict(
                os.environ, CODEX_HOME=tmp, DEEPSEEK_API_KEY="sk-example-training-key"
            )
        )
        self.folder = self.root / "turn"
        self.folder.mkdir()
        (self.folder / "task.md").write_text("local-only-plan")
        self.log = self.root / "sessions/rollout-now-thread.jsonl"
        self.log.parent.mkdir()
        self.event = dict(turn_id="turn", session_id="thread")
        self.begin = ev({"type": "task_started", "turn_id": "turn"})
        self.end = ev({"type": "task_complete", "turn_id": "turn"})
        self.log.write_text(self.begin + "\n" + tc(10, 2, 12, 9) + "\n")

    def test_gate_and_hash(self):
        with self.assertRaises(ValueError):
            team.finish(self.folder, "patch", None, "tests")
        with patch("httpx.post") as post:
            post.return_value = httpx.Response(
                200,
                request=httpx.Request("POST", "https://example.org"),
                json={
                    "choices": [
                        {"finish_reason": "stop", "message": {"content": "candidate"}}
                    ],
                    "usage": {"total_tokens": 41},
                },
            )
            dispatch(self.folder, "sanitized")
            prompt = post.call_args.kwargs["json"]["messages"][-1]["content"]
            self.assertNotIn("local-only-plan", prompt)
            self.assertIn("sanitized", prompt)
            self.assertIn("开发流程主纲领", prompt)
        team.finish(self.folder, "patch", None, "tests")
        proposal = next(self.folder.glob("proposal-*.md"))
        proposal.write_text("tampered")
        with self.assertRaises(ValueError):
            team.finish(self.folder, "patch", None, "tests")

    def test_timeout_and_secrets(self):
        with patch("httpx.post", side_effect=httpx.ReadTimeout("secret")) as post:
            with self.assertRaises(SystemExit):
                dispatch(self.folder, os.environ["DEEPSEEK_API_KEY"])
            post.assert_not_called()
            with self.assertRaises(SystemExit):
                dispatch(self.folder, "sanitized")
        self.assertIsNone(team.receipt(self.folder, self.log)["shares"])
        self.assertFalse(list(self.folder.glob("proposal*")))

    def test_stop_gate_and_final(self):
        with patch.object(team, "schedule") as schedule:
            self.assertEqual(team.stop(self.event)["decision"], "block")
            schedule.assert_not_called()
            team.finish(self.folder, None, "小修改", "test")
            self.assertEqual(
                team.stop(dict(self.event, last_assistant_message="token 占比")), {}
            )
            schedule.assert_called_once()
            self.assertEqual(team.stop(dict(self.event, stop_hook_active=True)), {})
        with self.log.open("a") as f:
            f.write(tc(16, 5, 21, 11) + "\n" + self.end + "\n")
        team.watch(self.folder, self.log, 1)
        text = (self.folder / "usage.md").read_text()
        self.assertIn("final", text)
        self.assertIn("| 21 | 11 | 10 |", text)

    def test_missing_usage_reminder_once_without_dispatch(self):
        (self.folder / "task.md").unlink()
        event = dict(self.event, last_assistant_message="已完成")
        with patch.object(team, "schedule"):
            self.assertEqual(team.stop(event)["decision"], "block")
            self.assertEqual(team.stop(dict(event, stop_hook_active=True)), {})
            self.assertEqual(
                team.stop(dict(event, last_assistant_message="用量未知")), {}
            )

    def test_prior_task_and_reset(self):
        for prefix, events in [
            ([ev({"type": "task_started", "turn_id": "prior"})], [tc(10, 2, 12)]),
            ([tc(12, 3, 15)], [tc(1, 1, 2), tc(100, 10, 110)]),
        ]:
            self.log.write_text("\n".join(prefix + [self.begin] + events + [self.end]))
            self.assertIsNone(build(self.log, "turn", [])["shares"])

    def test_previous_integration_totals(self):
        self.log.write_text(
            "\n".join(
                [
                    tc(17059080, 69268, 17128348, 16632382),
                    self.begin,
                    tc(20694468, 86604, 20781072, 20210208),
                    self.end,
                ]
            )
        )
        calls = [
            dict(id=str(i), kind="product", usage=dict(total_tokens=t))
            for i, t in enumerate((362, 365, 365, 365))
        ]
        r = build(self.log, "turn", calls)
        self.assertEqual(r["codex"]["net"], 74898)
        self.assertEqual(r["product"]["total"], 1457)
        self.assertEqual(r["all_shares"]["deepseek"], 0.04)
        self.assertIsNone(r["all_net_shares"])
        self.assertEqual(r["shares"]["deepseek"], 0)
