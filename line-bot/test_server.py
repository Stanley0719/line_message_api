import base64
import datetime
import hashlib
import hmac
import json
import os
import sqlite3
import tempfile
import threading
import unittest
from urllib.request import Request, urlopen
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
        server.set_simulated_time(None)
        self.addCleanup(server.set_simulated_time, None)
        self.reservation_date = (datetime.date.today() + datetime.timedelta(days=1)).isoformat()

    def book(self, user_id, reservation_date, reservation_time, party_size, name, contact):
        response = server.process_text(
            self.connection,
            user_id,
            f"訂位 日期 {reservation_date} 時間 {reservation_time} 人數 {party_size} "
            f"姓名 {name} 電話 {contact} 特殊需求 無",
        )
        if response.startswith("請確認訂位資料"):
            response = server.process_text(self.connection, user_id, "確認")
        return response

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

    def test_accepts_all_booking_details_in_one_message_without_colons(self):
        response = server.process_text(self.connection, "u1", "訂位")
        self.assertIn("一次傳完整資料", response)

        response = server.process_text(
            self.connection,
            "u1",
            f"我要訂位 日期 {self.reservation_date.replace('-', '/')} "
            "時間 12:00 人數 2 位 姓名 林小姐 電話 0911222333 特殊需求 靠窗",
        )
        self.assertIn("確認訂位資料", response)
        self.assertIn("備註：靠窗", response)
        self.assertEqual(
            self.connection.execute("SELECT COUNT(*) FROM reservations").fetchone()[0],
            0,
        )

        response = server.process_text(self.connection, "u1", "確認")
        self.assertIn("訂位成功", response)
        row = self.connection.execute(
            """SELECT reservation_date, reservation_time, party_size,
                      customer_name, contact, note
               FROM reservations"""
        ).fetchone()
        self.assertEqual(
            tuple(row),
            (
                self.reservation_date,
                "12:00",
                2,
                "林小姐",
                "0911222333",
                "靠窗",
            ),
        )

    def test_compact_reservation_command_extracts_month_day_time_and_party_size(self):
        server.set_simulated_time("2026-12-01T10:00")
        response = server.process_text(
            self.connection, "u1", "訂位 12/24 18:00 2人"
        )
        self.assertIn("姓名", response)
        conversation = server.get_conversation(self.connection, "u1")
        self.assertEqual(
            (
                conversation["draft_date"],
                conversation["draft_time"],
                conversation["draft_party_size"],
            ),
            ("2026-12-24", "18:00", "2"),
        )

    def test_booking_codes_support_hash_lookup_by_id_and_phone(self):
        response = self.book(
            "u1",
            self.reservation_date,
            "12:00",
            2,
            "測試01",
            "0900-000-001",
        )
        self.assertIn("R0001", response)
        self.assertIn("R0001", server.process_text(self.connection, "u1", "查詢 R0001"))
        phone_results = server.process_text(
            self.connection, "u1", "查詢 0900-000-001"
        )
        self.assertIn("測試01", phone_results)
        self.assertEqual(
            [row["id"] for row in server.lookup_reservation(self.connection, "R0001")],
            [1],
        )
        self.assertIn(
            "查無符合的訂位",
            server.process_text(self.connection, "u1", "查詢 R9999"),
        )

    def test_duplicate_booking_requires_confirmation_and_can_be_cancelled(self):
        self.book(
            "u1", self.reservation_date, "18:00", 2, "測試01", "0900-000-001"
        )
        duplicate_message = (
            f"訂位 日期 {self.reservation_date} 時間 18:30 人數 4 "
            "姓名 測試01 電話 0900-000-001 特殊需求 無"
        )
        response = server.process_text(self.connection, "u1", duplicate_message)
        self.assertIn("R0001", response)
        self.assertEqual(
            self.connection.execute("SELECT COUNT(*) FROM reservations").fetchone()[0],
            1,
        )
        self.assertIn(
            "原有訂位不受影響",
            server.process_text(self.connection, "u1", "否"),
        )
        self.assertEqual(
            self.connection.execute("SELECT COUNT(*) FROM reservations").fetchone()[0],
            1,
        )

        response = server.process_text(self.connection, "u1", duplicate_message)
        self.assertIn("同一天時間重疊", response)
        response = server.process_text(self.connection, "u1", "確認")
        self.assertIn("訂位成功", response)
        self.assertEqual(
            self.connection.execute("SELECT COUNT(*) FROM reservations").fetchone()[0],
            2,
        )

    def test_same_phone_non_overlapping_reservation_does_not_prompt_duplicate(self):
        self.book(
            "u1", self.reservation_date, "18:00", 2, "測試01", "0900-000-001"
        )
        response = self.book(
            "u1", self.reservation_date, "12:00", 2, "測試01", "0900-000-001"
        )
        self.assertIn("訂位成功", response)
        self.assertNotIn("時間重疊", response)
        self.assertEqual(
            self.connection.execute("SELECT COUNT(*) FROM reservations").fetchone()[0],
            2,
        )

    def test_waitlist_queue_tracks_rank_and_cancellation(self):
        self.assertIn(
            "R0001",
            self.book(
                "reservation-before-waitlist",
                "2026-12-24",
                "12:00",
                2,
                "先訂客人",
                "0900-000-100",
            ),
        )
        self.fill_two_person_tables("2026-12-24")
        for user_id, suffix, expected_rank, waitlist_code in (
            ("p08", "008", 1, "W0001"),
            ("p09", "009", 2, "W0002"),
        ):
            response = self.book(
                user_id, "2026-12-24", "18:00", 2, f"測試{suffix[-2:]}", f"0900-000-{suffix}"
            )
            self.assertIn("願意登記候補", response)
            server.process_text(self.connection, user_id, "願意")
            response = server.process_text(self.connection, user_id, "確認")
            self.assertIn(f"第 {expected_rank} 位", response)
            self.assertIn(waitlist_code, response)

        self.assertIn(
            "候補第 2 位",
            server.process_text(self.connection, "p09", "查詢 W0002"),
        )
        self.assertIn(
            "W0001",
            server.process_text(self.connection, "p08", "我的訂位"),
        )
        self.assertIn(
            "W0001 已取消",
            server.process_text(self.connection, "p08", "取消 W0001"),
        )
        self.assertIn(
            "候補第 1 位",
            server.process_text(self.connection, "p09", "查詢 W0002"),
        )
        self.connection.commit()
        admin_data = server.get_admin_data("2026-12-24")
        self.assertEqual(
            [candidate["position"] for candidate in admin_data["waitlists"]],
            [1],
        )
        usage = next(
            row for row in admin_data["table_usage"] if row["time"] == "18:00"
        )
        self.assertEqual(usage["two_person_tables_used"], 6)

    def test_cancelled_two_person_table_promotes_fifo_and_expiry_offers_next(self):
        reservation_date = "2026-12-24"
        server.set_simulated_time(f"{reservation_date}T11:00")
        self.assertIn(
            "R0001",
            self.book(
                "reservation-before-waitlist",
                reservation_date,
                "12:00",
                2,
                "先訂客人",
                "0900-000-100",
            ),
        )
        self.fill_two_person_tables(reservation_date)
        for user_id, suffix in (("p08", "008"), ("p09", "009")):
            response = self.book(
                user_id, reservation_date, "18:00", 2, f"測試{suffix[-2:]}", f"0900-000-{suffix}"
            )
            self.assertIn("願意登記候補", response)
            server.process_text(self.connection, user_id, "願意")
            server.process_text(self.connection, user_id, "確認")

        first = dict(
            self.connection.execute(
                "SELECT * FROM reservations WHERE line_user_id = 'existing-1'"
            ).fetchone()
        )
        server.cancel_reservation(self.connection, first)
        first_waitlist = self.connection.execute(
            "SELECT id, status, assigned_tables FROM reservations WHERE line_user_id = 'p08'"
        ).fetchone()
        self.assertEqual(first_waitlist["status"], "offered")
        self.assertEqual(first_waitlist["assigned_tables"], "2人桌-1")
        self.assertIn(
            "保留",
            self.connection.execute(
                "SELECT message FROM notification_outbox WHERE line_user_id = 'p08'"
            ).fetchone()[0],
        )
        self.connection.commit()
        usage = next(
            row
            for row in server.get_admin_data(reservation_date)["table_usage"]
            if row["time"] == "18:00"
        )
        self.assertEqual(usage["two_person_tables_used"], 6)
        self.assertEqual(
            server.waitlist_position(
                self.connection.execute(
                    "SELECT id FROM reservations WHERE line_user_id = 'p09'"
                ).fetchone()[0]
            ),
            1,
        )

        server.advance_simulated_time(server.OFFER_HOLD_SECONDS + 1)
        expired = server.expire_waitlist_offers(self.connection)
        self.assertEqual(expired, [first_waitlist["id"]])
        next_offer = self.connection.execute(
            "SELECT status, assigned_tables FROM reservations WHERE line_user_id = 'p09'"
        ).fetchone()
        self.assertEqual(tuple(next_offer), ("offered", "2人桌-1"))
        response = server.process_text(self.connection, "p09", "確認")
        self.assertIn("R0002", response)
        promoted = self.connection.execute(
            """SELECT reservation_number, waitlist_number FROM reservations
               WHERE line_user_id = 'p09'"""
        ).fetchone()
        self.assertEqual(tuple(promoted), (2, None))
        self.assertIn(
            "R0002",
            server.process_text(self.connection, "p09", "查詢 R0002"),
        )
        self.assertIn(
            "查無符合的訂位",
            server.process_text(self.connection, "p09", "查詢 W0002"),
        )

    def test_declining_waitlist_offer_releases_table_to_next_candidate(self):
        reservation_date = "2026-12-24"
        server.set_simulated_time(f"{reservation_date}T11:00")
        self.fill_two_person_tables(reservation_date)
        for user_id, suffix in (("p08", "008"), ("p09", "009")):
            response = self.book(
                user_id, reservation_date, "18:00", 2, f"測試{suffix[-2:]}", f"0900-000-{suffix}"
            )
            self.assertIn("願意登記候補", response)
            server.process_text(self.connection, user_id, "願意")
            server.process_text(self.connection, user_id, "確認")

        first = dict(
            self.connection.execute(
                "SELECT * FROM reservations WHERE line_user_id = 'existing-1'"
            ).fetchone()
        )
        server.cancel_reservation(self.connection, first)
        response = server.process_text(self.connection, "p08", "放棄")
        self.assertIn("已放棄", response)
        next_offer = self.connection.execute(
            "SELECT status, assigned_tables FROM reservations WHERE line_user_id = 'p09'"
        ).fetchone()
        self.assertEqual(tuple(next_offer), ("offered", "2人桌-1"))

    def test_reminder_heap_orders_due_times_and_skips_cancelled_booking(self):
        reservation_date = "2026-12-24"
        server.set_simulated_time(f"{reservation_date}T10:00")
        lunch = self.book(
            "lunch", reservation_date, "12:00", 2, "測試01", "0900-000-001"
        )
        dinner = self.book(
            "dinner", reservation_date, "18:00", 2, "測試02", "0900-000-002"
        )
        late_dinner = self.book(
            "late", reservation_date, "18:30", 2, "測試03", "0900-000-003"
        )
        self.assertIn("訂位成功", lunch)
        self.assertIn("訂位成功", dinner)
        self.assertIn("訂位成功", late_dinner)
        self.assertEqual(len(server.REMINDER_HEAP), 3)

        server.set_simulated_time(f"{reservation_date}T11:00")
        first_due = server.process_due_reminders(self.connection)
        self.assertEqual(first_due, [1])
        self.assertEqual(
            [
                row[0]
                for row in self.connection.execute(
                    "SELECT line_user_id FROM notification_outbox ORDER BY id"
                )
            ],
            ["lunch"],
        )

        server.process_text(self.connection, "dinner", "取消 R0002")
        server.set_simulated_time(f"{reservation_date}T17:00")
        self.assertEqual(server.process_due_reminders(self.connection), [])
        self.assertEqual(
            self.connection.execute("SELECT COUNT(*) FROM notification_outbox").fetchone()[0],
            1,
        )
        server.set_simulated_time(f"{reservation_date}T17:30")
        self.assertEqual(server.process_due_reminders(self.connection), [3])
        self.assertEqual(
            [
                row[0]
                for row in self.connection.execute(
                    "SELECT line_user_id FROM notification_outbox ORDER BY id"
                )
            ],
            ["lunch", "late"],
        )

    def test_reminder_heap_rebuilds_from_persisted_jobs(self):
        self.book(
            "u1", "2026-12-24", "18:00", 2, "測試01", "0900-000-001"
        )
        server.rebuild_reminder_heap(self.connection)
        self.assertEqual(len(server.REMINDER_HEAP), 1)
        due_at, reservation_id = server.REMINDER_HEAP[0]
        self.assertEqual(reservation_id, 1)
        self.assertEqual(
            due_at,
            server.reservation_timestamp("2026-12-24", "18:00")
            - server.REMINDER_LEAD_SECONDS,
        )

    def test_rejects_out_of_hours_and_invalid_date(self):
        response = server.process_text(
            self.connection, "u1", f"訂位 日期：2026-99-99 時間：12:00"
        )
        self.assertIn("日期格式", response)

        server.process_text(self.connection, "u1", "取消")
        server.process_text(self.connection, "u1", "訂位")
        server.process_text(self.connection, "u1", self.reservation_date)
        response = server.process_text(self.connection, "u1", "14:11")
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

    def test_reservation_cutoff_is_twenty_minutes_before_closing(self):
        for user_id, reservation_time, accepted in (
            ("lunch-last", "13:00", True),
            ("lunch-after-last", "13:01", False),
            ("dinner-last", "18:30", True),
            ("dinner-after-last", "18:31", False),
            ("lunch-too-late", "14:11", False),
            ("dinner-too-late", "19:41", False),
        ):
            server.process_text(self.connection, user_id, "訂位")
            server.process_text(self.connection, user_id, self.reservation_date)
            response = server.process_text(
                self.connection, user_id, reservation_time
            )
            if accepted:
                self.assertIn("人數", response)
            else:
                self.assertIn("距打烊至少 20 分鐘", response)

    def test_confirmation_email_is_sent_after_email_contact_booking(self):
        server.process_text(
            self.connection,
            "u1",
            f"訂位 日期：{self.reservation_date} 時間：12:00 人數：2 "
            "姓名：林小姐 聯絡方式：lin@example.com 備註：無",
        )
        with patch("server.send_confirmation_email") as send_email:
            response = server.process_text(self.connection, "u1", "確認")

        self.assertIn("訂位確認信已寄至", response)
        send_email.assert_called_once_with(
            "lin@example.com", "林小姐", self.reservation_date, "12:00", 2
        )

    def test_email_failure_is_reported_without_losing_reservation(self):
        server.process_text(
            self.connection,
            "u1",
            f"訂位 日期：{self.reservation_date} 時間：12:00 人數：2 "
            "姓名：林小姐 聯絡方式：lin@example.com 備註：無",
        )
        with patch(
            "server.send_confirmation_email",
            side_effect=RuntimeError("SMTP is not configured"),
        ), patch.object(server.logger, "exception"):
            response = server.process_text(self.connection, "u1", "確認")

        self.assertIn("訂位已保留", response)
        self.assertEqual(
            self.connection.execute("SELECT COUNT(*) FROM reservations").fetchone()[0],
            1,
        )

    def test_confirmation_email_uses_configured_smtp(self):
        configuration = {
            "SMTP_HOST": "smtp.example.com",
            "SMTP_PORT": "587",
            "SMTP_USERNAME": "restaurant",
            "SMTP_PASSWORD": "test-password",
            "SMTP_FROM_EMAIL": "booking@example.com",
            "SMTP_USE_SSL": "false",
        }
        with patch.dict(os.environ, configuration, clear=True), patch(
            "server.smtplib.SMTP"
        ) as smtp_factory:
            server.send_confirmation_email(
                "guest@example.com", "林小姐", self.reservation_date, "12:00", 2
            )

        smtp_factory.assert_called_once_with("smtp.example.com", 587, timeout=10)
        smtp = smtp_factory.return_value.__enter__.return_value
        smtp.starttls.assert_called_once()
        smtp.login.assert_called_once_with("restaurant", "test-password")
        message = smtp.send_message.call_args.args[0]
        self.assertEqual(message["To"], "guest@example.com")
        self.assertIn(self.reservation_date, message.get_content())
        self.assertIn("12:00", message.get_content())

    def test_allocates_different_tables_for_overlapping_bookings(self):
        for user_id in ("u1", "u2"):
            server.process_text(
                self.connection,
                user_id,
                f"訂位 日期：{self.reservation_date} 時間：12:00 人數：2 "
                f"姓名：{user_id} 聯絡方式：0912345678 備註：無",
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
        server.rebuild_runtime_structures(self.connection)

    def fill_two_person_tables(self, reservation_date):
        for index in range(1, 7):
            self.connection.execute(
                """INSERT INTO reservations
                   (line_user_id, reservation_date, reservation_time, party_size,
                    customer_name, contact, note, assigned_tables, created_at)
                   VALUES (?, ?, '18:00', 2, ?, ?, '', ?, 0)""",
                (
                    f"existing-{index}",
                    reservation_date,
                    f"測試{index:02d}",
                    f"0900-000-{index:03d}",
                    f"2人桌-{index}",
                ),
            )
        server.rebuild_runtime_structures(self.connection)

    def test_full_capacity_asks_before_creating_waitlist(self):
        self.fill_all_tables()
        server.process_text(self.connection, "u1", "訂位")
        server.process_text(self.connection, "u1", self.reservation_date)
        server.process_text(self.connection, "u1", "12:00")
        response = server.process_text(
            self.connection, "u1", "2"
        )
        self.assertIn("願意登記候補", response)
        self.assertNotIn("等候", response)
        self.assertNotIn("分鐘", response)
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
        self.assertIn("reservation_number", columns)
        self.assertIn("waitlist_number", columns)
        row = connection.execute(
            """SELECT status, estimated_wait_minutes, reservation_number,
                      waitlist_number FROM reservations"""
        ).fetchone()
        self.assertEqual(tuple(row), ("confirmed", 0, 1, None))

    def test_willing_guest_is_saved_as_waitlist_not_confirmed(self):
        self.fill_all_tables()
        response = server.process_text(
            self.connection,
            "u1",
            f"訂位 日期：{self.reservation_date} 時間：12:00 人數：2 "
            "姓名：新客 聯絡方式：0900-000-100 備註：無",
        )
        self.assertIn("願意登記候補", response)
        response = server.process_text(self.connection, "u1", "願意")
        self.assertIn("登記候補", response)
        self.assertNotIn("等候", response)
        self.assertNotIn("分鐘", response)
        response = server.process_text(self.connection, "u1", "確認")
        self.assertIn("已登記候補", response)
        self.assertNotIn("等候", response)
        self.assertNotIn("分鐘", response)
        row = self.connection.execute(
            """SELECT status, estimated_wait_minutes, assigned_tables
               FROM reservations WHERE line_user_id = 'u1'"""
        ).fetchone()
        self.assertEqual(tuple(row), ("waiting", 0, ""))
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

    def test_admin_api_allows_configured_cors_preflight_and_auth_response(self):
        origin = "https://admin.example.test"
        with patch.dict(
            os.environ, {"ADMIN_ALLOWED_ORIGINS": origin}, clear=False
        ):
            http_server = server.ThreadingHTTPServer(
                ("127.0.0.1", 0), server.WebhookHandler
            )
            thread = threading.Thread(target=http_server.serve_forever)
            thread.start()
            self.addCleanup(http_server.server_close)
            self.addCleanup(thread.join)
            self.addCleanup(http_server.shutdown)

            base_url = f"http://127.0.0.1:{http_server.server_port}/api/reservations"
            original_username = server.ADMIN_USERNAME
            original_password = server.ADMIN_PASSWORD
            server.ADMIN_USERNAME = "staff"
            server.ADMIN_PASSWORD = "strong-password"
            self.addCleanup(setattr, server, "ADMIN_USERNAME", original_username)
            self.addCleanup(setattr, server, "ADMIN_PASSWORD", original_password)
            credentials = base64.b64encode(b"staff:strong-password").decode("ascii")
            admin_request = Request(
                f"http://127.0.0.1:{http_server.server_port}/admin",
                headers={"Authorization": f"Basic {credentials}"},
            )
            with urlopen(admin_request) as response:
                self.assertEqual(response.status, 200)
                self.assertIn(b"API_BASE_URL", response.read())

            preflight = Request(
                base_url,
                headers={
                    "Origin": origin,
                    "Access-Control-Request-Method": "GET",
                    "Access-Control-Request-Headers": "authorization",
                },
                method="OPTIONS",
            )
            with urlopen(preflight) as response:
                self.assertEqual(response.status, 204)
                self.assertEqual(
                    response.headers["Access-Control-Allow-Origin"], origin
                )
                self.assertIn(
                    "Authorization",
                    response.headers["Access-Control-Allow-Headers"],
                )

            request = Request(base_url, headers={"Origin": origin})
            with self.assertRaises(server.HTTPError) as error:
                urlopen(request)
            self.assertEqual(error.exception.code, 401)
            self.assertEqual(
                error.exception.headers["Access-Control-Allow-Origin"], origin
            )

            simulation_url = (
                f"http://127.0.0.1:{http_server.server_port}/api/simulated-time"
            )
            simulation_request = Request(
                simulation_url,
                data=json.dumps(
                    {"datetime": "2026-12-24T11:00"}
                ).encode("utf-8"),
                headers={
                    "Authorization": f"Basic {credentials}",
                    "Content-Type": "application/json",
                    "Origin": origin,
                },
                method="POST",
            )
            with urlopen(simulation_request) as response:
                simulation_data = json.loads(response.read())
                self.assertEqual(response.status, 200)
                self.assertTrue(simulation_data["simulation_enabled"])
                self.assertEqual(
                    simulation_data["simulated_time"], "2026-12-24T11:00+08:00"
                )

            reset_request = Request(
                simulation_url,
                data=b'{"datetime":null}',
                headers={
                    "Authorization": f"Basic {credentials}",
                    "Content-Type": "application/json",
                },
                method="POST",
            )
            with urlopen(reset_request) as response:
                self.assertFalse(json.loads(response.read())["simulation_enabled"])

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


if __name__ == "__main__":
    unittest.main()
