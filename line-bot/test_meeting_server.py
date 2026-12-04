import base64
import hashlib
import hmac
import os
import tempfile
import unittest

import meeting_server as bot


class MeetingBotTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.original_path = bot.DATABASE_PATH
        bot.DATABASE_PATH = os.path.join(self.temp_dir.name, "meetings.db")
        bot.initialize_database()
        self.addCleanup(self.temp_dir.cleanup)
        self.addCleanup(setattr, bot, "DATABASE_PATH", self.original_path)
        self.connection = bot.connect_database()
        self.addCleanup(self.connection.close)

    def test_prompts_for_missing_fields_and_saves_meeting(self):
        self.assertIn("名稱", bot.process_text(self.connection, "u1", "記錄會議"))
        self.assertIn("時間", bot.process_text(self.connection, "u1", "產品週會"))
        self.assertIn("地點", bot.process_text(self.connection, "u1", "明天下午 2 點"))
        self.assertIn("確認", bot.process_text(self.connection, "u1", "三樓會議室"))
        self.assertIn("已記錄", bot.process_text(self.connection, "u1", "確認"))
        saved = self.connection.execute(
            "SELECT name, meeting_time, location FROM meetings WHERE owner_id = ?",
            ("u1",),
        ).fetchone()
        self.assertEqual(
            tuple(saved), ("產品週會", "明天下午 2 點", "三樓會議室")
        )

    def test_accepts_all_labeled_fields_in_one_message(self):
        response = bot.process_text(
            self.connection,
            "u1",
            "記錄會議 名稱：產品週會，時間：12/8 14:30，地點：三樓會議室",
        )
        self.assertIn("確認", response)
        self.assertIn("已記錄", bot.process_text(self.connection, "u1", "確認"))

    def test_cancel_does_not_save_meeting(self):
        bot.process_text(self.connection, "u1", "記錄會議")
        self.assertIn("已取消", bot.process_text(self.connection, "u1", "取消"))
        count = self.connection.execute("SELECT COUNT(*) FROM meetings").fetchone()[0]
        self.assertEqual(count, 0)

    def test_meetings_are_private_per_line_user(self):
        bot.process_text(
            self.connection,
            "u1",
            "記錄會議 名稱：週會 時間：星期五 地點：線上",
        )
        bot.process_text(self.connection, "u1", "確認")
        self.assertIn("週會", bot.process_text(self.connection, "u1", "顯示會議"))
        self.assertIn("沒有已記錄", bot.process_text(self.connection, "u2", "顯示會議"))

    def test_verifies_line_webhook_signature(self):
        original_secret = bot.LINE_CHANNEL_SECRET
        bot.LINE_CHANNEL_SECRET = "test-secret"
        self.addCleanup(setattr, bot, "LINE_CHANNEL_SECRET", original_secret)
        body = b'{"events":[]}'
        digest = hmac.new(b"test-secret", body, hashlib.sha256).digest()
        signature = base64.b64encode(digest).decode("ascii")
        self.assertTrue(bot.verify_signature(body, signature))
        self.assertFalse(bot.verify_signature(body, "invalid"))


if __name__ == "__main__":
    unittest.main()
