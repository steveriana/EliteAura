from flask import render_template_string
from datetime import datetime, date, time, timedelta, timezone as dt_timezone
from flask import (
    Flask, render_template, request,
    redirect, url_for, flash, session, send_file, abort, send_from_directory
)

from database import initialize_database, get_connection
from werkzeug.security import (
    generate_password_hash,
    check_password_hash
)

from entry_service import (
    scan_ticket, undo_check_in, search_tickets,
    snapshot as entry_snapshot, format_eat,
    ticket_details, pretty_date, pretty_time, pretty_range,
)

from event_media import (
    EVENT_IMAGE_FOLDER, LEGACY_EVENT_IMAGE_FOLDER,
    save_event_image, delete_event_image,
)
from profile_media import (
    PROFILE_FOLDER, LEGACY_FOLDER, save_profile_photo, delete_profile_photo,
)
from pathlib import Path
from urllib.parse import urlsplit
from database import sqlite3
import uuid
import io

app = Flask(__name__)


@app.route("/event-media/<filename>")
def event_media(filename):
    for folder in (EVENT_IMAGE_FOLDER, LEGACY_EVENT_IMAGE_FOLDER):
        if (folder / filename).is_file():
            return send_from_directory(folder, filename)
    abort(404)

import os

import secrets
from database import DB_FOLDER


def _load_secret_key():
    """
    Use SECRET_KEY from the environment when set. Otherwise create a random
    key once and keep it in the data folder, so sessions survive restarts
    and no secret is stored in the source code.
    """

    configured = os.getenv("SECRET_KEY", "").strip()

    if configured:
        return configured

    if os.getenv("DATABASE_URL"):
        raise RuntimeError("SECRET_KEY must be configured in production.")

    key_file = DB_FOLDER / "secret_key"

    if key_file.exists():
        stored = key_file.read_text().strip()

        if len(stored) >= 32:
            return stored

    generated = secrets.token_hex(32)
    key_file.write_text(generated)

    try:
        key_file.chmod(0o600)
    except OSError:
        pass

    return generated


app.secret_key = _load_secret_key()
app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    PERMANENT_SESSION_LIFETIME=timedelta(days=14),  # "Remember me"
)

from daraja import payments_ready, is_sandbox, daraja_env

_ready, _reason = payments_ready()
if _ready:
    print(f"[Elite Aura] M-Pesa payments ENABLED ({daraja_env()} mode)", flush=True)
else:
    print(f"[Elite Aura] M-Pesa payments DISABLED: {_reason}", flush=True)

initialize_database()
# Maximum uploaded file size: 8 MB (event background images)
app.config["MAX_CONTENT_LENGTH"] = 8 * 1024 * 1024

from guest_routes import register_guest_routes
from accounts import register_account_routes
from finance_views import register_finance_routes
from contact_views import register_contact_routes
from brand_routes import register_brand_routes
from gallery_views import register_gallery_routes
from testimonial_views import register_testimonial_routes
from security import client_ip, too_many_attempts, record_attempt, clear_attempts

register_guest_routes(app)
register_account_routes(app)
register_finance_routes(app)
register_contact_routes(app)
register_brand_routes(app)
register_gallery_routes(app)
register_testimonial_routes(app)


@app.route("/media/profile/<filename>")
def profile_photo(filename):
    if not get_authenticated_staff():
        connection = get_connection()
        try:
            own = connection.execute(
                "SELECT 1 FROM users WHERE id = ? AND profile_photo = ?",
                (session.get("user_id"), filename),
            ).fetchone()
        finally:
            connection.close()
        if not own:
            abort(404)

    for folder in (PROFILE_FOLDER, LEGACY_FOLDER):
        if (folder / filename).is_file():
            return send_from_directory(folder, filename, max_age=0)
    abort(404)


@app.before_request
def block_public_profile_files():
    if request.path.startswith("/static/uploads/profiles/"):
        abort(404)


app.jinja_env.globals["time_range"] = pretty_range

initialize_database()

EAT = dt_timezone(timedelta(hours=3), "EAT")


from auth_helpers import (
    get_authenticated_staff, get_staff_role, require_staff_role,
    get_csrf_token, validate_csrf, is_loopback_request,
)
from booking_rules import (
    MAX_TICKETS_PER_PURCHASE, EAT as BOOKING_EAT,
    get_registration_closing_time, get_event_availability,
    get_upcoming_events, get_event_start,
)




# -----------------------------------
# HOMEPAGE
# -----------------------------------



# -----------------------------------
# GUEST REGISTRATION
# -----------------------------------



# -----------------------------------
# GUEST LOGIN
# -----------------------------------




# -----------------------------------
# STAFF LOGIN
# -----------------------------------

@app.route("/staff/login", methods=["GET", "POST"])
def staff_login():

    if request.method == "POST":

        email = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")

        connection = get_connection()
        attempt_key = f"staff-login:{client_ip()}:{email}"

        try:
            if too_many_attempts(connection, attempt_key):
                flash("Too many failed attempts. Please wait 15 minutes or use Forgot password.")
                return render_template(
                    "login.html",
                    tab="staff",
                    next_url="",
                    can_register_staff=bool(get_available_staff_roles()),
                )

            staff = connection.execute(
                """
                SELECT id, full_name, password_hash, active
                FROM staff
                WHERE email = ? AND deleted_at IS NULL
                """,
                (email,)
            ).fetchone()

            if (
                staff is None
                or staff["active"] != 1
                or not check_password_hash(
                    staff["password_hash"], password
                )
            ):
                record_attempt(connection, attempt_key)
                flash("Incorrect email or password.")
                return render_template(
                    "login.html",
                    tab="staff",
                    next_url="",
                    can_register_staff=bool(get_available_staff_roles()),
                )

            roles = connection.execute(
                """
                SELECT roles.role_name
                FROM staff_roles
                JOIN roles ON roles.id = staff_roles.role_id
                WHERE staff_roles.staff_id = ?
                """,
                (staff["id"],)
            ).fetchall()

            if not roles:
                flash("No staff role has been assigned to this account.")
                return render_template(
                    "login.html",
                    tab="staff",
                    next_url="",
                    can_register_staff=bool(get_available_staff_roles()),
                )

            session_token = uuid.uuid4().hex

            connection.execute(
                """
                INSERT INTO staff_sessions (
                    staff_id, session_token, active
                )
                VALUES (?, ?, 1)
                """,
                (staff["id"], session_token)
            )
            connection.execute(
                "INSERT INTO activity_logs (staff_id, action, description) VALUES (?, 'staff_login', ?)",
                (staff["id"], client_ip())
            )
            clear_attempts(connection, attempt_key)

            connection.commit()

            session.clear()
            session.permanent = request.form.get("remember") == "on"
            session["staff_id"] = staff["id"]
            session["staff_name"] = staff["full_name"]
            session["staff_session_token"] = session_token

            return redirect("/staff/dashboard")

        finally:
            connection.close()

    return render_template(
        "login.html",
                    tab="staff",
                    next_url="",
        can_register_staff=bool(get_available_staff_roles()),
    )


def get_available_staff_roles(connection=None):
    close_connection = connection is None
    if connection is None:
        connection = get_connection()

    try:
        return connection.execute(
            """
            SELECT roles.id, roles.role_name
            FROM roles
            WHERE NOT EXISTS (
                SELECT 1
                FROM staff_roles
                WHERE staff_roles.role_id = roles.id
            )
            ORDER BY roles.id
            """
        ).fetchall()
    finally:
        if close_connection:
            connection.close()


@app.route("/staff/register", methods=["GET", "POST"])
def staff_register():
    if not is_loopback_request():
        abort(404)

    available_roles = get_available_staff_roles()
    if request.method == "POST":
        if not validate_csrf():
            return render_template(
                "staff_register.html",
                available_roles=get_available_staff_roles(),
                csrf_token=get_csrf_token(),
            ), 400

        full_name = request.form.get("full_name", "").strip()
        email = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")
        confirm_password = request.form.get("confirm_password", "")

        try:
            role_id = int(request.form.get("role_id", ""))
        except ValueError:
            role_id = None

        if not all([full_name, email, password, confirm_password, role_id]):
            flash("Complete every field and select an available role.")
        elif len(full_name) > 120 or len(email) > 254:
            flash("Enter a shorter name or email address.")
        elif len(password) < 12:
            flash("Password must contain at least 12 characters.")
        elif password != confirm_password:
            flash("The password entries do not match.")
        else:
            connection = get_connection()

            try:
                connection.execute("BEGIN IMMEDIATE")
                role = connection.execute(
                    """
                    SELECT id
                    FROM roles
                    WHERE id = ?
                      AND NOT EXISTS (
                          SELECT 1 FROM staff_roles
                          WHERE staff_roles.role_id = roles.id
                      )
                    """,
                    (role_id,),
                ).fetchone()

                if role is None:
                    connection.rollback()
                    flash("That role has already been assigned.")
                else:
                    cursor = connection.execute(
                        """
                        INSERT INTO staff (full_name, email, password_hash, active)
                        VALUES (?, ?, ?, 1)
                        """,
                        (
                            full_name,
                            email,
                            generate_password_hash(password),
                        ),
                    )
                    connection.execute(
                        "INSERT INTO staff_roles (staff_id, role_id) VALUES (?, ?)",
                        (cursor.lastrowid, role_id),
                    )
                    connection.commit()
                    flash("Staff account created. Please log in.")
                    return redirect(url_for("staff_login"))

            except sqlite3.IntegrityError:
                connection.rollback()
                flash("That email is already registered or the role was just assigned.")
            finally:
                connection.close()

        available_roles = get_available_staff_roles()

    return render_template(
        "staff_register.html",
        available_roles=available_roles,
        csrf_token=get_csrf_token(),
    )


# -----------------------------------
# GUEST DASHBOARD
# -----------------------------------



# -----------------------------------
# GUEST PROFILE MANAGEMENT
# -----------------------------------

@app.route("/profile", methods=["GET", "POST"])
def profile():

    if "user_id" not in session:
        return redirect(url_for("login"))

    connection = get_connection()
    new_photo_path = None
    old_photo = None

    try:

        user = connection.execute(
            "SELECT * FROM users WHERE id = ?",
            (session["user_id"],)
        ).fetchone()

        if user is None:
            session.clear()
            return redirect(url_for("login"))

        if request.method == "POST":

            if not validate_csrf():
                return redirect(url_for("profile"))


            full_name = request.form.get(
                "full_name", ""
            ).strip()

            email = request.form.get(
                "email", ""
            ).strip().lower()

            phone = request.form.get(
                "phone", ""
            ).strip()

            current_password = request.form.get(
                "current_password", ""
            )

            new_password = request.form.get(
                "new_password", ""
            )

            photo = request.files.get("profile_photo")

            if not all([full_name, email, phone, current_password]):
                flash("Please complete all required fields.")
                return redirect(url_for("profile"))

            if not check_password_hash(
                user["password_hash"], current_password
            ):
                flash("Your current password is incorrect.")
                return redirect(url_for("profile"))

            if new_password and len(new_password) < 8:
                flash("New password must contain at least 8 characters.")
                return redirect(url_for("profile"))

            # Check for duplicate email or phone.
            duplicate = connection.execute(
                """
                SELECT id
                FROM users
                WHERE (email = ? OR phone = ?)
                AND id != ?
                """,
                (email, phone, user["id"])
            ).fetchone()

            if duplicate:
                flash("Email or phone number is already in use.")
                return redirect(url_for("profile"))

            # Process optional profile photo.
            if photo and photo.filename:
                try:
                    new_photo_path = save_profile_photo(photo)
                except (ValueError, OSError) as error:
                    flash(
                        str(error) if isinstance(error, ValueError)
                        else "The photo could not be saved. Please try again."
                    )
                    return redirect(url_for("profile"))

            # Update account details.
            password_hash = user["password_hash"]

            if new_password:
                password_hash = generate_password_hash(new_password)

            old_photo = user["profile_photo"]

            connection.execute(
                """
                UPDATE users
                SET full_name = ?,
                    email = ?,
                    phone = ?,
                    password_hash = ?,
                    profile_photo = ?
                WHERE id = ?
                """,
                (
                    full_name,
                    email,
                    phone,
                    password_hash,
                    (
                        new_photo_path.name
                        if new_photo_path
                        else old_photo
                    ),
                    user["id"]
                )
            )

            connection.commit()

            session["user_name"] = full_name

            # Remove previous photo after successful update.
            if new_photo_path and old_photo:
                delete_profile_photo(old_photo)

            flash("Your profile has been updated successfully!")

            return redirect(url_for("dashboard"))

        return render_template("profile.html", user=user)

    except sqlite3.IntegrityError:

        connection.rollback()

        if new_photo_path and new_photo_path.exists():
            new_photo_path.unlink()

        flash("Email or phone number is already registered.")
        return redirect(url_for("profile"))

    finally:
        connection.close()


# -----------------------------------
# FILE TOO LARGE
# -----------------------------------

@app.errorhandler(413)
def file_too_large(error):
    flash("That file is too large. Please upload an image under 8 MB.")

    if session.get("staff_id"):
        return redirect(url_for("staff_dashboard") + "#events")

    return redirect(url_for("profile" if "user_id" in session else "login"))


# -----------------------------------
# GUEST CHECKOUT
# -----------------------------------



# -----------------------------------
# TEMPORARY PAYMENT PAGE
# -----------------------------------




# -----------------------------------
# CHECK PAYMENT STATUS WITH SAFARICOM
# -----------------------------------



# -----------------------------------
# GUEST LOGOUT
# -----------------------------------

# -----------------------------------
# GUEST TICKET
# -----------------------------------


        # -----------------------------------
# TICKET QR CODE
# -----------------------------------

@app.route("/ticket/qr/<int:ticket_id>")
def ticket_qr(ticket_id):

    if "user_id" not in session:
        return redirect(url_for("login"))

    connection = get_connection()

    try:
        ticket = connection.execute(
            """
            SELECT qr_token
            FROM tickets
            WHERE id = ?
              AND user_id = ?
              AND status = 'active'
              AND hidden_at IS NULL
            """,
            (ticket_id, session["user_id"])
        ).fetchone()

        if ticket is None:
            return "Ticket not found.", 404

        from qr_generator import make_qr_svg

        response = app.response_class(
            make_qr_svg(ticket["qr_token"]),
            mimetype="image/svg+xml"
        )
        response.headers["Cache-Control"] = "private, no-store"
        return response

    finally:
        connection.close()


# -----------------------------------
# SAFARICOM PAYMENT CALLBACK
# -----------------------------------

@app.route("/payment/callback", methods=["POST"])
def daraja_callback():

    if not request.is_json:
        return {"ResultCode": 1, "ResultDesc": "Invalid request"}, 400

    callback_data = request.get_json(silent=True)

    if not isinstance(callback_data, dict):
        return {"ResultCode": 1, "ResultDesc": "Invalid callback"}, 400

    print("[Elite Aura callback] Received from Safaricom:", callback_data, flush=True)

    from payment_callback import process_payment_callback

    processed = process_payment_callback(callback_data)

    if not processed:
        return {
            "ResultCode": 1,
            "ResultDesc": "Callback could not be matched"
        }, 400

    return {
        "ResultCode": 0,
        "ResultDesc": "Callback received"
    }, 200

# -----------------------------------
# STAFF SESSION AUTHENTICATION
# -----------------------------------

def validate_event_form(form, require_registration_status=True):
    event_name = form.get("event_name", "").strip()
    description = form.get("description", "").strip()
    venue = form.get("venue", "").strip()
    event_date = form.get("event_date", "").strip()
    start_time = form.get("start_time", "").strip()
    end_time = form.get("end_time", "").strip()
    registration_status = form.get("registration_status", "open").strip()

    errors = []
    if not 3 <= len(event_name) <= 120:
        errors.append("Event name must be between 3 and 120 characters.")
    if len(description) > 2000:
        errors.append("Description must be 2000 characters or fewer.")
    if not 2 <= len(venue) <= 120:
        errors.append("Venue must be between 2 and 120 characters.")

    try:
        date.fromisoformat(event_date)
    except ValueError:
        errors.append("Enter a valid event date.")

    try:
        start_clock = time.fromisoformat(start_time)
    except ValueError:
        start_clock = None
        errors.append("Enter a valid start time.")

    end_clock = None
    if end_time:
        try:
            end_clock = time.fromisoformat(end_time)
            if start_clock and end_clock <= start_clock:
                errors.append("End time must be later than the start time.")
        except ValueError:
            errors.append("Enter a valid end time.")

    try:
        ticket_price = float(form.get("ticket_price", ""))
        if ticket_price < 0:
            raise ValueError
    except (TypeError, ValueError):
        ticket_price = None
        errors.append("Ticket price must be zero or greater.")

    try:
        capacity = int(form.get("capacity", ""))
        if capacity < 1:
            raise ValueError
    except (TypeError, ValueError):
        capacity = None
        errors.append("Capacity must be a whole number greater than zero.")

    if require_registration_status and registration_status not in ("open", "closed"):
        errors.append("Registration status must be open or closed.")

    closes_on = form.get("registration_closes_on", "").strip() or None

    if closes_on:
        try:
            closes_date = date.fromisoformat(closes_on)

            if event_date and closes_date > date.fromisoformat(event_date):
                errors.append("Registration cannot close after the event date.")
        except ValueError:
            errors.append("Enter a valid registration closing date.")

    return {
        "event_name": event_name,
        "description": description,
        "venue": venue,
        "event_date": event_date,
        "start_time": start_time,
        "end_time": end_time or None,
        "ticket_price": ticket_price,
        "capacity": capacity,
        "registration_open": 1 if registration_status == "open" else 0,
        "registration_closes_on": closes_on,
    }, errors


# -----------------------------------
# STAFF DASHBOARD
# -----------------------------------

@app.route("/staff/dashboard")
def staff_dashboard():

    staff = get_authenticated_staff()

    if staff is None:
        session.clear()
        return redirect(url_for("staff_login"))

    staff_role = get_staff_role(staff["id"])
    connection = get_connection()

    try:
        active_events = connection.execute(
            """
            SELECT * FROM event
            WHERE archived_at IS NULL
            ORDER BY event_date ASC, start_time ASC, id ASC
            """
        ).fetchall()
        archived_events = connection.execute(
            """
            SELECT * FROM event
            WHERE archived_at IS NOT NULL
            ORDER BY archived_at DESC, id DESC
            """
        ).fetchall()

        today = date.today().isoformat()
        total_events = len(active_events) + len(archived_events)
        upcoming_events = sum(
            1 for event in active_events
            if event["event_date"] and event["event_date"] >= today
        )
        past_events = sum(
            1 for event in active_events
            if event["event_date"] and event["event_date"] < today
        )
        closed_registrations = sum(
            1 for event in active_events
            if get_event_availability(connection, event)[2]
        )
    finally:
        connection.close()

    return render_template(
        "staff_dashboard.html",
        staff=staff,
        staff_role=staff_role,
        active_events=active_events,
        archived_events=archived_events,
        total_events=total_events,
        upcoming_events=upcoming_events,
        past_events=past_events,
        closed_registrations=closed_registrations,
        csrf_token=get_csrf_token()
    )


# -----------------------------------
# SUPER ADMIN EVENT MANAGEMENT
# -----------------------------------

@app.route("/staff/events/add", methods=["POST"])
def add_event():
    staff = require_staff_role("Super Admin")
    if staff is None:
        return redirect(url_for("staff_login"))
    if staff is False:
        flash("You are not authorized to create events.")
        return redirect(url_for("staff_dashboard"))
    if not validate_csrf():
        return redirect(url_for("staff_dashboard"))

    event, errors = validate_event_form(request.form)
    if errors:
        for error in errors:
            flash(error)
        return redirect(url_for("staff_dashboard") + "#add-event")

    connection = get_connection()
    try:
        connection.execute(
            """
            INSERT INTO event (
                event_name, description, venue, event_date, start_time,
                ticket_price, capacity, registration_open, registration_closes_on,
                end_time
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                event["event_name"], event["description"], event["venue"],
                event["event_date"], event["start_time"], event["ticket_price"],
                event["capacity"], event["registration_open"],
                event["registration_closes_on"], event["end_time"],
            ),
        )
        connection.commit()
    except sqlite3.Error:
        connection.rollback()
        flash("The event could not be saved. Please check the data and try again.")
        return redirect(url_for("staff_dashboard") + "#add-event")
    finally:
        connection.close()

    flash("Event created successfully.")
    return redirect(url_for("staff_dashboard") + "#events")


@app.route("/staff/events/<int:event_id>/edit", methods=["POST"])
def edit_event(event_id):
    staff = require_staff_role("Super Admin")
    if staff is None:
        return redirect(url_for("staff_login"))
    if staff is False:
        flash("You are not authorized to edit events.")
        return redirect(url_for("staff_dashboard"))
    if not validate_csrf():
        return redirect(url_for("staff_dashboard"))

    event, errors = validate_event_form(request.form)
    if errors:
        for error in errors:
            flash(error)
        return redirect(url_for("staff_dashboard") + "#events")

    connection = get_connection()
    try:
        result = connection.execute(
            """
            UPDATE event SET event_name=?, description=?, venue=?, event_date=?,
                             start_time=?, ticket_price=?, capacity=?,
                             registration_open=?, registration_closes_on=?, end_time=?
            WHERE id=? AND archived_at IS NULL
            """,
            (
                event["event_name"], event["description"], event["venue"],
                event["event_date"], event["start_time"], event["ticket_price"],
                event["capacity"], event["registration_open"],
                event["registration_closes_on"], event["end_time"], event_id,
            ),
        )
        connection.commit()
        if result.rowcount == 0:
            flash("The event could not be edited.")
        else:
            flash("Event updated successfully.")
    except sqlite3.Error:
        connection.rollback()
        flash("The event could not be updated. Please try again.")
    finally:
        connection.close()

    return redirect(url_for("staff_dashboard") + "#events")


@app.route("/staff/events/<int:event_id>/background", methods=["POST"])
def upload_event_background(event_id):
    staff = require_staff_role("Super Admin")
    if staff is None:
        return redirect(url_for("staff_login"))
    if staff is False:
        flash("Only a Super Admin can change the booking page image.")
        return redirect(url_for("staff_dashboard"))
    if not validate_csrf():
        return redirect(url_for("staff_dashboard") + "#events")

    upload = request.files.get("background")

    if upload is None or not upload.filename:
        flash("Choose an image first.")
        return redirect(url_for("staff_dashboard") + "#events")

    connection = get_connection()
    new_name = None

    try:
        event = connection.execute(
            "SELECT id, poster_image FROM event WHERE id = ? AND archived_at IS NULL",
            (event_id,),
        ).fetchone()

        if event is None:
            flash("That event could not be found.")
            return redirect(url_for("staff_dashboard") + "#events")

        try:
            new_name = save_event_image(upload, event_id)
        except ValueError as error:
            flash(str(error))
            return redirect(url_for("staff_dashboard") + "#events")

        connection.execute(
            "UPDATE event SET poster_image = ? WHERE id = ?",
            (new_name, event_id),
        )
        connection.execute(
            "INSERT INTO activity_logs (staff_id, action, description) VALUES (?, ?, ?)",
            (staff["id"], "event_background_changed", f"event {event_id}"),
        )
        connection.commit()

        delete_event_image(event["poster_image"])
        flash("Booking page image updated.")

    except sqlite3.Error:
        connection.rollback()
        delete_event_image(new_name)
        flash("The image could not be saved. Please try again.")
    finally:
        connection.close()

    return redirect(url_for("staff_dashboard") + "#events")


@app.route("/staff/events/<int:event_id>/background/remove", methods=["POST"])
def remove_event_background(event_id):
    staff = require_staff_role("Super Admin")
    if staff is None:
        return redirect(url_for("staff_login"))
    if staff is False:
        flash("Only a Super Admin can change the booking page image.")
        return redirect(url_for("staff_dashboard"))
    if not validate_csrf():
        return redirect(url_for("staff_dashboard") + "#events")

    connection = get_connection()

    try:
        event = connection.execute(
            "SELECT poster_image FROM event WHERE id = ?", (event_id,)
        ).fetchone()

        if event is None or not event["poster_image"]:
            flash("There is no image to remove.")
        else:
            connection.execute(
                "UPDATE event SET poster_image = NULL WHERE id = ?", (event_id,)
            )
            connection.execute(
                "INSERT INTO activity_logs (staff_id, action, description) VALUES (?, ?, ?)",
                (staff["id"], "event_background_removed", f"event {event_id}"),
            )
            connection.commit()
            delete_event_image(event["poster_image"])
            flash("Booking page image removed.")

    except sqlite3.Error:
        connection.rollback()
        flash("The image could not be removed. Please try again.")
    finally:
        connection.close()

    return redirect(url_for("staff_dashboard") + "#events")


def set_event_registration(event_id, is_open):
    staff = require_staff_role("Super Admin")
    if staff is None:
        return redirect(url_for("staff_login"))
    if staff is False:
        flash("You are not authorized to change event registration.")
        return redirect(url_for("staff_dashboard"))
    if not validate_csrf():
        return redirect(url_for("staff_dashboard"))

    connection = get_connection()
    try:
        result = connection.execute(
            "UPDATE event SET registration_open=? WHERE id=? AND archived_at IS NULL",
            (1 if is_open else 0, event_id),
        )
        connection.commit()
    finally:
        connection.close()

    if result.rowcount:
        flash("Registration reopened." if is_open else "Registration closed.")
    else:
        flash("The event could not be found.")
    return redirect(url_for("staff_dashboard") + "#events")


@app.route("/staff/events/<int:event_id>/close", methods=["POST"])
def close_event_registration(event_id):
    return set_event_registration(event_id, False)


@app.route("/staff/events/<int:event_id>/reopen", methods=["POST"])
def reopen_event_registration(event_id):
    return set_event_registration(event_id, True)


@app.route("/staff/events/<int:event_id>/archive", methods=["POST"])
def archive_event(event_id):
    staff = require_staff_role("Super Admin")
    if staff is None:
        return redirect(url_for("staff_login"))
    if staff is False:
        flash("You are not authorized to archive events.")
        return redirect(url_for("staff_dashboard"))
    if not validate_csrf():
        return redirect(url_for("staff_dashboard"))

    connection = get_connection()
    try:
        result = connection.execute(
            "UPDATE event SET archived_at=CURRENT_TIMESTAMP WHERE id=? AND archived_at IS NULL",
            (event_id,),
        )
        connection.commit()
    finally:
        connection.close()

    flash("Event archived successfully." if result.rowcount else "The event could not be archived.")
    return redirect(url_for("staff_dashboard") + "#events")


@app.route("/staff/events/<int:event_id>/unarchive", methods=["POST"])
def unarchive_event(event_id):
    staff = require_staff_role("Super Admin")
    if staff is None:
        return redirect(url_for("staff_login"))
    if staff is False:
        flash("You are not authorized to unarchive events.")
        return redirect(url_for("staff_dashboard"))
    if not validate_csrf():
        return redirect(url_for("staff_dashboard"))

    connection = get_connection()
    try:
        result = connection.execute(
            "UPDATE event SET archived_at=NULL WHERE id=? AND archived_at IS NOT NULL",
            (event_id,),
        )
        connection.commit()
    finally:
        connection.close()

    flash("Event restored successfully." if result.rowcount else "The event could not be restored.")
    return redirect(url_for("staff_dashboard") + "#events")

# -----------------------------------
# FINANCE SUMMARY
# -----------------------------------




# -----------------------------------
# REGISTRATION OFFICER OVERVIEW
# -----------------------------------




# -----------------------------------
# REGISTRATION SUMMARY PDF
# -----------------------------------

@app.route("/staff/registration-summary.pdf")
def registration_summary_pdf():

    staff = get_authenticated_staff()

    if staff is None:
        session.clear()
        return redirect(url_for("staff_login"))

    connection = get_connection()

    try:
        role = connection.execute(
            """
            SELECT roles.role_name
            FROM staff_roles
            JOIN roles ON roles.id = staff_roles.role_id
            WHERE staff_roles.staff_id = ?
            """,
            (staff["id"],)
        ).fetchone()

        staff_role = role["role_name"] if role else None

        if staff_role not in ("Registration Officer", "Super Admin"):
            flash("You are not authorized to export this report.")
            return redirect(url_for("staff_dashboard"))

        total = connection.execute(
            "SELECT COUNT(*) FROM registrations"
        ).fetchone()[0]

        pending = connection.execute(
            "SELECT COUNT(*) FROM registrations WHERE status = 'pending'"
        ).fetchone()[0]

        confirmed = connection.execute(
            "SELECT COUNT(*) FROM registrations WHERE status = 'confirmed'"
        ).fetchone()[0]

        cancelled = connection.execute(
            "SELECT COUNT(*) FROM registrations WHERE status = 'cancelled'"
        ).fetchone()[0]

        event = connection.execute(
            "SELECT event_name, capacity FROM event WHERE archived_at IS NULL ORDER BY event_date ASC, id ASC LIMIT 1"
        ).fetchone()

        event_name = event["event_name"] if event else "Event not configured"
        capacity = (event["capacity"] or 0) if event else 0
        available = max(capacity - confirmed, 0)

    finally:
        connection.close()

    pending_percent = round(pending / total * 100, 1) if total else 0
    confirmed_percent = round(confirmed / total * 100, 1) if total else 0
    cancelled_percent = round(cancelled / total * 100, 1) if total else 0

    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import getSampleStyleSheet
    from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle
    from reportlab.lib import colors

    pdf_buffer = io.BytesIO()

    document = SimpleDocTemplate(
        pdf_buffer,
        pagesize=A4,
        title="Elite Aura Registration Summary"
    )

    styles = getSampleStyleSheet()
    story = []

    logo_path = Path(__file__).resolve().parent / "static" / "img" / "logo-192.png"

    if logo_path.exists():
        from reportlab.platypus import Image as PdfImage

        logo = PdfImage(str(logo_path), width=70, height=70)
        logo.hAlign = "CENTER"
        story.append(logo)
        story.append(Spacer(1, 6))

    story.append(Paragraph("Elite Aura Registration Summary", styles["Title"]))
    story.append(Spacer(1, 12))
    story.append(Paragraph(f"Event: {event_name}", styles["Normal"]))
    story.append(Paragraph(
        f"Report generated: {datetime.now().strftime('%d %B %Y, %H:%M')}",
        styles["Normal"]
    ))
    story.append(Spacer(1, 20))

    data = [
        ["Registration Category", "Count", "Percentage"],
        ["Total registrations", str(total), "100%"],
        ["Pending", str(pending), f"{pending_percent}%"],
        ["Confirmed", str(confirmed), f"{confirmed_percent}%"],
        ["Cancelled", str(cancelled), f"{cancelled_percent}%"],
        ["Event capacity", str(capacity), "-"],
        ["Available spaces", str(available), "-"]
    ]

    table = Table(data, colWidths=[250, 100, 100])
    table.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#243B53")),
        ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
        ("GRID", (0, 0), (-1, -1), 0.5, colors.grey),
        ("PADDING", (0, 0), (-1, -1), 9),
        ("BACKGROUND", (0, 1), (-1, -1), colors.whitesmoke),
    ]))

    story.append(table)
    story.append(Spacer(1, 20))
    story.append(Paragraph(
        "Aggregate statistics only.",
        styles["Italic"]
    ))

    document.build(story)
    pdf_buffer.seek(0)

    return send_file(
        pdf_buffer,
        mimetype="application/pdf",
        as_attachment=True,
        download_name="elite-aura-registration-summary.pdf"
    )



# -----------------------------------
# ENTRY OFFICER: TICKET SCANNER
# -----------------------------------

def get_entry_staff():
    """
    Return the signed-in staff member when they may operate the gate
    (Entry Officer, or Super Admin), otherwise None.
    """

    staff = get_authenticated_staff()

    if staff is None:
        return None

    if get_staff_role(staff["id"]) not in ("Entry Officer", "Super Admin"):
        return None

    return staff


def entry_json_guard():
    """Return (staff, error_response) for the scanner's JSON endpoints."""

    staff = get_entry_staff()

    if staff is None:
        return None, ({"ok": False, "message": "Please sign in again."}, 401)

    token = request.headers.get("X-CSRF-Token", "")

    if not token or token != session.get("csrf_token"):
        return None, ({"ok": False, "message": "Session expired. Reload the page."}, 403)

    return staff, None


@app.route("/staff/ticket-check")
def ticket_check():

    staff = get_authenticated_staff()

    if staff is None:
        session.clear()
        return redirect(url_for("staff_login"))

    if get_entry_staff() is None:
        flash("You are not authorized to check tickets.")
        return redirect(url_for("staff_dashboard"))

    connection = get_connection()

    try:
        state = entry_snapshot(connection)
    finally:
        connection.close()

    return render_template(
        "entry_scanner.html",
        staff=staff,
        csrf_token=get_csrf_token(),
        state=state,
    )


@app.route("/staff/ticket-check/scan", methods=["POST"])
def ticket_check_scan():

    staff, error = entry_json_guard()

    if error:
        return error

    data = request.get_json(silent=True) or {}
    connection = get_connection()

    try:
        result = scan_ticket(
            connection,
            str(data.get("code", "")),
            staff["id"],
            force=bool(data.get("force")),
        )
        result["ok"] = True
        result.update(entry_snapshot(connection))
        return result

    finally:
        connection.close()


@app.route("/staff/ticket-check/undo", methods=["POST"])
def ticket_check_undo():

    staff, error = entry_json_guard()

    if error:
        return error

    data = request.get_json(silent=True) or {}

    try:
        ticket_id = int(data.get("ticket_id"))
    except (TypeError, ValueError):
        return {"ok": False, "message": "Invalid ticket."}, 400

    connection = get_connection()

    try:
        result = undo_check_in(
            connection, ticket_id, staff["id"], str(data.get("reason", ""))
        )
        result["ok"] = result.get("success", False)
        result.update(entry_snapshot(connection))
        return result

    finally:
        connection.close()


@app.route("/staff/ticket-check/search")
def ticket_check_search():

    if get_entry_staff() is None:
        return {"ok": False, "message": "Please sign in again."}, 401

    connection = get_connection()

    try:
        return {
            "ok": True,
            "results": search_tickets(connection, request.args.get("q", "")),
        }
    finally:
        connection.close()


# -----------------------------------
# STAFF LOGOUT
# -----------------------------------

@app.route("/staff/logout")
def staff_logout():

    session_token = session.get("staff_session_token")

    if session_token:
        connection = get_connection()

        try:
            connection.execute(
                """
                UPDATE staff_sessions
                SET active = 0,
                    logout_at = CURRENT_TIMESTAMP
                WHERE session_token = ?
                  AND active = 1
                """,
                (session_token,)
            )
            if session.get("staff_id"):
                connection.execute(
                    "INSERT INTO activity_logs (staff_id, action, description) VALUES (?, 'staff_logout', '')",
                    (session.get("staff_id"),)
                )
            connection.commit()

        finally:
            connection.close()

    session.clear()
    flash("You have logged out successfully.")

    return redirect(url_for("staff_login"))


# -----------------------------------
# APPLICATION START
# -----------------------------------

if __name__ == "__main__":

    app.run(
        host="0.0.0.0",
        port=int(os.getenv("PORT", "5000")),
        debug=False
    )
