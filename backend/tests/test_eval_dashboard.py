import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

import eval_dashboard as dashboard


class DashboardTests(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(dashboard.app)
        self.addCleanup(self.client.close)
        self.headers = {"origin": "http://testserver", "x-eval": "start"}
        self.options = {"scope": "one", "mode": "local"}

    def test_assets(self):
        for path in ("/", "/dashboard.js", "/style.css"):
            self.assertEqual(self.client.get(path).status_code, 200)
        self.assertEqual(self.client.get("/.env").status_code, 404)

    def test_refresh_and_invalid_directory(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(dashboard, "RUNS", Path(tmp)):
            self.assertEqual(self.client.get("/api/runs").json()["items"], [])
            folder = Path(tmp) / "unfinished"
            folder.mkdir()
            (folder / "summary.json").write_text("{")
            self.assertEqual(self.client.get("/api/runs").json()["skipped"], 1)
            self.assertEqual(self.client.get("/api/runs/unfinished").status_code, 404)

    def test_launch_guards(self):
        post = self.client.post
        self.assertEqual(post("/api/jobs", json=self.options).status_code, 403)
        for extra in ({"mode": "other"}, {"exp": "../data"}, {"scope": "--live"}):
            response = post("/api/jobs", headers=self.headers, json=self.options | extra)
            self.assertEqual(response.status_code, 422)
        with patch.object(dashboard, "job", {"status": "running"}):
            self.assertEqual(post("/api/jobs", headers=self.headers, json=self.options).status_code, 409)

    def test_local_history_matches_source(self):
        items = self.client.get("/api/runs").json()["items"]
        if not items:
            self.skipTest("No local evaluation history")
        for item in items:
            name = item["id"]
            with self.subTest(name=name):
                path = dashboard.RUNS / name
                report = self.client.get("/api/runs/" + name).json()
                self.assertEqual(report["summary"], json.loads((path / "summary.json").read_text()))
                self.assertEqual(len(report["rows"]), len(report["ids"]))
                self.assertEqual(self.client.get("/api/runs/" + name + "?cases=false").json()["rows"], [])
                if (path / "scored.jsonl").exists() and not report["warnings"]:
                    by_id = {r["id"]: r for r in report["rows"]}
                    for line in (path / "scored.jsonl").read_text().splitlines():
                        row = json.loads(line)
                        self.assertEqual(row, {k: by_id[row["id"]][k] for k in row})

    def test_dynamic_document_selection(self):
        original = dashboard.ROOT / "data/商场设备10类_评测集_100条_5311.json"
        if not original.exists():
            self.skipTest("Local golden set unavailable")
        rows = dashboard.load_dataset(original)
        labels = dashboard.document_labels(original, rows)
        self.assertEqual(labels["CASE-010"], labels["CASE-001"])
        source = {row["id"]: row for row in rows}
        with tempfile.TemporaryDirectory() as tmp, patch.object(dashboard, "ROOT", Path(tmp)):
            path = Path(tmp) / "data/subset.jsonl"
            path.parent.mkdir()
            self.assertEqual(dashboard.catalog(), [])
            subset = [source[key] for key in ("CASE-001", "CASE-011", "CASE-002", "CASE-010")]
            subset[-1] = dict(subset[-1], target_doc=labels["CASE-001"])
            path.write_text("\n".join(map(json.dumps, subset)))
            item, = self.client.get("/api/datasets").json()
            self.assertEqual(item["documents"], {labels["CASE-001"]: 3, labels["CASE-011"]: 1})
            options = dashboard.Options(scope="document", mode="local", dataset=item["name"],
                                        document=labels["CASE-001"])
            self.assertEqual(dashboard.selection(options),
                             ["--dataset", str(path), "--ids", "CASE-001", "CASE-002", "CASE-010"])
            with path.open("a") as out:
                out.write("\n" + json.dumps(subset[0]))
            self.assertEqual(dashboard.catalog(), [])
