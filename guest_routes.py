"""Guest-facing pages: home, sign-up/in, booking, tickets, refunds."""

from database import sqlite3
from datetime import datetime

from flask import (
    flash, redirect, render_template, request, session, url_for,
)
from werkzeug.security import check_password_hash, generate_password_hash

from auth_helpers import get_csrf_token, validate_csrf
from booking_rules import (
    EAT, MAX_TICKETS_PER_PURCHASE, get_event_availability,
    get_registration_closing_time, get_upcoming_events,
)
from daraja import payments_ready
from database import get_connection
from entry_service import (
    format_eat, pretty_date, pretty_time, pretty_range, event_has_ended,
)
from refunds import create_refund_request, refund_state
from security import (
    clear_attempts, client_ip, looks_like_email, phone_key,
    record_attempt, safe_next, too_many_attempts,
)


def _login_required():
    return "user_id" in session


def register_guest_routes(app):

    app.jinja_env.globals["csrf_token"] = get_csrf_token

    # -----------------------------------
    # HOME
    # -----------------------------------

    @app.route("/")
    def home():
        connection = get_connection()

        try:
            events = get_upcoming_events(connection)
        finally:
            connection.close()

        featured = next((item for item in events if not item["closed"]), None)

        closing_timestamp = 0

        if featured:
            closing = get_registration_closing_time(featured["event"])
            closing_timestamp = int(closing.timestamp() * 1000) if closing else 0

        return render_template(
            "index.html",
            events=events,
            featured=featured,
            closing_timestamp=closing_timestamp,
            pretty_date=pretty_date,
            pretty_time=pretty_time,
        )

    # -----------------------------------
    # SIGN UP
    # -----------------------------------

    @app.route("/register", methods=["GET", "POST"])
    def register():
        next_url = safe_next(request.values.get("next", ""))

        if _login_required():
            return redirect(next_url or url_for("dashboard"))

        if request.method == "POST":
            if not validate_csrf():
                return redirect(url_for("register", next=next_url))

            full_name = request.form.get("full_name", "").strip()
            email = request.form.get("email", "").strip().lower()
            phone = request.form.get("phone", "").strip()
            password = request.form.get("password", "")

            if not all([full_name, email, phone, password]):
                flash("Please fill in all fields.")
            elif len(full_name) > 120:
                flash("Please use a shorter name.")
            elif not looks_like_email(email):
                flash("Enter a valid email address.")
            elif len(phone_key(phone)) != 10:
                flash("Enter a valid phone number, for example 0712345678.")
            elif len(password) < 8:
                flash("Password must contain at least 8 characters.")
            else:
                connection = get_connection()

                try:
                    taken = connection.execute(
                        "SELECT 1 FROM users WHERE email = ? OR phone = ?",
                        (email, phone),
                    ).fetchone()

                    if taken:
                        flash("Email or phone number is already registered.")
                    else:
                        connection.execute(
                            """
                            INSERT INTO users (full_name, email, phone, password_hash)
                            VALUES (?, ?, ?, ?)
                            """,
                            (full_name, email, phone, generate_password_hash(password)),
                        )
                        connection.commit()
                        flash("Account created successfully! You can now log in.")
                        return redirect(url_for("login", next=next_url))

                except sqlite3.IntegrityError:
                    connection.rollback()
                    flash("Email or phone number is already registered.")
                finally:
                    connection.close()

            return redirect(url_for("register", next=next_url))

        return render_template(
            "login.html", next_url=next_url, tab="guest", mode="signup",
            can_register_staff=False,
        )

    # -----------------------------------
    # SIGN IN
    # -----------------------------------

    @app.route("/login", methods=["GET", "POST"])
    def login():
        next_url = safe_next(request.values.get("next", ""))

        if _login_required():
            return redirect(next_url or url_for("dashboard"))

        if request.method == "POST":
            if not validate_csrf():
                return redirect(url_for("login", next=next_url))

            identifier = (
                request.form.get("identifier") or request.form.get("email") or ""
            ).strip().lower()
            password = request.form.get("password", "")
            key = f"guest-login:{client_ip()}:{identifier}"

            connection = get_connection()

            try:
                if too_many_attempts(connection, key):
                    flash("Too many failed attempts. Please wait 15 minutes or reset your password.")
                    return redirect(url_for("login", next=next_url))

                if looks_like_email(identifier):
                    user = connection.execute(
                        "SELECT * FROM users WHERE email = ? AND deleted_at IS NULL",
                        (identifier,),
                    ).fetchone()
                else:
                    user = None
                    wanted = phone_key(identifier)

                    if len(wanted) == 10:
                        for candidate in connection.execute(
                            "SELECT * FROM users WHERE phone LIKE ? AND deleted_at IS NULL",
                            ("%" + wanted[-9:] + "%",),
                        ).fetchall():
                            if phone_key(candidate["phone"]) == wanted:
                                user = candidate
                                break

                if user and check_password_hash(user["password_hash"], password):
                    clear_attempts(connection, key)
                    session.clear()
                    session.permanent = request.form.get("remember") == "on"
                    session["user_id"] = user["id"]
                    session["user_name"] = user["full_name"]
                    return redirect(next_url or url_for("dashboard"))

                record_attempt(connection, key)
                flash("Incorrect email/phone or password.")

            finally:
                connection.close()

            return redirect(url_for("login", next=next_url))

        return render_template(
            "login.html", next_url=next_url, tab="guest", mode="login",
            can_register_staff=False,
        )

    # -----------------------------------
    # DASHBOARD
    # -----------------------------------

    @app.route("/dashboard")
    def dashboard():
        if not _login_required():
            return redirect(url_for("login"))

        connection = get_connection()

        try:
            user = connection.execute(
                "SELECT * FROM users WHERE id = ? AND deleted_at IS NULL",
                (session["user_id"],),
            ).fetchone()

            if user is None:
                session.clear()
                return redirect(url_for("login"))

            now = datetime.now(EAT)
            bookings = []

            payments = connection.execute(
                """
                SELECT payments.*, event.event_name, event.event_date,
                       event.start_time, event.end_time, event.venue
                FROM payments
                LEFT JOIN event ON event.id = payments.event_id
                WHERE payments.user_id = ?
                ORDER BY payments.id DESC
                """,
                (user["id"],),
            ).fetchall()

            for payment in payments:
                tickets = connection.execute(
                    """
                    SELECT tickets.id, tickets.ticket_number, tickets.status,
                           (SELECT checked_in_at FROM check_ins
                            WHERE check_ins.ticket_id = tickets.id) AS checked_in_at,
                           EXISTS (
                               SELECT 1 FROM refund_tickets
                               JOIN refund_requests
                                 ON refund_requests.id = refund_tickets.refund_request_id
                               WHERE refund_tickets.ticket_id = tickets.id
                                 AND refund_requests.status IN ('pending', 'reviewed')
                           ) AS on_hold
                    FROM tickets WHERE payment_id = ? AND hidden_at IS NULL ORDER BY id
                    """,
                    (payment["id"],),
                ).fetchall()

                bookings.append({
                    "payment": payment,
                    "tickets": tickets,
                    "refund": refund_state(connection, payment, now),
                    "date_label": pretty_date(payment["event_date"]),
                    "time_label": pretty_range(payment["start_time"], payment["end_time"]),
                })

            events = get_upcoming_events(connection, now)
            open_ids = {
                item["event"]["id"] for item in events if not item["closed"]
            }

            notifications = connection.execute(
                """
                SELECT * FROM notifications
                WHERE user_id = ? ORDER BY id DESC LIMIT 8
                """,
                (user["id"],),
            ).fetchall()

            connection.execute(
                "UPDATE notifications SET is_read = 1 WHERE user_id = ?",
                (user["id"],),
            )
            connection.commit()

            announcements = connection.execute(
                """
                SELECT * FROM announcements
                WHERE is_published = 1
                ORDER BY is_pinned DESC, created_at DESC
                """
            ).fetchall()

            return render_template(
                "dashboard.html",
                user=user,
                bookings=bookings,
                events=events,
                open_ids=open_ids,
                notifications=notifications,
                announcements=announcements,
                pretty_date=pretty_date,
                pretty_time=pretty_time,
            )

        finally:
            connection.close()

    # -----------------------------------
    # BOOK AN EVENT -> CHECKOUT -> PAYMENT
    # -----------------------------------

    def _open_event(connection, event_id):
        event = connection.execute(
            "SELECT * FROM event WHERE id = ? AND archived_at IS NULL",
            (event_id,),
        ).fetchone()

        if event is None:
            return None, 0, True

        _, remaining, closed = get_event_availability(connection, event)
        return event, remaining, closed

    @app.route("/book/<int:event_id>")
    def book(event_id):
        if not _login_required():
            return redirect(url_for("register", next=f"/book/{event_id}"))

        connection = get_connection()

        try:
            event, remaining, closed = _open_event(connection, event_id)

            if event is None or closed:
                flash("Sorry, tickets for that event are not available.")
                return redirect(url_for("home"))

            connection.execute(
                """
                INSERT OR IGNORE INTO registrations (user_id, event_id, status)
                VALUES (?, ?, 'pending')
                """,
                (session["user_id"], event_id),
            )
            connection.commit()

            return redirect(url_for("checkout", event_id=event_id))

        finally:
            connection.close()

    @app.route("/checkout/<int:event_id>", methods=["GET", "POST"])
    def checkout(event_id):
        if not _login_required():
            return redirect(url_for("login"))

        connection = get_connection()

        try:
            event, remaining, closed = _open_event(connection, event_id)
            registration = connection.execute(
                """
                SELECT * FROM registrations
                WHERE user_id = ? AND event_id = ?
                """,
                (session["user_id"], event_id),
            ).fetchone()

            if event is None or registration is None:
                flash("Please choose an event first.")
                return redirect(url_for("home"))

            if closed:
                flash("Tickets for this event are no longer available.")
                return redirect(url_for("dashboard"))

            limit = min(MAX_TICKETS_PER_PURCHASE, remaining)

            if request.method == "POST":
                if not validate_csrf():
                    return redirect(url_for("checkout", event_id=event_id))

                if request.form.get("accept_terms") != "yes":
                    flash("You must accept the Terms and Refund Policy.")
                    return redirect(url_for("checkout", event_id=event_id))

                try:
                    quantity = int(request.form.get("quantity", "1"))
                except ValueError:
                    quantity = 0

                if not 1 <= quantity <= limit:
                    flash(f"Choose between 1 and {limit} tickets.")
                    return redirect(url_for("checkout", event_id=event_id))

                connection.execute(
                    """
                    UPDATE registrations
                    SET terms_accepted = 1, policy_version = '1.0', accepted_at = ?
                    WHERE user_id = ? AND event_id = ?
                    """,
                    (datetime.now(EAT).isoformat(), session["user_id"], event_id),
                )
                connection.commit()

                return redirect(url_for("payment", event_id=event_id, qty=quantity))

            owned = connection.execute(
                """
                SELECT COUNT(*) AS n FROM tickets
                WHERE user_id = ? AND event_id = ? AND status = 'active'
                """,
                (session["user_id"], event_id),
            ).fetchone()["n"]

            return render_template(
                "checkout.html",
                event=event,
                remaining=remaining,
                limit=limit,
                owned=owned,
                date_label=pretty_date(event["event_date"]),
                time_label=pretty_range(event["start_time"], event["end_time"]),
            )

        finally:
            connection.close()

    @app.route("/payment/<int:event_id>", methods=["GET", "POST"])
    def payment(event_id):
        if not _login_required():
            return redirect(url_for("login"))

        connection = get_connection()

        try:
            event, remaining, closed = _open_event(connection, event_id)
            registration = connection.execute(
                """
                SELECT * FROM registrations
                WHERE user_id = ? AND event_id = ?
                """,
                (session["user_id"], event_id),
            ).fetchone()

            if event is None or registration is None or not registration["terms_accepted"]:
                flash("Please complete checkout first.")
                return redirect(url_for("checkout", event_id=event_id))

            try:
                quantity = int(request.values.get("qty", "1"))
            except ValueError:
                quantity = 1

            quantity = max(1, min(quantity, MAX_TICKETS_PER_PURCHASE))
            ready, reason = payments_ready()

            if request.method == "POST":
                if not validate_csrf():
                    return redirect(url_for("payment", event_id=event_id, qty=quantity))

                if not ready:
                    print(f"[Elite Aura] Payment blocked: {reason}", flush=True)
                    flash("M-Pesa payments are temporarily unavailable. Please try again later.")
                    return redirect(url_for("payment", event_id=event_id, qty=quantity))

                phone_number = request.form.get("phone_number", "").strip()

                if not phone_number:
                    flash("Please enter your M-Pesa phone number.")
                    return redirect(url_for("payment", event_id=event_id, qty=quantity))

                from payment_service import create_payment

                result = create_payment(
                    session["user_id"], phone_number, event_id, quantity
                )
                flash(result["message"])
                return redirect(url_for("payment", event_id=event_id, qty=quantity))

            if closed:
                flash("Tickets for this event are no longer available.")
                return redirect(url_for("dashboard"))

            last_payment = connection.execute(
                """
                SELECT id, status, checkout_request_id, quantity
                FROM payments WHERE user_id = ? ORDER BY id DESC LIMIT 1
                """,
                (session["user_id"],),
            ).fetchone()

            return render_template(
                "payment.html",
                event=event,
                quantity=quantity,
                total=int(round(float(event["ticket_price"]) * quantity)),
                payments_on=ready,
                last_payment=last_payment,
                date_label=pretty_date(event["event_date"]),
            )

        finally:
            connection.close()

    @app.route("/payment/status", methods=["POST"])
    def payment_status():
        if not _login_required():
            return redirect(url_for("login"))

        if not validate_csrf():
            return redirect(url_for("dashboard"))

        from payment_service import check_payment_status

        result = check_payment_status(session["user_id"])
        flash(result["message"])

        if result["state"] == "paid":
            return redirect(url_for("view_ticket"))

        connection = get_connection()

        try:
            row = connection.execute(
                "SELECT event_id, quantity FROM payments WHERE user_id = ? ORDER BY id DESC LIMIT 1",
                (session["user_id"],),
            ).fetchone()
        finally:
            connection.close()

        if row and row["event_id"]:
            return redirect(url_for("payment", event_id=row["event_id"], qty=row["quantity"] or 1))

        return redirect(url_for("dashboard"))

    # -----------------------------------
    # TICKETS
    # -----------------------------------

    @app.route("/ticket")
    def view_ticket():
        if not _login_required():
            return redirect(url_for("login"))

        connection = get_connection()

        try:
            rows = connection.execute(
                """
                SELECT tickets.id, tickets.ticket_number, tickets.status,
                       event.event_name, event.event_date, event.start_time,
                       event.end_time,
                       event.venue, users.full_name,
                       (SELECT checked_in_at FROM check_ins
                        WHERE check_ins.ticket_id = tickets.id) AS checked_in_at,
                       EXISTS (
                           SELECT 1 FROM refund_tickets
                           JOIN refund_requests
                             ON refund_requests.id = refund_tickets.refund_request_id
                           WHERE refund_tickets.ticket_id = tickets.id
                             AND refund_requests.status IN ('pending', 'reviewed')
                       ) AS on_hold
                FROM tickets
                JOIN users ON users.id = tickets.user_id
                LEFT JOIN event ON event.id = tickets.event_id
                WHERE tickets.user_id = ? AND tickets.hidden_at IS NULL
                ORDER BY event.event_date DESC, tickets.id
                """,
                (session["user_id"],),
            ).fetchall()

            tickets = []

            for row in rows:
                if row["status"] == "active" and row["checked_in_at"]:
                    state = "used"
                elif row["status"] == "active" and row["on_hold"]:
                    state = "hold"
                elif row["status"] == "active":
                    state = "valid"
                else:
                    state = "cancelled"

                tickets.append({
                    "id": row["id"],
                    "number": row["ticket_number"],
                    "event": row["event_name"] or "Event",
                    "venue": row["venue"] or "",
                    "date": pretty_date(row["event_date"]),
                    "time": pretty_range(row["start_time"], row["end_time"]),
                    "holder": row["full_name"],
                    "ended": event_has_ended(row["event_date"], row["end_time"]),
                    "state": state,
                    "checked_in_at": format_eat(row["checked_in_at"]),
                })

            if not tickets:
                flash("You do not have a ticket yet. Pick an event to get one.")
                return redirect(url_for("dashboard"))

            return render_template("ticket.html", tickets=tickets)

        finally:
            connection.close()

    @app.route("/ticket/<int:ticket_id>/delete", methods=["POST"])
    def delete_ticket(ticket_id):
        if not _login_required():
            return redirect(url_for("login"))
        if not validate_csrf():
            return redirect(url_for("dashboard"))
        connection = get_connection()
        try:
            row = connection.execute(
                """SELECT event.event_date, event.end_time FROM tickets
                   JOIN event ON event.id = tickets.event_id
                   WHERE tickets.id = ? AND tickets.user_id = ?
                     AND tickets.hidden_at IS NULL""",
                (ticket_id, session["user_id"]),
            ).fetchone()
            if not row or not event_has_ended(row["event_date"], row["end_time"]):
                flash("That ticket could not be deleted.")
            else:
                connection.execute(
                    "UPDATE tickets SET hidden_at = CURRENT_TIMESTAMP WHERE id = ?",
                    (ticket_id,),
                )
                connection.commit()
                flash("Ticket deleted.")
        finally:
            connection.close()
        return redirect(url_for("dashboard"))

    # -----------------------------------
    # CANCEL / REFUND
    # -----------------------------------

    @app.route("/refund/<int:payment_id>", methods=["POST"])
    def refund_request(payment_id):
        if not _login_required():
            return redirect(url_for("login"))

        if not validate_csrf():
            return redirect(url_for("dashboard"))

        connection = get_connection()

        try:
            result = create_refund_request(
                connection, session["user_id"], payment_id,
                request.form.get("reason", ""),
            )
        finally:
            connection.close()

        flash(result["message"])
        return redirect(url_for("dashboard") + "#bookings")

    # -----------------------------------
    # CHANGE PASSWORD (signed-in guest)
    # -----------------------------------

    @app.route("/account/password", methods=["GET", "POST"])
    def account_password():
        if not _login_required():
            return redirect(url_for("login"))

        if request.method == "POST":
            if not validate_csrf():
                return redirect(url_for("account_password"))

            current = request.form.get("current_password", "")
            new = request.form.get("new_password", "")
            confirm = request.form.get("confirm_password", "")

            connection = get_connection()

            try:
                user = connection.execute(
                    "SELECT * FROM users WHERE id = ?", (session["user_id"],)
                ).fetchone()

                if user is None or not check_password_hash(user["password_hash"], current):
                    flash("Your current password is incorrect.")
                elif len(new) < 8:
                    flash("New password must contain at least 8 characters.")
                elif new != confirm:
                    flash("The new passwords do not match.")
                else:
                    connection.execute(
                        "UPDATE users SET password_hash = ? WHERE id = ?",
                        (generate_password_hash(new), user["id"]),
                    )
                    connection.commit()
                    flash("Password changed successfully.")
                    return redirect(url_for("dashboard"))
            finally:
                connection.close()

            return redirect(url_for("account_password"))

        return render_template("account_password.html")

    # -----------------------------------
    # LOGOUT
    # -----------------------------------

    @app.route("/logout")
    def logout():
        session.clear()
        flash("You have logged out successfully.")
        return redirect(url_for("login"))
