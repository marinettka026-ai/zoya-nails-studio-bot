# ZoYA Nails Studio bot

## Calendar reconciliation and reminder checks

The running bot checks linked Google events before selecting reminders on each
five-minute worker cycle, and again immediately before sending a reminder.
Confirmed records with a stored date in the future or in the last seven days
are eligible for periodic reconciliation. No historical records older than that
window are scanned automatically.

The booking and its service intervals are updated together in SQLite. An
explicit cancellation of all linked events cancels the local booking without
deleting its history. Changed arrival date/time resets the reminder flag;
duration-only updates do not. New links include the booking-service ID; old
links are matched in the original service order only if complete and consistent.

If Google is unreachable, returns a missing event or an ambiguous/partial
change (e.g. one of two events deleted, different visit dates, overlapping
procedures, or mismatched links), the bot preserves the record and skips its
reminder. Inspect logs for `CALENDAR_SYNC blocked booking_id=...` and resolve
the record with the salon. Cancellation is not inferred from permission errors.

The bot uses a single-process lock to serialize booking mutations and reminder
delivery. Keep a single running bot container. A network failure during a
Telegram send can still be ambiguous; Google and Telegram do not share a
transaction with SQLite. The code does not create exactly-once delivery across
crashes or multiple bot instances.

## Offline tests

```bash
python -m pip install -r requirements.txt
python -m unittest discover -s tests -v
python -m compileall -q .
```

Tests use temporary SQLite files and simulated Google/Telegram calls, not the
production database, real credentials or salon appointments. Run them before
deploying. For production verification, inspect logs and compare existing
booking records with Google events in read-only mode. Back up the production
database before deployment.
