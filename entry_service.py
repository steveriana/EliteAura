"""
Entry (gate) operations for Elite Aura.

Used by the Entry Officer scanner: check tickets in, refuse duplicates,
undo a mistaken check-in, search guests, and keep a full scan log.
"""

from database import sqlite3
from datetime import datetime, timedelta, timezone

# Kenya is UTC+3 all year (no daylight saving).
KENYA_TZ = timezone(timedelta(hours=3), "EAT")

_TICKET_QUERY = """
    SELECT
        tickets.id,
        tickets.ticket_number,
        tickets.status,
        users.full_name,
        users.phone,
        event.event_name,
        event.event_date,
        event.start_time,
        event.end_time,
        event.venue,
        check_ins.checked_in_at,
        staff.full_name AS checked_in_by
    FROM tickets
    JOIN users ON users.id = tickets.user_id
    JOIN payments ON payments.id = tickets.payment_id
    LEFT JOIN event ON event.id = COALESCE(
        payments.event_id,
        (
            SELECT registrations.event_id
            FROM registrations
            WHERE registrations.user_id = tickets.user_id
            ORDER BY registrations.id DESC
            LIMIT 1
        )
    )
    LEFT JOIN check_ins ON check_ins.ticket_id = tickets.id
    LEFT JOIN staff ON staff.id = check_ins.checked_in_by
"""


# -----------------------------------
# HELPERS
# -----------------------------------

def today_in_kenya():
    return datetime.now(KENYA_TZ).date().isoformat()


def format_eat(timestamp):
    """Turn a stored UTC timestamp into a short Kenya-time label."""

    if not timestamp:
        return ""

    text = str(timestamp).replace("T", " ")[:19]

    try:
        moment = datetime.strptime(text, "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return str(timestamp)

    local = moment.replace(tzinfo=timezone.utc).astimezone(KENYA_TZ)

    if local.date() == datetime.now(KENYA_TZ).date():
        return local.strftime("%H:%M")

    return local.strftime("%d %b %H:%M")


def _mask_phone(phone):
    phone = str(phone or "")
    return ("•••" + phone[-3:]) if len(phone) >= 3 else ""


def _ticket_info(row):
    return {
        "ticket_id": row["id"],
        "ticket_number": row["ticket_number"],
        "holder": row["full_name"],
        "phone": _mask_phone(row["phone"]),
        "event": row["event_name"] or "",
        "event_date": row["event_date"] or "",
        "start_time": row["start_time"] or "",
        "end_time": row["end_time"] or "",
        "venue": row["venue"] or "",
        "checked_in_at": format_eat(row["checked_in_at"]),
        "checked_in_by": row["checked_in_by"] or "",
    }


def _find_ticket(connection, code):
    """Find a ticket by QR token or by printed ticket number."""

    return connection.execute(
        _TICKET_QUERY + """
        WHERE tickets.qr_token = ?
           OR UPPER(tickets.ticket_number) = UPPER(?)
        LIMIT 1
        """,
        (code, code)
    ).fetchone()


def _log_scan(connection, ticket_id, code, staff_id, result, note=None):
    label = code if ticket_id else (code[:6] + "…" if len(code) > 6 else code)

    connection.execute(
        """
        INSERT INTO ticket_scans (
            ticket_id, scanned_code, staff_id, result, note
        )
        VALUES (?, ?, ?, ?, ?)
        """,
        (ticket_id, label if not ticket_id else None, staff_id, result, note)
    )


def _log_activity(connection, staff_id, action, description):
    connection.execute(
        """
        INSERT INTO activity_logs (staff_id, action, description)
        VALUES (?, ?, ?)
        """,
        (staff_id, action, description[:300])
    )


def ticket_details(connection, ticket_id):
    """Event and holder details for one ticket (used by the ticket page)."""

    row = connection.execute(
        _TICKET_QUERY + " WHERE tickets.id = ? LIMIT 1",
        (ticket_id,)
    ).fetchone()

    return _ticket_info(row) if row else None


def pretty_date(value):
    try:
        return datetime.strptime(value, "%Y-%m-%d").strftime("%d %B %Y").lstrip("0")
    except (TypeError, ValueError):
        return value or ""


def pretty_time(value):
    try:
        return datetime.strptime(value, "%H:%M").strftime("%I:%M %p").lstrip("0")
    except (TypeError, ValueError):
        return value or ""


def pretty_range(start, end):
    return " – ".join(pretty_time(value) for value in (start, end) if value)


def event_has_ended(event_date, event_end_time=None, now=None):
    """Check an event's local EAT end time, defaulting to end of day."""
    try:
        day = str(event_date)[:10]
        end = datetime.fromisoformat(f"{day}T{event_end_time or '23:59'}")
    except (TypeError, ValueError):
        return False
    return (now or datetime.now(KENYA_TZ)) > end.replace(tzinfo=KENYA_TZ)


# -----------------------------------
# CHECK A TICKET IN
# -----------------------------------

def scan_ticket(connection, code, staff_id, force=False):
    """
    Check one ticket in.

    status is one of:
      checked_in   admitted
      already_used ticket was checked in before
      cancelled    ticket was cancelled
      invalid      code not recognised
      wrong_date   event is not today (needs_force True; admit with force)
    """

    code = (code or "").strip()

    if not code or len(code) > 200:
        return {
            "status": "invalid",
            "message": "No ticket code was read. Try again."
        }

    try:
        connection.execute("BEGIN IMMEDIATE")

        row = _find_ticket(connection, code)

        if row is None:
            _log_scan(connection, None, code, staff_id, "invalid")
            connection.commit()
            return {
                "status": "invalid",
                "message": "Ticket not recognised. Do not admit."
            }

        info = _ticket_info(row)

        if row["status"] != "active":
            _log_scan(connection, row["id"], code, staff_id, "cancelled")
            connection.commit()
            return {
                "status": "cancelled",
                "message": "This ticket was cancelled. Do not admit.",
                "ticket": info
            }

        on_hold = connection.execute(
            """
            SELECT 1
            FROM refund_tickets
            JOIN refund_requests
              ON refund_requests.id = refund_tickets.refund_request_id
            WHERE refund_tickets.ticket_id = ?
              AND refund_requests.status IN ('pending', 'reviewed', 'approved', 'processed')
            LIMIT 1
            """,
            (row["id"],)
        ).fetchone()

        if on_hold:
            _log_scan(connection, row["id"], code, staff_id, "refund_hold")
            connection.commit()
            return {
                "status": "refund_hold",
                "message": "A refund was requested for this ticket. Do not admit.",
                "ticket": info
            }

        if row["checked_in_at"]:
            _log_scan(connection, row["id"], code, staff_id, "already_used")
            connection.commit()
            return {
                "status": "already_used",
                "message": (
                    f"Already checked in at {info['checked_in_at']}"
                    + (f" by {info['checked_in_by']}" if info["checked_in_by"] else "")
                    + "."
                ),
                "ticket": info
            }

        wrong_date = bool(row["event_date"]) and row["event_date"] != today_in_kenya()

        if wrong_date and not force:
            _log_scan(
                connection, row["id"], code, staff_id, "wrong_date",
                f"event date {row['event_date']}"
            )
            connection.commit()
            return {
                "status": "wrong_date",
                "needs_force": True,
                "message": (
                    f"This ticket is for {row['event_date']}, not today."
                ),
                "ticket": info
            }

        connection.execute(
            """
            INSERT INTO check_ins (ticket_id, checked_in_by)
            VALUES (?, ?)
            """,
            (row["id"], staff_id)
        )

        note = "admitted on a different date (override)" if wrong_date else None
        _log_scan(connection, row["id"], code, staff_id, "checked_in", note)

        if wrong_date:
            _log_activity(
                connection, staff_id, "ticket_date_override",
                f"{row['ticket_number']} admitted although event date is "
                f"{row['event_date']}"
            )

        connection.commit()

        refreshed = _find_ticket(connection, code)
        return {
            "status": "checked_in",
            "message": "Welcome! Ticket verified.",
            "ticket": _ticket_info(refreshed) if refreshed else info
        }

    except sqlite3.IntegrityError:
        connection.rollback()
        return {
            "status": "already_used",
            "message": "Ticket has already been checked in."
        }

    except sqlite3.Error:
        connection.rollback()
        return {
            "status": "error",
            "message": "Could not record the check-in. Try again."
        }


# -----------------------------------
# UNDO A CHECK-IN
# -----------------------------------

def undo_check_in(connection, ticket_id, staff_id, reason):
    reason = (reason or "").strip()

    if len(reason) < 3:
        return {
            "success": False,
            "message": "Give a short reason (at least 3 letters)."
        }

    if len(reason) > 200:
        reason = reason[:200]

    try:
        connection.execute("BEGIN IMMEDIATE")

        row = connection.execute(
            _TICKET_QUERY + " WHERE tickets.id = ? LIMIT 1",
            (ticket_id,)
        ).fetchone()

        if row is None or not row["checked_in_at"]:
            connection.rollback()
            return {
                "success": False,
                "message": "That ticket is not checked in."
            }

        connection.execute(
            "DELETE FROM check_ins WHERE ticket_id = ?",
            (ticket_id,)
        )

        _log_scan(
            connection, ticket_id, row["ticket_number"], staff_id,
            "undone", reason
        )
        _log_activity(
            connection, staff_id, "ticket_checkin_undone",
            f"{row['ticket_number']}: {reason}"
        )
        connection.commit()

        return {
            "success": True,
            "message": f"Check-in undone for {row['full_name']}."
        }

    except sqlite3.Error:
        connection.rollback()
        return {
            "success": False,
            "message": "Could not undo the check-in. Try again."
        }


# -----------------------------------
# SEARCH, STATS AND LOG
# -----------------------------------

def search_tickets(connection, query, limit=8):
    query = (query or "").strip()

    if len(query) < 2 or len(query) > 60:
        return []

    escaped = (
        query.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    )
    pattern = f"%{escaped}%"

    rows = connection.execute(
        _TICKET_QUERY + """
        WHERE users.full_name LIKE ? ESCAPE '\\'
           OR users.phone LIKE ? ESCAPE '\\'
           OR users.email LIKE ? ESCAPE '\\'
           OR tickets.ticket_number LIKE ? ESCAPE '\\'
        ORDER BY users.full_name
        LIMIT ?
        """,
        (pattern, pattern, pattern, pattern, limit)
    ).fetchall()

    results = []

    for row in rows:
        info = _ticket_info(row)
        info["status"] = row["status"]
        info["checked_in"] = bool(row["checked_in_at"])
        results.append(info)

    return results


def entry_stats(connection):
    sold = connection.execute(
        "SELECT COUNT(*) AS n FROM tickets WHERE status = 'active'"
    ).fetchone()["n"]

    admitted = connection.execute(
        """
        SELECT COUNT(*) AS n
        FROM check_ins
        JOIN tickets ON tickets.id = check_ins.ticket_id
        WHERE tickets.status = 'active'
        """
    ).fetchone()["n"]

    return {
        "sold": sold,
        "admitted": admitted,
        "remaining": max(sold - admitted, 0),
    }


def recent_scans(connection, limit=15):
    rows = connection.execute(
        """
        SELECT
            ticket_scans.id,
            ticket_scans.ticket_id,
            ticket_scans.scanned_code,
            ticket_scans.result,
            ticket_scans.note,
            ticket_scans.created_at,
            tickets.ticket_number,
            users.full_name AS holder,
            staff.full_name AS officer,
            (
                SELECT COUNT(*) FROM check_ins
                WHERE check_ins.ticket_id = ticket_scans.ticket_id
            ) AS currently_checked_in
        FROM ticket_scans
        LEFT JOIN tickets ON tickets.id = ticket_scans.ticket_id
        LEFT JOIN users ON users.id = tickets.user_id
        LEFT JOIN staff ON staff.id = ticket_scans.staff_id
        ORDER BY ticket_scans.id DESC
        LIMIT ?
        """,
        (limit,)
    ).fetchall()

    return [
        {
            "ticket_id": row["ticket_id"],
            "ticket_number": row["ticket_number"] or row["scanned_code"] or "Unknown",
            "holder": row["holder"] or "Unknown ticket",
            "result": row["result"],
            "note": row["note"] or "",
            "officer": row["officer"] or "",
            "time": format_eat(row["created_at"]),
            "can_undo": (
                row["result"] == "checked_in"
                and bool(row["currently_checked_in"])
            ),
        }
        for row in rows
    ]


def snapshot(connection):
    return {
        "stats": entry_stats(connection),
        "recent": recent_scans(connection),
    }
