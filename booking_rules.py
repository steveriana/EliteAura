"""
Booking rules shared by the web app and the payment code:
registration windows, ticket capacity and event start times.
"""

from datetime import date, datetime, time, timedelta, timezone

# Kenya is UTC+3 all year (no daylight saving).
EAT = timezone(timedelta(hours=3), "EAT")

MAX_TICKETS_PER_PURCHASE = 10


def get_registration_closing_time(event):
    """
    Registration closes at the end of the day chosen by the Super Admin
    (registration_closes_on). When none is set it closes at the end of the
    day before the event.
    """

    if not event or not event["event_date"]:
        return None

    try:
        event_date = _as_date(event["event_date"])
        closing_date = event_date - timedelta(days=1)

        custom = event["registration_closes_on"] if "registration_closes_on" in event.keys() else None

        if custom:
            closing_date = _as_date(custom)

        return datetime.combine(
            closing_date,
            time(23, 59, 59),
            tzinfo=EAT,
        )
    except (TypeError, ValueError):
        return None


def get_event_availability(connection, event, now=None):
    """
    Returns (tickets_taken, tickets_remaining, registration_closed).
    Taken = active tickets + tickets in very recent unpaid requests,
    so two guests cannot grab the last seats at the same time.
    """

    if event is None:
        return 0, 0, True

    now = now or datetime.now(EAT)

    issued = connection.execute(
        "SELECT COUNT(*) AS total FROM tickets WHERE event_id = ? AND status = 'active'",
        (event["id"],),
    ).fetchone()["total"]

    pending = connection.execute(
        """
        SELECT COALESCE(SUM(quantity), 0) AS total
        FROM payments
        WHERE event_id = ?
          AND status = 'pending'
          AND created_at >= datetime('now', '-10 minutes')
        """,
        (event["id"],),
    ).fetchone()["total"]

    sold_count = issued + pending
    remaining = max(0, event["capacity"] - sold_count)
    closing_time = get_registration_closing_time(event)
    registration_closed = (
        not event["registration_open"]
        or remaining == 0
        or closing_time is None
        or now >= closing_time
    )

    return sold_count, remaining, registration_closed


def get_upcoming_events(connection, now=None):
    """Every active event that has not started yet, soonest first."""

    now = now or datetime.now(EAT)
    rows = connection.execute(
        """
        SELECT * FROM event
        WHERE archived_at IS NULL
        ORDER BY event_date ASC, start_time ASC, id ASC
        """
    ).fetchall()

    upcoming = []

    for event in rows:
        starts = get_event_start(event)

        if starts is not None and starts < now:
            continue

        sold, remaining, closed = get_event_availability(connection, event, now)
        upcoming.append({
            "event": event,
            "sold": sold,
            "capacity": event["capacity"],
            "remaining": remaining,
            "closed": closed,
        })

    return upcoming


def get_event_start(event):
    """The moment an event begins, in Kenya time (or None)."""

    try:
        day = _as_date(event["event_date"])
        clock = time.fromisoformat(event["start_time"] or "00:00")
        return datetime.combine(day, clock, tzinfo=EAT)
    except (TypeError, ValueError):
        return None


def _as_date(value):
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    return date.fromisoformat(str(value))
