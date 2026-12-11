import base64
import datetime
import hashlib
import hmac
import os
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

import server


class RestaurantBotTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.original_path = server.DATABASE_PATH
        server.DATABASE_PATH = os.path.join(self.temp_dir.name, "test.db")
        server.initialize_database()
        self.addCleanup(self.temp_dir.cleanup)
        self.addCleanup(setattr, server, "DATABASE_PATH", self.original_path)
        self.connection = server.connect_database()
        self.addCleanup(self.connection.close)
        self.reservation_date = (
            server.restaurant_datetime().date() + datetime.timedelta(days=1)
        ).isoformat()

    def enter_booking_details(self):
        responses = [
            server.process_text(self.connection, "u1", "訂位"),
            server.process_text(self.connection, "u1", self.reservation_date),
            server.process_text(self.connection, "u1", "12:00"),
            server.process_text(self.connection, "u1", "3"),
            server.process_text(self.connection, "u1", "王小明"),
            server.process_text(self.connection, "u1", "0912345678"),
            server.process_text(self.connection, "u1", "靠窗"),
        ]
        return responses

    def book_reservation(self, line_user_id="u1", contact="0912345678"):
        response = server.process_text(
            self.connection,
            line_user_id,
            f"訂位 日期：{self.reservation_date} 時間：12:00 人數：2 "
            f"姓名：王小明 聯絡方式：{contact} 備註：無",
        )
        self.assertIn("確認", response)
        return server.process_text(self.connection, line_user_id, "確認")

    def test_collects_details_and_keeps_table_assignment_internal(self):
        responses = self.enter_booking_details()
        self.assertIn("特殊需求", responses[-2])
        self.assertIn("確認", responses[-1])
        confirmation = server.process_text(self.connection, "u1", "確認")
        self.assertIn("訂位成功", confirmation)
        self.assertNotIn("桌", confirmation)
        row = self.connection.execute(
            """SELECT reservation_date, reservation_time, party_size,
                      customer_name, contact, note, assigned_tables
               FROM reservations"""
        ).fetchone()
        self.assertEqual(
            tuple(row),
            (
                self.reservation_date,
                "12:00",
                3,
                "王小明",
                "0912345678",
                "靠窗",
                "4人桌-1",
            ),
        )

    def test_parses_all_labeled_fields_and_asks_optional_note(self):
        response = server.process_text(
            self.connection,
            "u1",
            f"訂位 日期：{self.reservation_date} 時間：12:00 人數：2 "
            "姓名：林小姐 聯絡方式：0911222333",
        )
        self.assertIn("特殊需求", response)
        response = server.process_text(self.connection, "u1", "無")
        self.assertIn("確認", response)
        self.assertIn("訂位成功", server.process_text(self.connection, "u1", "確認"))
        row = self.connection.execute("SELECT note, assigned_tables FROM reservations").fetchone()
        self.assertEqual(tuple(row), ("無", "2人桌-1"))

    def test_rejects_out_of_hours_and_invalid_date(self):
        response = server.process_text(
            self.connection, "u1", f"訂位 日期：2026-99-99 時間：12:00"
        )
        self.assertIn("日期格式", response)

        server.process_text(self.connection, "u1", "取消")
        server.process_text(self.connection, "u1", "訂位")
        server.process_text(self.connection, "u1", self.reservation_date)
        response = server.process_text(self.connection, "u1", "14:00")
        self.assertIn("不在營業時段", response)
        self.assertEqual(
            self.connection.execute("SELECT COUNT(*) FROM reservations").fetchone()[0],
            0,
        )
        response = server.process_text(self.connection, "u1", "12:00")
        self.assertIn("人數", response)
        for answer in ("2", "王小明", "0912345678", "無"):
            response = server.process_text(self.connection, "u1", answer)
        self.assertIn("確認", response)
        response = server.process_text(self.connection, "u1", "確認")
        self.assertIn("訂位成功", response)
        self.assertEqual(
            self.connection.execute("SELECT COUNT(*) FROM reservations").fetchone()[0],
            1,
        )

    def test_allocates_different_tables_for_overlapping_bookings(self):
        for index, user_id in enumerate(("u1", "u2")):
            server.process_text(
                self.connection,
                user_id,
                f"訂位 日期：{self.reservation_date} 時間：12:00 人數：2 "
            f"姓名：{user_id} 聯絡方式：091234567{index} 備註：無",
            )
            server.process_text(self.connection, user_id, "確認")
        tables = self.connection.execute(
            "SELECT assigned_tables FROM reservations ORDER BY id"
        ).fetchall()
        self.assertEqual([row[0] for row in tables], ["2人桌-1", "2人桌-2"])

    def fill_all_tables(self):
        for index, table in enumerate(server.TABLES):
            self.connection.execute(
                """INSERT INTO reservations
                   (line_user_id, reservation_date, reservation_time, party_size,
                    customer_name, contact, note, assigned_tables, created_at)
                   VALUES (?, ?, '12:00', 2, '客人', '0912345678', '', ?, 0)""",
                (f"existing-{index}", self.reservation_date, table),
            )

    def test_full_capacity_asks_before_creating_waitlist(self):
        self.fill_all_tables()
        server.process_text(self.connection, "u1", "訂位")
        server.process_text(self.connection, "u1", self.reservation_date)
        server.process_text(self.connection, "u1", "12:00")
        response = server.process_text(
            self.connection, "u1", "2"
        )
        self.assertIn("願意登記候補", response)
        self.assertIn("等候約 60 分鐘", response)
        self.assertEqual(
            self.connection.execute("SELECT COUNT(*) FROM reservations").fetchone()[0],
            12,
        )
        response = server.process_text(self.connection, "u1", "取消")
        self.assertIn("已取消", response)
        self.assertEqual(
            self.connection.execute("SELECT COUNT(*) FROM reservations").fetchone()[0],
            12,
        )

    def test_existing_database_schema_is_migrated(self):
        legacy_path = os.path.join(self.temp_dir.name, "legacy.db")
        previous_path = server.DATABASE_PATH
        server.DATABASE_PATH = legacy_path
        self.addCleanup(setattr, server, "DATABASE_PATH", previous_path)
        legacy = sqlite3.connect(legacy_path)
        legacy.executescript(
            """CREATE TABLE reservations (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                line_user_id TEXT NOT NULL,
                reservation_date TEXT NOT NULL,
                reservation_time TEXT NOT NULL,
                party_size INTEGER NOT NULL,
                customer_name TEXT NOT NULL,
                contact TEXT NOT NULL,
                note TEXT NOT NULL DEFAULT '',
                assigned_tables TEXT NOT NULL,
                created_at INTEGER NOT NULL
            );
            CREATE TABLE reservation_conversations (
                line_user_id TEXT PRIMARY KEY,
                draft_date TEXT NOT NULL DEFAULT '',
                draft_time TEXT NOT NULL DEFAULT '',
                draft_party_size TEXT NOT NULL DEFAULT '',
                draft_name TEXT NOT NULL DEFAULT '',
                draft_contact TEXT NOT NULL DEFAULT '',
                draft_note TEXT NOT NULL DEFAULT '',
                stage TEXT NOT NULL DEFAULT ''
            );
            INSERT INTO reservations
                (line_user_id, reservation_date, reservation_time, party_size,
                 customer_name, contact, assigned_tables, created_at)
            VALUES ('u1', '2026-12-01', '12:00', 2, '客人', '0912345678', '2人桌-1', 0);"""
        )
        legacy.close()
        server.initialize_database()
        connection = server.connect_database()
        self.addCleanup(connection.close)
        columns = {
            row["name"] for row in connection.execute("PRAGMA table_info(reservations)")
        }
        self.assertIn("status", columns)
        self.assertIn("estimated_wait_minutes", columns)
        row = connection.execute(
            "SELECT status, estimated_wait_minutes FROM reservations"
        ).fetchone()
        self.assertEqual(tuple(row), ("confirmed", 0))

    def test_willing_guest_is_saved_as_waitlist_not_confirmed(self):
        self.fill_all_tables()
        response = server.process_text(
            self.connection,
            "u1",
            f"訂位 日期：{self.reservation_date} 時間：12:00 人數：2 "
            "姓名：新客 聯絡方式：0999999999 備註：無",
        )
        self.assertIn("願意登記候補", response)
        response = server.process_text(self.connection, "u1", "願意")
        self.assertIn("登記候補", response)
        response = server.process_text(self.connection, "u1", "確認")
        self.assertIn("已登記候補", response)
        row = self.connection.execute(
            """SELECT status, estimated_wait_minutes, assigned_tables
               FROM reservations WHERE line_user_id = 'u1'"""
        ).fetchone()
        self.assertEqual(tuple(row), ("waiting", 60, ""))
        free, groups = server.available_tables(
            self.connection, self.reservation_date, "12:00"
        )
        self.assertEqual(groups, 12)
        self.assertEqual(len(free), 0)

    def test_table_availability_frees_tables_after_ninety_minutes(self):
        self.connection.execute(
            """INSERT INTO reservations
               (line_user_id, reservation_date, reservation_time, party_size,
                customer_name, contact, note, assigned_tables, created_at)
               VALUES ('u1', ?, '11:30', 2, '客人', '0912345678', '', '2人桌-1', 0)""",
            (self.reservation_date,),
        )
        free, groups = server.available_tables(
            self.connection, self.reservation_date, "13:00"
        )
        self.assertIn("2人桌-1", free)
        self.assertEqual(groups, 0)

    def test_admin_totals_and_basic_auth(self):
        self.connection.execute(
            """INSERT INTO reservations
               (line_user_id, reservation_date, reservation_time, party_size,
                customer_name, contact, note, assigned_tables, created_at)
               VALUES ('u1', ?, '12:00', 3, '客人', '0912345678', '靠窗', '4人桌-1', 0)""",
            (self.reservation_date,),
        )
        self.connection.execute(
            """INSERT INTO reservations
               (line_user_id, reservation_date, reservation_time, party_size,
                customer_name, contact, note, assigned_tables, created_at, status,
                estimated_wait_minutes)
               VALUES ('u2', ?, '12:00', 4, '候補客人', '0911222333', '', '', 0,
                       'waiting', 20)""",
            (self.reservation_date,),
        )
        self.connection.commit()
        data = server.get_admin_data(self.reservation_date)
        self.assertEqual((data["reservation_count"], data["total_people"]), (1, 3))
        self.assertEqual((data["waiting_count"], data["waiting_people"]), (1, 4))
        original_username = server.ADMIN_USERNAME
        original_password = server.ADMIN_PASSWORD
        server.ADMIN_USERNAME = "staff"
        server.ADMIN_PASSWORD = "strong-password"
        self.addCleanup(setattr, server, "ADMIN_USERNAME", original_username)
        self.addCleanup(setattr, server, "ADMIN_PASSWORD", original_password)
        credentials = base64.b64encode(b"staff:strong-password").decode("ascii")
        self.assertTrue(server.admin_authorized({"Authorization": f"Basic {credentials}"}))
        self.assertFalse(server.admin_authorized({"Authorization": "Basic invalid"}))

    def test_cancel_does_not_save_reservation(self):
        server.process_text(self.connection, "u1", "訂位")
        response = server.process_text(self.connection, "u1", "取消")
        self.assertIn("已取消", response)
        self.assertEqual(
            self.connection.execute("SELECT COUNT(*) FROM reservations").fetchone()[0],
            0,
        )

    def test_signature_validation(self):
        original_secret = server.LINE_CHANNEL_SECRET
        server.LINE_CHANNEL_SECRET = "test-secret"
        self.addCleanup(setattr, server, "LINE_CHANNEL_SECRET", original_secret)
        body = b'{"events":[]}'
        self.assertFalse(server.verify_signature(body, "invalid"))
        digest = hmac.new(b"test-secret", body, hashlib.sha256).digest()
        signature = base64.b64encode(digest).decode("ascii")
        self.assertTrue(server.verify_signature(body, signature))

    def test_overlapping_same_phone_requires_confirmation(self):
        self.assertIn("訂位成功", self.book_reservation())
        response = server.process_text(
            self.connection,
            "u1",
            f"訂位 日期：{self.reservation_date} 時間：12:30 人數：2 "
            "姓名：王小明 聯絡方式：0912345678 備註：無",
        )
        self.assertIn("時間重疊", response)
        self.assertIn("確認", server.process_text(self.connection, "u1", "確認"))
        self.assertIn("訂位成功", server.process_text(self.connection, "u1", "確認"))
        self.assertEqual(
            self.connection.execute("SELECT COUNT(*) FROM reservations").fetchone()[0],
            2,
        )

    def test_lookup_by_phone_and_cancel_by_reservation_id_void_reminder(self):
        previous_time = server.SIMULATED_NOW
        server.set_simulated_time(
            datetime.datetime.combine(
                datetime.date.fromisoformat(self.reservation_date),
                datetime.time(10, 59),
            )
        )
        self.addCleanup(server.set_simulated_time, previous_time)
        self.book_reservation()
        reservation_id = self.connection.execute(
            "SELECT id FROM reservations"
        ).fetchone()[0]
        lookup = server.process_text(self.connection, "u1", "查詢 0912345678")
        self.assertIn(f"編號 {reservation_id}", lookup)
        response = server.process_text(self.connection, "u1", f"取消 {reservation_id}")
        self.assertIn("已取消", response)
        self.assertEqual(
            self.connection.execute(
                "SELECT status FROM reminder_jobs WHERE reservation_id = ?",
                (reservation_id,),
            ).fetchone()[0],
            "cancelled",
        )
        server.advance_simulated_time(60)
        result = server.process_scheduled_jobs(self.connection)
        self.assertEqual(result["reminders"], [])
        self.assertEqual(
            self.connection.execute(
                "SELECT COUNT(*) FROM notification_outbox WHERE message LIKE '用餐提醒%'"
            ).fetchone()[0],
            0,
        )

    def test_waitlist_offer_expires_and_promotes_next_candidate(self):
        previous_time = server.SIMULATED_NOW
        self.addCleanup(server.set_simulated_time, previous_time)
        server.set_simulated_time(1_800_000_000)
        self.fill_all_tables()
        candidates = []
        for line_user_id in ("wait-1", "wait-2"):
            cursor = self.connection.execute(
                """INSERT INTO reservations
                   (line_user_id, reservation_date, reservation_time, party_size,
                    customer_name, contact, note, assigned_tables, created_at, status)
                   VALUES (?, ?, '12:00', 3, ?, ?, '', '', ?, 'waiting')""",
                (line_user_id, self.reservation_date, line_user_id, line_user_id, server.now_timestamp()),
            )
            candidates.append(cursor.lastrowid)
        first_table = self.connection.execute(
            "SELECT * FROM reservations WHERE assigned_tables LIKE '4人桌-%' ORDER BY id LIMIT 1"
        ).fetchone()
        server.cancel_reservation(self.connection, dict(first_table))
        self.assertEqual(
            self.connection.execute(
                "SELECT status FROM reservations WHERE id = ?", (candidates[0],)
            ).fetchone()[0],
            "offered",
        )
        server.advance_simulated_time(server.OFFER_HOLD_SECONDS)
        server.expire_waitlist_offers(self.connection)
        statuses = self.connection.execute(
            "SELECT status FROM reservations WHERE id IN (?, ?) ORDER BY id",
            candidates,
        ).fetchall()
        self.assertEqual([row[0] for row in statuses], ["expired", "offered"])
        with patch.object(server, "push_to_line") as push:
            server.deliver_notifications(self.connection)
        self.assertEqual(push.call_count, 2)

    def test_simulated_clock_triggers_reminder_sixty_minutes_before(self):
        reservation_day = datetime.date.fromisoformat(self.reservation_date)
        server.set_simulated_time(datetime.datetime.combine(reservation_day, datetime.time(10, 59)))
        self.addCleanup(server.set_simulated_time, None)
        self.book_reservation()
        self.assertEqual(server.process_due_reminders(self.connection), [])
        server.advance_simulated_time(60)
        processed = server.process_due_reminders(self.connection)
        self.assertEqual(len(processed), 1)
        reminder = self.connection.execute(
            "SELECT message FROM notification_outbox WHERE message LIKE '用餐提醒%'"
        ).fetchone()
        self.assertIn("12:00", reminder[0])


if __name__ == "__main__":
    unittest.main()
