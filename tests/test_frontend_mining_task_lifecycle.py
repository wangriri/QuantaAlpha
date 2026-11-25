"""Stopped mining runs can be ended without deleting their artifacts."""

import asyncio
import importlib.util
from pathlib import Path
import unittest
from unittest.mock import patch


def load_app():
    path = Path(__file__).resolve().parents[1] / "frontend-v2/backend/app.py"
    spec = importlib.util.spec_from_file_location("mining_lifecycle_backend", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class MiningTaskLifecycleTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.backend = load_app()

    def setUp(self):
        self.original_tasks = self.backend.tasks
        self.backend.tasks = {}

    def tearDown(self):
        self.backend.tasks = self.original_tasks

    def test_end_hides_stopped_task_and_disables_resume(self):
        task_id = "stopped-task"
        self.backend.tasks[task_id] = {
            "taskId": task_id,
            "status": "cancelled",
            "createdAt": "2026-11-20T10:00:00",
            "updatedAt": "2026-11-20T10:00:00",
            "sessionPath": "/tmp/preserved-session",
        }
        with patch.object(self.backend, "_persist_mining_tasks"):
            result = asyncio.run(self.backend.end_mining(task_id))
        self.assertTrue(result.success)
        self.assertTrue(self.backend.tasks[task_id]["dismissed"])
        self.assertEqual(self.backend.tasks[task_id]["sessionPath"], "/tmp/preserved-session")
        listed = asyncio.run(self.backend.list_tasks())
        self.assertEqual(listed.data["tasks"], [])
        with self.assertRaises(self.backend.HTTPException) as error:
            asyncio.run(self.backend.resume_mining(task_id))
        self.assertEqual(error.exception.status_code, 409)

    def test_running_task_must_be_stopped_before_ending(self):
        task_id = "running-task"
        self.backend.tasks[task_id] = {
            "taskId": task_id,
            "status": "running",
            "createdAt": "2026-11-20T10:00:00",
        }
        with self.assertRaises(self.backend.HTTPException) as error:
            asyncio.run(self.backend.end_mining(task_id))
        self.assertEqual(error.exception.status_code, 409)

    def test_minute_checkpoint_progress_lines_are_parsed(self):
        self.assertEqual(
            self.backend._parse_minute_stock_progress(
                "Minute stock checkpoint: resumed 71, pending 5237, total 5308; path=/tmp/x"
            ),
            (71, 5308),
        )
        self.assertEqual(
            self.backend._parse_minute_stock_progress(
                "Minute stock checkpoint progress: 121/5308 stocks"
            ),
            (121, 5308),
        )
        self.assertIsNone(self.backend._parse_minute_stock_progress("ordinary log line"))

    def test_eta_format_is_readable(self):
        self.assertEqual(self.backend._format_eta(1800), "30分钟")
        self.assertEqual(self.backend._format_eta(5400), "1.5小时")


if __name__ == "__main__":
    unittest.main()
