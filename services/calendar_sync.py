"""Read-only Google reconciliation; all local writes are atomic SQLite transactions."""
import asyncio
import json
import logging
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import aiosqlite

from database.queries import DB_NAME
from services.booking_lock import booking_lock
from services.calendar import get_calendar_service

TZ = ZoneInfo("Europe/Lisbon")
LOOKBACK_DAYS = 7
log = logging.getLogger(__name__)


async def snapshot(booking_id):
    async with aiosqlite.connect(DB_NAME) as db:
        db.row_factory = aiosqlite.Row
        booking = await (await db.execute("SELECT * FROM bookings WHERE id=?", (booking_id,))).fetchone()
        if not booking:
            return None, []
        rows = await (await db.execute("""
            SELECT bs.*, m.calendar_id FROM booking_services bs
            JOIN masters m ON m.id=bs.master_id
            WHERE bs.booking_id=? ORDER BY bs.position, bs.id
        """, (booking_id,))).fetchall()
        return dict(booking), [dict(row) for row in rows]


def _fetch_events(refs):
    service = get_calendar_service(timeout=10)
    try:
        # Discovery's HTTP transport is synchronous. Run this in a worker thread.
        return [
            service.events().get(calendarId=r["calendar_id"], eventId=r["event_id"]).execute()
            for r in refs
        ]
    finally:
        service.close()


def _local_time(part):
    dt = datetime.fromisoformat(part["dateTime"].replace("Z", "+00:00"))
    if dt.tzinfo is None:
        raise ValueError("missing timezone")
    dt = dt.astimezone(TZ)
    if dt.second or dt.microsecond:
        raise ValueError("sub-minute appointment")
    return dt


def _plan(booking, segments, events):
    """Return all intervals, or None for explicit cancellation of all events."""
    if all(e.get("status") == "cancelled" for e in events):
        return None
    if any(e.get("status") != "confirmed" for e in events):
        raise ValueError("partial cancellation or non-confirmed event")
    intervals = []
    for segment, event in zip(segments, events):
        start, end = _local_time(event["start"]), _local_time(event["end"])
        if start.date() != end.date() or end <= start:
            raise ValueError("invalid or overnight appointment")
        if intervals and (start.date() != intervals[0][1].date() or start < intervals[-1][2]):
            raise ValueError("split-date, reordered or overlapping appointment")
        intervals.append((segment, start, end))
    return intervals


async def _apply(booking, segments, intervals):
    """Compare snapshot under a write transaction; never overwrite concurrent edits."""
    async with aiosqlite.connect(DB_NAME) as db:
        db.row_factory = aiosqlite.Row
        await db.execute("BEGIN IMMEDIATE")
        current = await (await db.execute("SELECT * FROM bookings WHERE id=?", (booking["id"],))).fetchone()
        current_segments = await (await db.execute("""
            SELECT bs.*, m.calendar_id FROM booking_services bs
            JOIN masters m ON m.id=bs.master_id WHERE bs.booking_id=?
            ORDER BY bs.position, bs.id
        """, (booking["id"],))).fetchall()
        if current is None or dict(current) != booking or [dict(r) for r in current_segments] != segments:
            await db.rollback()
            return False
        if intervals is None:
            await db.execute("UPDATE bookings SET status='cancelled', reminder_sent=0 WHERE id=?", (booking["id"],))
            await db.commit()
            log.info("CALENDAR_SYNC cancelled booking_id=%s", booking["id"])
            return False
        first, last = intervals[0][1], intervals[-1][2]
        date, start, end = first.date().isoformat(), first.strftime("%H:%M"), last.strftime("%H:%M")
        duration = 0
        changed = False
        for segment, s, e in intervals:
            minutes = int((e.astimezone(timezone.utc) - s.astimezone(timezone.utc)).total_seconds() // 60)
            values = (s.date().isoformat(), s.strftime("%H:%M"), e.strftime("%H:%M"), minutes)
            duration += minutes
            if values != (segment["date"], segment["start_time"], segment["end_time"], segment["duration"]):
                changed = True
                await db.execute("UPDATE booking_services SET date=?, start_time=?, end_time=?, duration=? WHERE id=?", (*values, segment["id"]))
        if changed or (date, start, end, duration) != (booking["date"], booking["time"], booking["end_time"], booking["total_duration"]):
            # Only a new arrival date/time merits a new reminder. Other changes
            # must not resend a message that already stated the correct arrival.
            reset = (date, start) != (booking["date"], booking["time"])
            await db.execute("""
                UPDATE bookings SET date=?, time=?, end_time=?, total_duration=?,
                reminder_sent=CASE WHEN ? THEN 0 ELSE reminder_sent END WHERE id=?
            """, (date, start, end, duration, reset, booking["id"]))
            log.info("CALENDAR_SYNC updated booking_id=%s", booking["id"])
        await db.commit()
        return True


async def reconcile_booking(booking_id):
    """Caller holds booking_lock. False means no reminder may be sent."""
    booking, segments = await snapshot(booking_id)
    if not booking or booking["status"] != "confirmed":
        return False
    try:
        refs = json.loads(booking["calendar_event_id"] or "[]")
        if not refs and segments and not any(s["calendar_id"] for s in segments):
            return True  # existing bookings for masters without a calendar
        if not isinstance(refs, list) or not refs or len(refs) != len(segments):
            raise ValueError("missing or incomplete calendar linkage")
        if all("booking_service_id" in r for r in refs):
            by_id = {r["booking_service_id"]: r for r in refs}
            refs = [by_id[s["id"]] for s in segments]
        elif any("booking_service_id" in r for r in refs):
            raise ValueError("mixed linkage")
        # Old links were saved in booking_services.position order, one per service.
        # Never guess if the list is incomplete or a calendar differs.
        if len({(r["calendar_id"], r["event_id"]) for r in refs}) != len(refs):
            raise ValueError("duplicate event linkage")
        if any(not r["event_id"] or r["calendar_id"] != s["calendar_id"] for r, s in zip(refs, segments)):
            raise ValueError("calendar linkage mismatch")
        events = await asyncio.to_thread(_fetch_events, refs)
        if len(events) != len(refs):
            raise ValueError("incomplete Google response")
        intervals = _plan(booking, segments, events)
        return await _apply(booking, segments, intervals)
    except Exception as exc:
        # 404/403/429/timeouts are not proof a booking was cancelled.
        # Keep the DB intact, fail closed for reminders, retry next cycle.
        log.warning("CALENDAR_SYNC blocked booking_id=%s reason=%s", booking_id,
                    type(exc).__name__)
        return False


async def reconcile_upcoming(now):
    cutoff = (now - timedelta(days=LOOKBACK_DAYS)).date().isoformat()
    async with aiosqlite.connect(DB_NAME) as db:
        rows = await (await db.execute("""
            SELECT id FROM bookings WHERE status='confirmed' AND date>=?
            ORDER BY date, time
        """, (cutoff,))).fetchall()
    for (booking_id,) in rows:
        async with booking_lock:
            await reconcile_booking(booking_id)
