import sys
import tempfile
import unittest
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

from hermes_codex_learning.config import Settings
from hermes_codex_learning.notification_digest import LAST_REPORT_DATE, write_due
from hermes_codex_learning.store import Store


class NotificationDigestTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        self.settings = Settings(root, root, root, Path(sys.executable), notification_digest_timezone="Asia/Singapore")
        self.store = Store(self.settings.state)
        self.addCleanup(self.store.close)
        self.reports = root / "reports" / "self-evolution"

    def at(self, value):
        return datetime.fromisoformat(value).replace(tzinfo=ZoneInfo("Asia/Singapore")).timestamp()

    def insert(self, when, **event):
        with patch("hermes_codex_learning.store.time.time", return_value=self.at(when)):
            self.store.notice(event)

    def test_scheduled_digest_uses_the_previous_calendar_day_and_can_catch_up(self):
        self.insert("2026-11-28T00:00:00", id="review", kind="review.finished", project="/work/a",
                    run_status="completed", applied_entities=["skill:example"], approval_notice={"id": "approval"},
                    review_summary="Private example review text")
        self.insert("2026-11-28T04:15:00", id="share", kind="publication.applied", name="example")
        self.insert("2026-11-28T07:45:00", id="retry", kind="review.retry_scheduled",
                    retry={"state": "waiting", "root_intent": "test", "next_retry_index": 1})
        self.insert("2026-11-28T23:59:59", id="rollback", kind="update.notice", update_state="rolled_back")
        self.insert("2026-11-29T00:00:00", id="next-review", kind="review.finished", run_status="completed")

        write_due(self.settings, self.store, now=self.at("2026-11-29T09:29:59"))
        self.assertFalse((self.reports / "2026-11-28.md").exists())
        write_due(self.settings, self.store, now=self.at("2026-11-29T09:30:00"))
        report = (self.reports / "2026-11-28.md").read_text()
        for text in ("复盘 1 轮", "1 项生效变更", "待审批提醒 1 条", "重要异常或升级提醒 1 条",
                     "通用技能共享 1 次", "技能包括 example", "安排自动重试 1 次", "学习运行时更新记录 1 条"):
            self.assertIn(text, report)
        self.assertNotIn("Private example review text", report)
        self.assertEqual((self.reports / "latest.md").read_text(), report)

        with patch("hermes_codex_learning.notification_digest.atomic_text") as write:
            write_due(self.settings, self.store, now=self.at("2026-11-29T20:00:00"))
            write.assert_not_called()
        write_due(self.settings, self.store, now=self.at("2026-12-01T11:00:00"))
        self.assertIn("复盘 1 轮", (self.reports / "2026-11-29.md").read_text())
        self.assertIn("当日没有记录到自进化活动", (self.reports / "2026-11-30.md").read_text())
        self.assertEqual(self.store.get(LAST_REPORT_DATE), "2026-11-30")

    def test_failed_write_can_be_retried_and_disabled_digest_skips_writes(self):
        now = self.at("2026-11-29T09:45:00")
        write_due(replace(self.settings, notification_digest_enabled=False), self.store, now=now)
        self.assertFalse(self.reports.exists())
        with patch("hermes_codex_learning.notification_digest.atomic_text", side_effect=OSError("fixture")):
            with self.assertRaises(OSError):
                write_due(self.settings, self.store, now=now)
        self.assertIsNone(self.store.get(LAST_REPORT_DATE))
        write_due(self.settings, self.store, now=now)
        self.assertEqual(self.store.get(LAST_REPORT_DATE), "2026-11-28")

    def test_auto_versions_have_an_exact_undo_command_only_for_the_current_revision(self):
        from hermes_codex_learning.notification_digest import render
        events = [{"kind": "publication.applied", "name": "demo", "version": version, "automatic": True,
                   "tier": 1, "review_reason": "owner_rule"} for version in ["older", "current"]]
        report = render("2026-10-01", "UTC", events, commands={
            ("demo", "current"): "scripts/bridge publication-review rollback --name=demo --revision abc"})
        self.assertIn("当日自动生效的共享版本", report)
        self.assertIn("older", report)
        self.assertIn("current", report)
        self.assertEqual(report.count("publication-review rollback"), 1)
        self.assertIn("第一档", report)
        self.assertIn("已被替代", report)
        self.assertIn("不授予执行权", report)
