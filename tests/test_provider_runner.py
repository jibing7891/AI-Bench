"""任务调度和自动清理使用临时目录与可控时间，不发送真实供应商请求。"""
import json
import os
import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from bench_data import Bench
from provider_runner import (DailyRunStore, ProviderError, ProviderRunner, ProviderStore,
                             ensure_metadata, extract_html, extract_text)

HTML = '<!doctype html><html><head></head><body>test</body></html>'
CONFIG = dict(name="测试", api_url="https://example.invalid/v1/chat/completions",
              api_key="synthetic-value-for-tests", models=["m1", "m2"])


class ProviderTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.when = datetime(2025, 12, 31, 8, 58, tzinfo=timezone.utc)
        (self.root / "测试题.txt").write_text("原始问题", encoding="utf-8")
        self.runner = self.make_runner()
        self.provider = self.runner.providers.save(CONFIG)
        self.task_args = dict(provider_id=self.provider["id"], model="m2", enabled=True)

    def make_runner(self, max_workers=1):
        runner = ProviderRunner(self.root, max_workers=max_workers, clock=lambda: self.when)
        self.addCleanup(runner.close, wait=True)
        return runner

    def wait_for(self, key, status):
        deadline = time.monotonic() + 4
        while True:
            task = next(t for t in self.runner.list_tasks() if t["id"] == key)
            if task["status"] == status:
                return task
            if time.monotonic() >= deadline:
                self.fail(f"Expected {status}, got {task}")
            time.sleep(0.01)

    def test_config_edit_masks_key_preserves_models_and_requires_new_key_for_new_url(self):
        store = ProviderStore(self.root)
        key = self.provider["id"]
        self.assertNotIn(CONFIG["api_key"], json.dumps(store.list_public()))
        if os.name == "nt":
            self.assertNotIn(CONFIG["api_key"], store.path.read_text(encoding="utf-8"))
        store.save(dict(id=key, name="新名称", api_key=""))
        item = store.get(key)
        self.assertEqual((item.name, item.models, item.api_key), ("新名称", ("m1", "m2"), CONFIG["api_key"]))
        with self.assertRaises(ProviderError):
            store.save(dict(id=key, api_url="https://new.example.invalid/v1/responses"))
        for url in ["ftp://example.invalid", "https://example.invalid/?secret=test", "http://example.invalid",
                    "https://account@localhost"]:
            with self.assertRaises(ProviderError):
                store.save(CONFIG | dict(api_url=url))

    def test_preserves_answers_and_never_fills_missing_data(self):
        answers = ('<script id="bench-meta" type="application/json">'
                   '{"model":"wrong","answer_A":"39","answer_B":1,"allocation":[2,3,4]}</script>')
        day = Bench(self.runner.runs.day_root())
        for i, original in enumerate([HTML, HTML.replace("</head>", answers + "</head>")]):
            html = ensure_metadata(extract_html("begin\n" + original + "\nend"), channel="实际", model="m2")
            self.assertNotIn("begin", html)
            (day.entries / f"{i}.html").write_text(html, encoding="utf-8")
        missing, valid = sorted(day.snapshot()["entries"], key=lambda e: e["filename"])
        self.assertFalse(missing["valid"])
        self.assertEqual((missing["answer_A"], missing["answer_B"], missing["allocation"]), (None, None, None))
        self.assertEqual((valid["model"], valid["channel"]), ("m2", "实际"))
        self.assertEqual((valid["answer_A"], valid["answer_B"], valid["allocation"]), ("39", 1, [2, 3, 4]))
        self.assertTrue(valid["valid"])

    def test_each_scheduled_work_keeps_its_actual_completion_time(self):
        forged = ('<script id="bench-meta" type="application/json">'
                  '{"generated_at":"2000-01-01T00:00:00+00:00","generation_seconds":99999}</script>')

        def generate(*args, **kwargs):
            self.when += timedelta(seconds=7, milliseconds=350)
            return HTML.replace("</head>", forged + "</head>")

        day = Bench(self.runner.runs.day_root())
        key = self.runner.save_task(self.task_args | dict(schedule="interval", interval_minutes=1))["id"]
        expected = {}
        with patch("provider_runner.request_model", side_effect=generate):
            for _ in range(2):
                self.when += timedelta(minutes=1)
                self.runner.tick()
                result = self.wait_for(key, "success")
                expected[result["filename"]] = self.when.isoformat(timespec="seconds")

        entries = day.snapshot()["entries"]
        self.assertEqual(len(entries), 2)
        self.assertEqual({item["filename"]: item["generated_at"] for item in entries}, expected)
        for item in entries:
            self.assertIn(type(item["generation_seconds"]), (int, float))
            self.assertGreaterEqual(item["generation_seconds"], 0)
            self.assertNotEqual(item["generation_seconds"], 99999)

    def test_rejects_incomplete_responses(self):
        for response in ({"choices": []}, {"output": [{"type": "reasoning", "content": [{"text": HTML}]}]},
                         {"status": "incomplete", "output_text": HTML}):
            with self.assertRaises(ProviderError):
                extract_text(response, "responses")
        with self.assertRaises(ProviderError):
            extract_html("<html>broken")
        text = extract_text({"choices": [{"message": {"content": [{"text": HTML}]}}]}, "chat")
        self.assertEqual(text, HTML)

    @patch("provider_runner.request_model", return_value=HTML)
    def test_timers_survive_restart_and_execute_latest_problem_once(self, generate):
        daily = self.runner.save_task(self.task_args | dict(schedule="daily", run_at="09:00"))
        interval = self.runner.save_task(self.task_args | dict(schedule="interval", interval_minutes=1,
                                                             prompt="专属问题"))
        self.runner.save_task(self.task_args | dict(schedule="interval", interval_minutes=1, enabled=False))
        self.runner.save_task(self.task_args)
        self.runner.close(wait=True)
        self.runner = self.make_runner()
        self.runner.problems.save("新的问题")
        self.runner.tick()
        generate.assert_not_called()
        self.when += timedelta(minutes=1)
        self.runner.tick()
        first = self.wait_for(interval["id"], "success")
        self.assertEqual(generate.call_args.args[1], "专属问题")
        self.assertEqual(generate.call_args.kwargs["model"], "m2")
        self.when += timedelta(minutes=15)
        self.runner.tick()
        second = self.wait_for(daily["id"], "success")
        third = self.wait_for(interval["id"], "success")
        self.runner.tick()
        self.assertEqual(generate.call_count, 3)
        self.assertNotEqual(first["filename"], third["filename"])
        base = self.runner.runs.day_root()
        self.assertEqual((base / second["prompt_file"]).read_text(encoding="utf-8"), "新的问题")
        self.assertEqual(datetime.fromisoformat(second["next_run_at"]).day, 1)
        self.runner.remove_task(daily["id"])
        self.assertTrue((base / "entries" / second["filename"]).is_file())
        with self.assertRaises(ProviderError):
            self.runner.remove_provider(self.provider["id"])

    def test_provider_delete_restores_tasks_if_provider_write_fails(self):
        task = self.runner.save_task(self.task_args)
        with patch.object(self.runner.providers, "_write", side_effect=OSError("write failed")):
            with self.assertRaises(OSError):
                self.runner.remove_provider(self.provider["id"], related_task_ids=[task["id"]])
        self.assertEqual(self.runner.list_tasks(), [task])
        self.runner.close(wait=True)
        self.runner = self.make_runner()
        self.assertEqual(self.runner.list_tasks(), [task])
        self.assertEqual(self.runner.providers.list_public(), [self.provider])

    def test_cancel_discards_inflight_and_queued_results(self):
        gate = threading.Event()
        started = threading.Event()

        def stall(*args, **kwargs):
            started.set()
            gate.wait(4)
            return HTML

        with patch("provider_runner.request_model", side_effect=stall) as generate:
            first = self.runner.save_task(self.task_args)["id"]
            second = self.runner.save_task(self.task_args)["id"]
            self.runner.run_task(first)
            self.assertTrue(started.wait(3))
            with self.assertRaisesRegex(ProviderError, "运行或排队"):
                self.runner.remove_provider(self.provider["id"], related_task_ids=[first, second])
            self.runner.run_task(second)
            with self.assertRaises(ProviderError):
                self.runner.run_task(first)
            # A running cancellation can immediately promote the next queued task.
            self.assertTrue(self.runner.cancel(second))
            with self.assertRaisesRegex(ProviderError, "运行或排队"):
                self.runner.remove_provider(self.provider["id"], related_task_ids=[first, second])
            self.assertEqual(self.runner.providers.list_public(), [self.provider])
            self.assertTrue(self.runner.cancel(first))
            gate.set()
            self.runner.close(wait=True)
            self.assertEqual(generate.call_count, 1)
            self.assertFalse(list(self.root.rglob("*.html")))

    def test_cancelling_both_workers_frees_slots_before_old_requests_return(self):
        self.runner.close(wait=True)
        self.runner = self.make_runner(max_workers=2)
        keys = [self.runner.save_task(self.task_args | dict(prompt=str(i)))["id"] for i in range(5)]
        started = [threading.Event() for _ in keys]
        late = [threading.Event() for _ in keys]
        release_old = threading.Event()
        retry_started = threading.Event()
        release_retry = threading.Event()

        def generate(config, prompt, *, on_progress, **kwargs):
            i = int(prompt)
            if i == 0 and started[i].is_set():
                on_progress(12)
                retry_started.set()
                release_retry.wait(20)
                return HTML
            started[i].set()
            release_old.wait(20)
            on_progress(999)
            late[i].set()
            return HTML.replace("test", "stale")

        with patch("provider_runner.request_model", side_effect=generate):
            try:
                for key in keys:
                    self.runner.run_task(key)
                for i in (0, 1):
                    self.assertTrue(started[i].wait(2))
                self.assertEqual([t["status"] for t in self.runner.list_tasks()],
                                 ["running", "running", "queued", "queued", "queued"])
                for key in keys[:2]:
                    self.assertTrue(self.runner.cancel(key))
                for i in (2, 3):
                    self.assertTrue(started[i].wait(2), "Old requests still occupy the worker slots")
                self.assertFalse(started[4].is_set())

                # Cancel the remaining queue and both replacements, then retry the first task.
                for key in reversed(keys[2:]):
                    self.assertTrue(self.runner.cancel(key))
                self.runner.run_task(keys[0])
                self.assertTrue(retry_started.wait(2))
                release_old.set()
                for event in late[:4]:
                    self.assertTrue(event.wait(2))
                retry = self.runner.list_tasks()[0]
                self.assertEqual((retry["status"], retry["received_chars"]), ("running", 12))
                release_retry.set()
                done = self.wait_for(keys[0], "success")
            finally:
                release_old.set()
                release_retry.set()
                self.runner.close(wait=True)
        self.assertFalse(started[4].is_set())
        self.assertEqual([t["status"] for t in self.runner.list_tasks()[1:]], ["cancelled"] * 4)
        self.assertEqual(done["received_chars"], 12)
        self.assertEqual([file.name for file in self.root.rglob("*.html")], [done["filename"]])

    def test_daily_cleanup_owns_only_its_marked_directories_on_restart(self):
        runs = self.runner.runs
        work = runs.snapshot("provider", "model", "test")
        runs.publish(work, HTML)
        day = runs.day_root()
        other = runs.root / "2024-12-31"
        other.mkdir()
        unrelated = other / "unrelated.txt"
        unrelated.write_text("untouched")
        hand = Bench(self.root).entries / "manual.html"
        hand.write_text(HTML)
        self.runner.close(wait=True)
        self.when += timedelta(days=1)
        self.runner = self.make_runner()
        self.assertFalse(day.exists())
        self.assertTrue(hand.is_file() and unrelated.is_file())
        with self.assertRaises(ProviderError):
            self.runner.runs.publish(work, HTML)
        self.assertFalse(day.exists())

    def test_midnight_skips_queued_jobs_and_late_results(self):
        gate = threading.Event()
        started = threading.Event()

        def stall(*args, **kwargs):
            started.set()
            gate.wait(4)
            return HTML

        with patch("provider_runner.request_model", side_effect=stall) as generate:
            first = self.runner.save_task(self.task_args)["id"]
            second = self.runner.save_task(self.task_args)["id"]
            self.runner.run_task(first)
            self.assertTrue(started.wait(3))
            self.runner.run_task(second)
            self.when += timedelta(days=1)
            self.runner.runs.cleanup()
            gate.set()
            self.wait_for(first, "failed")
            self.wait_for(second, "failed")
            self.assertEqual(generate.call_count, 1)
            self.assertFalse(list(self.root.rglob("*.html")))

    def test_refuses_unmarked_folder_and_skips_links(self):
        runs = DailyRunStore(self.root, clock=lambda: self.when)
        day = runs.root / self.when.date().isoformat()
        day.mkdir()
        child = day / "manual.html"
        child.write_text(HTML)
        with self.assertRaises(ProviderError):
            runs.day_root()
        self.when += timedelta(days=1)
        owned = runs.day_root()
        (owned / "entries").mkdir()
        linked = owned / "entries" / "link.html"
        linked.write_text(HTML)
        self.when += timedelta(days=1)
        with patch("provider_runner._link", side_effect=lambda path: path == linked):
            runs.cleanup()
        self.assertTrue(linked.is_file())
        self.assertTrue(child.is_file())

    def test_invalid_response_does_not_write_html_or_secret(self):
        key = self.runner.save_task(self.task_args)["id"]
        with patch("provider_runner.request_model", side_effect=RuntimeError(CONFIG["api_key"])):
            self.runner.run_task(key)
            failed = self.wait_for(key, "failed")
        self.assertTrue(failed["last_error"])
        self.assertNotIn(CONFIG["api_key"], (self.root / "tasks.json").read_text(encoding="utf-8"))
        self.assertTrue((self.runner.runs.day_root() / failed["prompt_file"]).exists())
        self.assertFalse(list(self.root.rglob("*.html")))


if __name__ == "__main__":
    unittest.main()
