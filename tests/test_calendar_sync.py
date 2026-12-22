"""Integration tests with real temporary SQLite and fake Google/Telegram."""
import asyncio
import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, patch
from types import SimpleNamespace
from zoneinfo import ZoneInfo

os.environ.setdefault("BOT_TOKEN", "123456:TEST_TOKEN_NOT_REAL")
import aiosqlite
from database import database, queries
from services import calendar_sync as sync
from services.notifications import send_client_booking_reminder

TZ = ZoneInfo("Europe/Lisbon")


class CalendarSyncTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.db = str(Path(self.temp.name) / "test.db")
        for module in (database, queries, sync):
            p = patch.object(module, "DB_NAME", self.db)
            p.start()
            self.addCleanup(p.stop)
        await database.create_tables()
        start = (datetime.now(TZ) + timedelta(hours=5)).replace(second=0, microsecond=0)
        if start.hour >= 21:
            start = (start + timedelta(days=1)).replace(hour=9, minute=0)
        self.start = start
        self.refs = [{"calendar_id": "fake-calendar", "event_id": "a"},
                     {"calendar_id": "fake-calendar", "event_id": "b"}]
        async with aiosqlite.connect(self.db) as db:
            await db.execute("INSERT INTO users(id,telegram_id,name) VALUES(1,111,'Fake')")
            await db.execute("INSERT INTO masters(id,name,calendar_id) VALUES(1,'Fake master','fake-calendar')")
            await db.execute("INSERT INTO services(id,master_id,name_ua,price,duration) VALUES(1,1,'Manicure',10,60),(2,1,'Pedicure',20,60)")
            await db.execute("""INSERT INTO bookings(id,client_id,master_id,service_id,client_name,date,time,end_time,total_duration,total_price,status,calendar_event_id)
                VALUES(1,1,1,1,'Fake',?,?,?,?,30,'confirmed',?)""",
                (start.date().isoformat(), start.strftime("%H:%M"), (start+timedelta(hours=2)).strftime("%H:%M"), 120, json.dumps(self.refs)))
            for i in range(2):
                s = start + timedelta(hours=i)
                await db.execute("""INSERT INTO booking_services(id,booking_id,master_id,service_id,date,start_time,end_time,position,price,duration)
                    VALUES(?,1,1,?,?,?,?,?,?,60)""",
                    (i+1, i+1, s.date().isoformat(), s.strftime("%H:%M"), (s+timedelta(hours=1)).strftime("%H:%M"), i+1, (i+1)*10))
            await db.commit()
        self.bot = AsyncMock()

    def events(self, start=None):
        start = start or self.start
        return [self.event(start+timedelta(hours=i), 60) for i in range(2)]

    @staticmethod
    def event(start, duration):
        return {"status": "confirmed", "start": {"dateTime": start.isoformat()},
                "end": {"dateTime": (start+timedelta(minutes=duration)).isoformat()}}

    async def row(self):
        return dict(await queries.get_booking_by_id(1))

    async def change(self, sql, args=()):
        async with aiosqlite.connect(self.db) as db:
            await db.execute(sql, args)
            await db.commit()

    async def reconcile(self, events):
        with patch.object(sync, "_fetch_events", return_value=events):
            return await sync.reconcile_booking(1)

    async def test_cancelled_both_no_reminder_and_slots_released(self):
        with patch.object(sync, "_fetch_events", return_value=[{"status":"cancelled"}]*2):
            self.assertFalse(await send_client_booking_reminder(self.bot, 1))
        self.assertEqual((await self.row())["status"], "cancelled")
        self.bot.send_message.assert_not_awaited()
        self.assertEqual(len(await queries.get_busy_bookings_by_master_and_date(1, self.start.date().isoformat())), 0)

    async def test_move_same_day_updates_reminder_and_segments(self):
        target = self.start.replace(hour=17 if self.start.hour != 17 else 15, minute=0)
        self.assertTrue(await self.reconcile(self.events(target)))
        b, segs = await sync.snapshot(1)
        self.assertEqual(b["time"], target.strftime("%H:%M"))
        self.assertEqual(segs[1]["start_time"], (target+timedelta(hours=1)).strftime("%H:%M"))
        self.assertEqual(b["total_price"], 30)

    async def test_move_other_day_resets_sent(self):
        await self.change("UPDATE bookings SET reminder_sent=1 WHERE id=1")
        target = self.start + timedelta(days=2)
        self.assertTrue(await self.reconcile(self.events(target)))
        b, _ = await sync.snapshot(1)
        self.assertEqual(b["date"], target.date().isoformat())
        self.assertEqual(b["reminder_sent"], 0)

    async def test_periodic_finds_move_outside_original_24h(self):
        target = self.start + timedelta(days=3)
        await self.change("UPDATE bookings SET date=? WHERE id=1", (target.date().isoformat(),))
        with patch.object(sync, "_fetch_events", return_value=self.events()):
            await sync.reconcile_upcoming(datetime.now(TZ))
        self.assertEqual((await self.row())["date"], self.start.date().isoformat())

    async def test_reminder_uses_new_time_once(self):
        target = self.start + timedelta(minutes=10)
        with patch.object(sync, "_fetch_events", return_value=self.events(target)):
            results = await asyncio.gather(send_client_booking_reminder(self.bot, 1),
                                           send_client_booking_reminder(self.bot, 1))
        self.assertEqual(sorted(results), [False, True])
        self.assertIn(target.strftime("%H:%M"), self.bot.send_message.call_args.kwargs["text"])
        self.assertEqual((await self.row())["reminder_sent"], 1)

    async def test_future_move_outside_window_no_send(self):
        with patch.object(sync, "_fetch_events", return_value=self.events(self.start+timedelta(days=2))):
            self.assertFalse(await send_client_booking_reminder(self.bot, 1))
        self.bot.send_message.assert_not_awaited()

    async def test_partial_deletion_does_not_cancel_or_send(self):
        before = await sync.snapshot(1)
        with patch.object(sync, "_fetch_events", return_value=[self.events()[0], {"status":"cancelled"}]):
            self.assertFalse(await send_client_booking_reminder(self.bot, 1))
        self.assertEqual(before, await sync.snapshot(1))
        self.bot.send_message.assert_not_awaited()

    async def test_api_failure_no_change_or_send(self):
        before = await sync.snapshot(1)
        with patch.object(sync, "_fetch_events", side_effect=TimeoutError()):
            self.assertFalse(await send_client_booking_reminder(self.bot, 1))
        self.assertEqual(before, await sync.snapshot(1))
        self.bot.send_message.assert_not_awaited()

    async def test_resize_updates_duration_and_preserves_sent(self):
        await self.change("UPDATE bookings SET reminder_sent=1 WHERE id=1")
        events = [self.event(self.start, 30), self.event(self.start+timedelta(minutes=30), 60)]
        self.assertTrue(await self.reconcile(events))
        b, segs = await sync.snapshot(1)
        self.assertEqual(b["total_duration"], 90)
        self.assertEqual(segs[0]["duration"], 30)
        self.assertEqual(b["reminder_sent"], 1)

    async def test_overlap_rejected(self):
        before = await sync.snapshot(1)
        self.assertFalse(await self.reconcile([self.event(self.start, 60), self.event(self.start+timedelta(minutes=30), 60)]))
        self.assertEqual(before, await sync.snapshot(1))

    async def test_stable_ids_with_reverse_reference_order(self):
        refs = [dict(self.refs[1], booking_service_id=2), dict(self.refs[0], booking_service_id=1)]
        await self.change("UPDATE bookings SET calendar_event_id=? WHERE id=1", (json.dumps(refs),))
        with patch.object(sync, "_fetch_events", return_value=self.events()) as fetch:
            self.assertTrue(await sync.reconcile_booking(1))
        self.assertEqual(fetch.call_args.args[0][0]["event_id"], "a")

    async def test_no_calendar_master_reminder_still_works(self):
        await self.change("UPDATE masters SET calendar_id=NULL")
        await self.change("UPDATE bookings SET calendar_event_id='[]'")
        with patch.object(sync, "_fetch_events") as fetch:
            self.assertTrue(await send_client_booking_reminder(self.bot, 1))
        fetch.assert_not_called()

    async def test_snapshot_cannot_overwrite_concurrent_change(self):
        b, segments = await sync.snapshot(1)
        await self.change("UPDATE bookings SET status='cancelled' WHERE id=1")
        self.assertFalse(await sync._apply(b, segments, sync._plan(b, segments, self.events())))
        self.assertEqual((await self.row())["status"], "cancelled")

    async def test_atomic_bot_reschedule_replaces_refs(self):
        target = self.start + timedelta(days=2)
        refs = [{"calendar_id":"fake-calendar","event_id":"new"}]
        self.assertTrue(await queries.reschedule_client_booking(1, 111, target.date().isoformat(), target.strftime("%H:%M"), calendar_events=refs))
        row = await self.row()
        self.assertEqual(json.loads(row["calendar_event_id"]), refs)
        self.assertEqual(row["date"], target.date().isoformat())

    async def test_slot_old_date_freed_on_move(self):
        target = self.start + timedelta(days=1)
        self.assertTrue(await self.reconcile(self.events(target)))
        self.assertEqual(len(await queries.get_busy_bookings_by_master_and_date(1, self.start.date().isoformat())), 0)

    async def test_bot_reschedule_google_failure_keeps_original(self):
        from handlers.user import my_bookings as handler
        target = self.start + timedelta(days=2)
        original = self.start + timedelta(days=1, hours=1)
        await self.reconcile(self.events(original))
        before = await sync.snapshot(1)
        callback = SimpleNamespace(from_user=SimpleNamespace(id=111), answer=AsyncMock(), bot=self.bot)
        state = AsyncMock()
        state.get_data.return_value = {
            "reschedule_booking_id": 1, "reschedule_new_date": target.date().isoformat(),
            "reschedule_new_time": target.strftime("%H:%M"), "reschedule_master_id": 1,
            "old_date": original.date().isoformat(), "old_time": original.strftime("%H:%M"),
            "old_calendar_event_id": before[0]["calendar_event_id"]
        }
        # The first new event succeeds; Google fails creating the second.
        with patch.object(sync, "_fetch_events", return_value=self.events(original)), \
             patch.object(handler, "get_available_times", AsyncMock(return_value=[target.strftime("%H:%M")])), \
             patch.object(handler, "create_calendar_event", side_effect=[{"id":"new-a"}, TimeoutError()]), \
             patch.object(handler, "delete_calendar_event", return_value=True) as delete:
            await handler.reschedule_confirm_handler(callback, state)
        self.assertEqual(before, await sync.snapshot(1))
        delete.assert_called_once_with(calendar_id="fake-calendar", event_id="new-a")
        callback.answer.assert_awaited_once()

    async def test_split_date_blocks_reminder_without_mutation(self):
        before = await sync.snapshot(1)
        events = [self.event(self.start, 60), self.event(self.start+timedelta(days=1), 60)]
        self.assertFalse(await self.reconcile(events))
        self.assertEqual(before, await sync.snapshot(1))

    async def test_cancelled_local_booking_cannot_send(self):
        await self.change("UPDATE bookings SET status='cancelled' WHERE id=1")
        with patch.object(sync, "_fetch_events") as fetch:
            self.assertFalse(await send_client_booking_reminder(self.bot, 1))
        fetch.assert_not_called()
        self.bot.send_message.assert_not_awaited()

    async def test_bad_linkage_does_not_send(self):
        await self.change("UPDATE bookings SET calendar_event_id='[]'")
        self.assertFalse(await send_client_booking_reminder(self.bot, 1))
        self.bot.send_message.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
