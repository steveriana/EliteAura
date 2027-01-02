"""Finance Officer console and Registration Officer overview."""

import csv
import io
from datetime import datetime, timezone

from flask import (
    Response, flash, redirect, render_template, request, url_for,
)

from auth_helpers import (
    get_authenticated_staff, get_csrf_token, get_staff_role, validate_csrf,
)
from database import get_connection
from entry_service import format_eat, pretty_date
from refunds import (
    decide_request, process_request, review_request, STATUS_TEXT,
)

PER_PAGE = 25


def _safe_cell(value):
    """Stop spreadsheet formula injection in CSV exports."""

    text = "" if value is None else str(value)

    if text[:1] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + text

    return text


def _csv_response(filename, header, rows):
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(header)

    for row in rows:
        writer.writerow([_safe_cell(cell) for cell in row])

    return Response(
        buffer.getvalue(),
        mimetype="text/csv",
        headers={"Content-Disposition": f"attachment; filename={filename}"},
    )


def _log(connection, staff_id, action, description=""):
    connection.execute(
        "INSERT INTO activity_logs (staff_id, action, description) VALUES (?, ?, ?)",
        (staff_id, action, description[:300]),
    )


def _int(value, default=0):
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def register_finance_routes(app):

    # -----------------------------------
    # ACCESS
    # -----------------------------------

    def _access(allowed):
        staff = get_authenticated_staff()

        if staff is None:
            return None, None, redirect(url_for("staff_login"))

        role = get_staff_role(staff["id"])

        if role not in allowed:
            flash("You are not authorized to open that page.")
            return None, None, redirect(url_for("staff_dashboard"))

        return staff, role, None

    def _finance():
        return _access(("Finance Officer", "Super Admin"))

    def _render(template, staff, role, **context):
        return render_template(
            template, staff=staff, staff_role=role,
            csrf_token=get_csrf_token(), **context
        )

    # -----------------------------------
    # FINANCIAL FIGURES
    # -----------------------------------

    def event_financials(connection, event):
        eid = event["id"]

        def one(query, *params):
            return connection.execute(query, params).fetchone()[0] or 0

        gross = one(
            "SELECT SUM(amount) FROM payments WHERE event_id = ? AND status IN ('verified','refunded')",
            eid,
        )
        refunded = one(
            "SELECT SUM(amount) FROM refund_requests WHERE event_id = ? AND status = 'processed'",
            eid,
        )
        awaiting_payout = one(
            "SELECT SUM(amount) FROM refund_requests WHERE event_id = ? AND status = 'approved'",
            eid,
        )
        under_review = one(
            "SELECT SUM(amount) FROM refund_requests WHERE event_id = ? AND status IN ('pending','reviewed')",
            eid,
        )
        pending = one(
            "SELECT SUM(amount) FROM payments WHERE event_id = ? AND status = 'pending' "
            "AND checkout_request_id IS NOT NULL",
            eid,
        )
        sold = one("SELECT COUNT(*) FROM tickets WHERE event_id = ? AND status = 'active'", eid)
        net = gross - refunded
        expected_full = float(event["ticket_price"]) * int(event["capacity"])

        return {
            "event": event,
            "sold": sold,
            "capacity": event["capacity"],
            "gross": gross,
            "refunded": refunded,
            "awaiting_payout": awaiting_payout,
            "under_review": under_review,
            "net": net,
            "pending": pending,
            "expected_full": expected_full,
            "to_collect": max(expected_full - net, 0),
        }

    def reconcile(connection, event_id=None):
        """Find places where money, tickets and refunds do not agree."""

        issues = []
        scope = "AND payments.event_id = :e" if event_id else ""
        params = {"e": event_id}

        for row in connection.execute(
            f"""
            SELECT payments.id, users.full_name, payments.quantity,
                   (SELECT COUNT(*) FROM tickets WHERE payment_id = payments.id) AS made
            FROM payments JOIN users ON users.id = payments.user_id
            WHERE payments.status IN ('verified', 'refunded')
              AND payments.quantity > (SELECT COUNT(*) FROM tickets WHERE payment_id = payments.id)
              {scope}
            """,
            params,
        ).fetchall():
            issues.append({
                "kind": "Paid but tickets missing",
                "payment_id": row["id"],
                "detail": f"{row['full_name']} paid for {row['quantity']} ticket(s) but only {row['made']} were issued.",
            })

        for row in connection.execute(
            f"""
            SELECT payments.id, users.full_name, payments.status
            FROM tickets
            JOIN payments ON payments.id = tickets.payment_id
            JOIN users ON users.id = tickets.user_id
            WHERE tickets.status = 'active' AND payments.status NOT IN ('verified')
              {scope}
            GROUP BY payments.id
            """,
            params,
        ).fetchall():
            issues.append({
                "kind": "Ticket without a verified payment",
                "payment_id": row["id"],
                "detail": f"{row['full_name']} holds an active ticket but the payment is '{row['status']}'.",
            })

        for row in connection.execute(
            f"""
            SELECT payments.id, users.full_name, payments.amount, payments.quantity, payments.unit_price
            FROM payments JOIN users ON users.id = payments.user_id
            WHERE payments.status IN ('verified','refunded')
              AND payments.unit_price IS NOT NULL
              AND ABS(payments.amount - payments.unit_price * payments.quantity) > 0.5
              {scope}
            """,
            params,
        ).fetchall():
            issues.append({
                "kind": "Amount does not match price × tickets",
                "payment_id": row["id"],
                "detail": f"{row['full_name']}: KSh {row['amount']:.0f} paid, expected KSh {row['unit_price'] * row['quantity']:.0f}.",
            })

        for row in connection.execute(
            f"""
            SELECT payments.id, users.full_name, payments.amount, payments.created_at
            FROM payments JOIN users ON users.id = payments.user_id
            WHERE payments.status = 'pending'
              AND payments.checkout_request_id IS NOT NULL
              AND payments.created_at < datetime('now', '-30 minutes')
              {scope}
            """,
            params,
        ).fetchall():
            issues.append({
                "kind": "Stuck pending payment",
                "payment_id": row["id"],
                "detail": f"{row['full_name']}: KSh {row['amount']:.0f} still pending since {row['created_at']} UTC. Ask the guest to tap “Check payment status”.",
            })

        for row in connection.execute(
            """
            SELECT refund_requests.id, refund_requests.payment_id, users.full_name
            FROM refund_requests JOIN users ON users.id = refund_requests.user_id
            WHERE refund_requests.status IN ('pending', 'reviewed')
              AND refund_requests.requested_at < datetime('now', '-3 days')
            """
        ).fetchall():
            issues.append({
                "kind": "Refund request waiting over 3 days",
                "payment_id": row["payment_id"],
                "detail": f"{row['full_name']}'s refund request #{row['id']} has not been decided.",
            })

        events = connection.execute(
            "SELECT * FROM event" + (" WHERE id = ?" if event_id else ""),
            (event_id,) if event_id else (),
        ).fetchall()

        for event in events:
            figures = event_financials(connection, event)
            ticket_value = connection.execute(
                """
                SELECT COALESCE(SUM(payments.unit_price), 0)
                FROM tickets JOIN payments ON payments.id = tickets.payment_id
                WHERE tickets.event_id = ? AND tickets.status = 'active'
                """,
                (event["id"],),
            ).fetchone()[0]
            difference = figures["net"] - figures["awaiting_payout"] - ticket_value

            if abs(difference) > 0.5:
                issues.append({
                    "kind": "Event revenue does not reconcile",
                    "payment_id": None,
                    "detail": (
                        f"{event['event_name']}: money kept KSh {figures['net'] - figures['awaiting_payout']:.0f} "
                        f"vs value of active tickets KSh {ticket_value:.0f} (difference KSh {difference:.0f})."
                    ),
                })

        return issues

    # -----------------------------------
    # PAYMENT AND GUEST LISTS
    # -----------------------------------

    def _payment_filter(event_id, status, query):
        where, params = [], []

        if event_id:
            where.append("payments.event_id = ?")
            params.append(event_id)

        if status in ("verified", "pending", "failed", "refunded", "rejected"):
            where.append("payments.status = ?")
            params.append(status)

        if query:
            escaped = query.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            where.append(
                "(users.full_name LIKE ? ESCAPE '\\' OR users.phone LIKE ? ESCAPE '\\' "
                "OR payments.mpesa_receipt LIKE ? ESCAPE '\\' OR payments.phone_number LIKE ? ESCAPE '\\')"
            )
            params += [f"%{escaped}%"] * 4

        return ("WHERE " + " AND ".join(where)) if where else "", params

    def payment_rows(connection, event_id, status, query, limit=None, offset=0):
        where, params = _payment_filter(event_id, status, query)
        sql = f"""
            SELECT payments.id, payments.amount, payments.quantity, payments.status,
                   payments.mpesa_receipt, payments.created_at, payments.verified_at,
                   payments.disputed, payments.phone_number,
                   users.full_name, users.phone, users.profile_photo, users.deleted_at,
                   event.event_name,
                   (SELECT GROUP_CONCAT(ticket_number, ', ') FROM tickets
                    WHERE payment_id = payments.id) AS ticket_numbers,
                   (SELECT status FROM refund_requests WHERE payment_id = payments.id
                    ORDER BY id DESC LIMIT 1) AS refund_status
            FROM payments
            JOIN users ON users.id = payments.user_id
            LEFT JOIN event ON event.id = payments.event_id
            {where}
            ORDER BY payments.id DESC
        """

        if limit is not None:
            sql += " LIMIT ? OFFSET ?"
            params = params + [limit, offset]

        return connection.execute(sql, params).fetchall()

    def payment_count(connection, event_id, status, query):
        where, params = _payment_filter(event_id, status, query)
        return connection.execute(
            f"SELECT COUNT(*) FROM payments JOIN users ON users.id = payments.user_id {where}",
            params,
        ).fetchone()[0]

    def guest_rows(connection, event_id, state, limit=None, offset=0):
        where, params = [], []

        if event_id:
            where.append("registrations.event_id = ?")
            params.append(event_id)

        base = """
            FROM registrations
            JOIN users ON users.id = registrations.user_id
            JOIN event ON event.id = registrations.event_id
        """
        having = ""

        if state == "paid":
            having = "WHERE paid_amount > 0"
        elif state == "unpaid":
            having = "WHERE paid_amount = 0"

        inner = f"""
            SELECT users.id AS user_id, users.full_name, users.phone, users.profile_photo,
                   event.event_name,
                   COALESCE((SELECT SUM(amount) FROM payments
                             WHERE payments.user_id = users.id AND payments.event_id = event.id
                               AND payments.status = 'verified'), 0) AS paid_amount,
                   (SELECT COUNT(*) FROM tickets WHERE tickets.user_id = users.id
                    AND tickets.event_id = event.id AND tickets.status = 'active') AS tickets,
                   (SELECT GROUP_CONCAT(ticket_number, ', ') FROM tickets
                    WHERE tickets.user_id = users.id AND tickets.event_id = event.id
                      AND tickets.status = 'active') AS ticket_numbers,
                   (SELECT status FROM payments WHERE payments.user_id = users.id
                    AND payments.event_id = event.id ORDER BY id DESC LIMIT 1) AS last_attempt
            {base}
            {("WHERE " + " AND ".join(where)) if where else ""}
        """
        sql = f"SELECT * FROM ({inner}) {having} ORDER BY full_name"

        if limit is not None:
            sql += " LIMIT ? OFFSET ?"
            params = params + [limit, offset]

        return connection.execute(sql, params).fetchall(), inner, having, params

    # -----------------------------------
    # FINANCE DASHBOARD
    # -----------------------------------

    @app.route("/staff/finance-summary")
    def finance_summary():
        staff, role, redirect_response = _finance()

        if redirect_response:
            return redirect_response

        event_id = _int(request.args.get("event"))
        status = request.args.get("status", "")
        guests_state = request.args.get("guests", "all")
        query = request.args.get("q", "").strip()[:60]
        pp = max(1, _int(request.args.get("pp"), 1))
        gp = max(1, _int(request.args.get("gp"), 1))

        connection = get_connection()

        try:
            events = connection.execute(
                "SELECT * FROM event ORDER BY archived_at IS NOT NULL, event_date DESC, id DESC"
            ).fetchall()

            scoped = [e for e in events if (not event_id or e["id"] == event_id)]
            figures = [event_financials(connection, e) for e in scoped]

            totals = {
                key: sum(f[key] for f in figures)
                for key in ("sold", "capacity", "gross", "refunded", "net", "pending",
                            "awaiting_payout", "under_review", "expected_full", "to_collect")
            }

            payments = payment_rows(connection, event_id, status, query, PER_PAGE, (pp - 1) * PER_PAGE)
            payments_total = payment_count(connection, event_id, status, query)

            guests, inner, having, params = guest_rows(
                connection, event_id, guests_state, PER_PAGE, (gp - 1) * PER_PAGE
            )
            guests_total = connection.execute(
                f"SELECT COUNT(*) FROM (SELECT * FROM ({inner}) {having})",
                params[:-2],
            ).fetchone()[0]

            issues = reconcile(connection, event_id or None)

            disputes = connection.execute(
                """
                SELECT payment_disputes.*, users.full_name, payments.amount
                FROM payment_disputes
                JOIN payments ON payments.id = payment_disputes.payment_id
                JOIN users ON users.id = payments.user_id
                WHERE payment_disputes.status = 'open'
                ORDER BY payment_disputes.id DESC
                """
            ).fetchall()

            refund_counts = {
                row["status"]: row["n"]
                for row in connection.execute(
                    "SELECT status, COUNT(*) AS n FROM refund_requests GROUP BY status"
                ).fetchall()
            }

        finally:
            connection.close()

        return _render(
            "finance_summary.html", staff, role,
            events=events, figures=figures, totals=totals,
            payments=payments, payments_total=payments_total,
            payments_pages=max(1, -(-payments_total // PER_PAGE)), pp=pp,
            guests=guests, guests_total=guests_total,
            guests_pages=max(1, -(-guests_total // PER_PAGE)), gp=gp,
            issues=issues, disputes=disputes, refund_counts=refund_counts,
            event_id=event_id, status=status, guests_state=guests_state, query=query,
        )

    # -----------------------------------
    # CSV REPORTS
    # -----------------------------------

    @app.route("/staff/finance/export/<kind>.csv")
    def finance_export(kind):
        staff, role, redirect_response = _finance()

        if redirect_response:
            return redirect_response

        event_id = _int(request.args.get("event"))
        connection = get_connection()

        try:
            if kind == "payments":
                rows = payment_rows(
                    connection, event_id, request.args.get("status", ""),
                    request.args.get("q", "").strip()[:60],
                )
                response = _csv_response(
                    "payments.csv",
                    ["Guest", "Phone", "Event", "Tickets", "Ticket numbers", "Amount (KSh)",
                     "Status", "M-Pesa receipt", "Paid on", "Refund", "Disputed"],
                    [[r["full_name"], r["phone"], r["event_name"], r["quantity"],
                      r["ticket_numbers"] or "", f"{r['amount']:.0f}", r["status"],
                      r["mpesa_receipt"] or "", r["verified_at"] or r["created_at"],
                      r["refund_status"] or "", "yes" if r["disputed"] else ""]
                     for r in rows],
                )

            elif kind == "guests":
                rows = guest_rows(connection, event_id, request.args.get("guests", "all"))[0]
                response = _csv_response(
                    "guest-payment-status.csv",
                    ["Guest", "Phone", "Event", "Ticket numbers", "Tickets", "Amount paid (KSh)", "Status"],
                    [[r["full_name"], r["phone"], r["event_name"], r["ticket_numbers"] or "",
                      r["tickets"], f"{r['paid_amount']:.0f}",
                      "Paid" if r["paid_amount"] > 0 else "Not yet paid"]
                     for r in rows],
                )

            elif kind == "refunds":
                rows = connection.execute(
                    """
                    SELECT refund_requests.*, users.full_name, users.phone, event.event_name
                    FROM refund_requests
                    JOIN users ON users.id = refund_requests.user_id
                    LEFT JOIN event ON event.id = refund_requests.event_id
                    ORDER BY refund_requests.id DESC
                    """
                ).fetchall()
                response = _csv_response(
                    "refunds.csv",
                    ["Request", "Guest", "Phone", "Event", "Type", "Tickets", "Amount (KSh)",
                     "Status", "Requested", "Payout reference", "Paid on"],
                    [[r["id"], r["full_name"], r["phone"], r["event_name"], r["request_type"],
                      r["ticket_count"], f"{r['amount']:.0f}", r["status"], r["requested_at"],
                      r["payout_reference"] or "", r["processed_at"] or ""]
                     for r in rows],
                )

            elif kind == "reconciliation":
                response = _csv_response(
                    "reconciliation.csv",
                    ["Issue", "Payment", "Details"],
                    [[i["kind"], i["payment_id"] or "", i["detail"]]
                     for i in reconcile(connection, event_id or None)],
                )

            else:
                flash("Unknown report.")
                return redirect(url_for("finance_summary"))

            _log(connection, staff["id"], "finance_export", kind)
            connection.commit()
            return response

        finally:
            connection.close()

    # -----------------------------------
    # DISPUTES
    # -----------------------------------

    @app.route("/staff/finance/dispute", methods=["POST"])
    def payment_dispute_open():
        staff, role, redirect_response = _finance()

        if redirect_response:
            return redirect_response

        if not validate_csrf():
            return redirect(url_for("finance_summary"))

        payment_id = _int(request.form.get("payment_id"))
        reason = request.form.get("reason", "").strip()[:300]

        if len(reason) < 5:
            flash("Describe the dispute (at least 5 characters).")
            return redirect(url_for("finance_summary"))

        connection = get_connection()

        try:
            if connection.execute("SELECT 1 FROM payments WHERE id = ?", (payment_id,)).fetchone() is None:
                flash("Payment not found.")
            else:
                connection.execute(
                    "INSERT INTO payment_disputes (payment_id, raised_by, reason) VALUES (?, ?, ?)",
                    (payment_id, staff["id"], reason),
                )
                connection.execute("UPDATE payments SET disputed = 1 WHERE id = ?", (payment_id,))
                _log(connection, staff["id"], "dispute_opened", f"payment #{payment_id}")
                connection.commit()
                flash("Dispute recorded.")
        finally:
            connection.close()

        return redirect(url_for("finance_summary") + "#disputes")

    @app.route("/staff/finance/dispute/<int:dispute_id>/resolve", methods=["POST"])
    def payment_dispute_resolve(dispute_id):
        staff, role, redirect_response = _finance()

        if redirect_response:
            return redirect_response

        if not validate_csrf():
            return redirect(url_for("finance_summary"))

        resolution = request.form.get("resolution", "").strip()[:300]

        if len(resolution) < 3:
            flash("Write how the dispute was resolved.")
            return redirect(url_for("finance_summary") + "#disputes")

        connection = get_connection()

        try:
            row = connection.execute(
                "SELECT * FROM payment_disputes WHERE id = ? AND status = 'open'", (dispute_id,)
            ).fetchone()

            if row is None:
                flash("That dispute is not open.")
            else:
                connection.execute(
                    """
                    UPDATE payment_disputes
                    SET status = 'resolved', resolution = ?, resolved_by = ?,
                        resolved_at = CURRENT_TIMESTAMP
                    WHERE id = ?
                    """,
                    (resolution, staff["id"], dispute_id),
                )
                still_open = connection.execute(
                    "SELECT COUNT(*) FROM payment_disputes WHERE payment_id = ? AND status = 'open'",
                    (row["payment_id"],),
                ).fetchone()[0]

                if not still_open:
                    connection.execute("UPDATE payments SET disputed = 0 WHERE id = ?", (row["payment_id"],))

                _log(connection, staff["id"], "dispute_resolved", f"payment #{row['payment_id']}")
                connection.commit()
                flash("Dispute resolved.")
        finally:
            connection.close()

        return redirect(url_for("finance_summary") + "#disputes")

    # -----------------------------------
    # REFUND QUEUE
    # -----------------------------------

    @app.route("/staff/refunds")
    def refund_queue():
        staff, role, redirect_response = _finance()

        if redirect_response:
            return redirect_response

        status = request.args.get("status", "open")
        where, params = "", []

        if status == "open":
            where = "WHERE refund_requests.status IN ('pending','reviewed','approved')"
        elif status in ("pending", "reviewed", "approved", "processed", "rejected"):
            where = "WHERE refund_requests.status = ?"
            params = [status]

        connection = get_connection()

        try:
            requests = connection.execute(
                f"""
                SELECT refund_requests.*,
                       users.full_name, users.phone, users.profile_photo,
                       event.event_name, payments.phone_number AS paid_from,
                       payments.mpesa_receipt,
                       reviewer.full_name AS reviewer, decider.full_name AS decider,
                       payer.full_name AS payer
                FROM refund_requests
                JOIN users ON users.id = refund_requests.user_id
                JOIN payments ON payments.id = refund_requests.payment_id
                LEFT JOIN event ON event.id = refund_requests.event_id
                LEFT JOIN staff AS reviewer ON reviewer.id = refund_requests.reviewed_by
                LEFT JOIN staff AS decider ON decider.id = refund_requests.decided_by
                LEFT JOIN staff AS payer ON payer.id = refund_requests.processed_by
                {where}
                ORDER BY refund_requests.id DESC
                """,
                params,
            ).fetchall()

            summary = connection.execute(
                """
                SELECT
                    COALESCE(SUM(CASE WHEN status IN ('pending','reviewed') THEN amount END), 0) AS waiting,
                    COALESCE(SUM(CASE WHEN status = 'approved' THEN amount END), 0) AS to_pay,
                    COALESCE(SUM(CASE WHEN status = 'processed' THEN amount END), 0) AS paid
                FROM refund_requests
                """
            ).fetchone()
        finally:
            connection.close()

        return _render(
            "refund_queue.html", staff, role, requests=requests,
            summary=summary, status=status, status_text=STATUS_TEXT,
        )

    def _refund_action(action):
        staff, role, redirect_response = _finance()

        if redirect_response:
            return redirect_response

        if not validate_csrf():
            return redirect(url_for("refund_queue"))

        request_id = _int(request.form.get("request_id"))
        connection = get_connection()

        try:
            if action == "review":
                result = review_request(connection, request_id, staff["id"], request.form.get("note", ""))
            elif action == "decide":
                result = decide_request(
                    connection, request_id, staff["id"],
                    request.form.get("decision") == "approve",
                    request.form.get("note", ""),
                )
            else:
                result = process_request(connection, request_id, staff["id"], request.form.get("payout_reference", ""))
        finally:
            connection.close()

        flash(result["message"])
        return redirect(url_for("refund_queue"))

    @app.route("/staff/refunds/review", methods=["POST"])
    def refund_review():
        return _refund_action("review")

    @app.route("/staff/refunds/decide", methods=["POST"])
    def refund_decide():
        return _refund_action("decide")

    @app.route("/staff/refunds/process", methods=["POST"])
    def refund_process():
        return _refund_action("process")

    # -----------------------------------
    # REGISTRATION OFFICER
    # -----------------------------------

    def _registration_query(connection, event_id, query, limit=None, offset=0):
        where, params = ["users.deleted_at IS NULL"], []

        if event_id:
            where.append("registrations.event_id = ?")
            params.append(event_id)

        if query:
            escaped = query.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            where.append(
                "(users.full_name LIKE ? ESCAPE '\\' OR users.email LIKE ? ESCAPE '\\' "
                "OR users.phone LIKE ? ESCAPE '\\')"
            )
            params += [f"%{escaped}%"] * 3

        sql = f"""
            SELECT users.full_name, users.email, users.phone, users.profile_photo,
                   event.event_name, registrations.status, registrations.created_at,
                   (SELECT COUNT(*) FROM tickets WHERE tickets.user_id = users.id
                    AND tickets.event_id = event.id AND tickets.status = 'active') AS tickets,
                   (SELECT COUNT(*) FROM check_ins JOIN tickets ON tickets.id = check_ins.ticket_id
                    WHERE tickets.user_id = users.id AND tickets.event_id = event.id) AS checked_in
            FROM registrations
            JOIN users ON users.id = registrations.user_id
            JOIN event ON event.id = registrations.event_id
            WHERE {" AND ".join(where)}
            ORDER BY registrations.id DESC
        """

        if limit is not None:
            sql += " LIMIT ? OFFSET ?"
            params = params + [limit, offset]

        return connection.execute(sql, params).fetchall()

    @app.route("/staff/registration-overview")
    def registration_overview():
        staff, role, redirect_response = _access(("Registration Officer", "Super Admin"))

        if redirect_response:
            return redirect_response

        event_id = _int(request.args.get("event"))
        query = request.args.get("q", "").strip()[:60]
        page = max(1, _int(request.args.get("page"), 1))

        connection = get_connection()

        try:
            events = connection.execute(
                "SELECT * FROM event ORDER BY archived_at IS NOT NULL, event_date DESC"
            ).fetchall()

            stats = []

            for event in events:
                if event_id and event["id"] != event_id:
                    continue

                stats.append({
                    "event": event,
                    "registered": connection.execute(
                        "SELECT COUNT(*) FROM registrations WHERE event_id = ?", (event["id"],)
                    ).fetchone()[0],
                    "confirmed": connection.execute(
                        "SELECT COUNT(*) FROM registrations WHERE event_id = ? AND status = 'confirmed'",
                        (event["id"],),
                    ).fetchone()[0],
                    "tickets": connection.execute(
                        "SELECT COUNT(*) FROM tickets WHERE event_id = ? AND status = 'active'",
                        (event["id"],),
                    ).fetchone()[0],
                    "checked_in": connection.execute(
                        """
                        SELECT COUNT(*) FROM check_ins JOIN tickets ON tickets.id = check_ins.ticket_id
                        WHERE tickets.event_id = ?
                        """,
                        (event["id"],),
                    ).fetchone()[0],
                })

            rows = _registration_query(connection, event_id, query, PER_PAGE, (page - 1) * PER_PAGE)
            total = len(_registration_query(connection, event_id, query))
        finally:
            connection.close()

        return _render(
            "registration_overview.html", staff, role, events=events, stats=stats,
            rows=rows, total=total, page=page, pages=max(1, -(-total // PER_PAGE)),
            event_id=event_id, query=query,
        )

    @app.route("/staff/registrations.csv")
    def registration_export():
        staff, role, redirect_response = _access(("Registration Officer", "Super Admin"))

        if redirect_response:
            return redirect_response

        connection = get_connection()

        try:
            rows = _registration_query(
                connection, _int(request.args.get("event")), request.args.get("q", "").strip()[:60]
            )
            response = _csv_response(
                "registrations.csv",
                ["Guest", "Email", "Phone", "Event", "Registration", "Tickets", "Checked in", "Registered on"],
                [[r["full_name"], r["email"], r["phone"], r["event_name"], r["status"],
                  r["tickets"], r["checked_in"], r["created_at"]] for r in rows],
            )
            _log(connection, staff["id"], "registration_export", "")
            connection.commit()
            return response
        finally:
            connection.close()
