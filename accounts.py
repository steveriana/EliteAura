"""
Account management for Elite Aura:
  * forgot / reset password (guests and staff)
  * staff changing their own password
  * Super Admin: staff accounts and roles, guest accounts, database browser,
    and the staff activity monitor
"""

import hashlib
import re
import secrets
from database import sqlite3
import uuid

from flask import (
    flash, redirect, render_template, request, session, url_for,
)
from werkzeug.security import check_password_hash, generate_password_hash

from auth_helpers import (
    get_authenticated_staff, get_csrf_token, get_staff_role,
    is_loopback_request, require_staff_role, validate_csrf,
)
from database import get_connection, list_tables, table_columns
from profile_media import delete_profile_photo
from security import (
    client_ip, clear_attempts, looks_like_email, phone_key,
    record_attempt, too_many_attempts,
)

GUEST_MIN_ADMIN = 6      # password length when the Super Admin sets one
STAFF_MIN_ADMIN = 8
GUEST_MIN_SELF = 8
STAFF_MIN_SELF = 12

SENSITIVE_COLUMNS = {"password_hash", "qr_token", "token_hash", "session_token"}
SKIP_AUDIT = {
    "ticket_check_scan", "ticket_check_undo", "refund_review",
    "refund_decide", "refund_process", "staff_login", "static",
}


def _hash_token(token):
    return hashlib.sha256(token.encode()).hexdigest()


def _log(connection, staff_id, action, description=""):
    connection.execute(
        "INSERT INTO activity_logs (staff_id, action, description) VALUES (?, ?, ?)",
        (staff_id, action, description[:300]),
    )


def _delete_photo(name):
    delete_profile_photo(name)


def register_account_routes(app):

    # -----------------------------------
    # AUDIT TRAIL: every staff action is recorded
    # -----------------------------------

    @app.after_request
    def audit_staff_actions(response):
        try:
            staff_id = session.get("staff_id")

            if (
                staff_id
                and request.method == "POST"
                and request.path.startswith("/staff/")
                and request.endpoint not in SKIP_AUDIT
                and response.status_code < 400
            ):
                connection = get_connection()
                try:
                    _log(connection, staff_id, "action:" + (request.endpoint or "?"), request.path)
                    connection.commit()
                finally:
                    connection.close()
        except Exception:
            pass  # auditing must never break a request

        return response

    # -----------------------------------
    # PASSWORD RECOVERY (shared)
    # -----------------------------------

    def _issue_reset_token(connection, kind, account_id):
        token = secrets.token_urlsafe(32)
        connection.execute(
            "DELETE FROM password_resets WHERE account_type = ? AND account_id = ?",
            (kind, account_id),
        )
        connection.execute(
            """
            INSERT INTO password_resets (account_type, account_id, token_hash, expires_at)
            VALUES (?, ?, ?, datetime('now', '+15 minutes'))
            """,
            (kind, account_id, _hash_token(token)),
        )
        connection.commit()
        return token

    def _find_account(connection, kind, identifier, full_name, other):
        """Return the account row only when every detail matches."""

        identifier = identifier.strip().lower()
        other = other.strip().lower()
        name = " ".join(full_name.split()).casefold()
        table = "users" if kind == "guest" else "staff"
        extra = " AND deleted_at IS NULL"
        candidates = []

        if looks_like_email(identifier):
            candidates = connection.execute(
                f"SELECT * FROM {table} WHERE email = ?{extra}", (identifier,)
            ).fetchall()
            wanted_phone = phone_key(other)

            for row in candidates:
                stored_phone = phone_key(row["phone"]) if row["phone"] else ""

                if (
                    stored_phone
                    and stored_phone == wanted_phone
                    and " ".join(row["full_name"].split()).casefold() == name
                ):
                    return row
            return None

        wanted = phone_key(identifier)

        if len(wanted) != 10:
            return None

        candidates = connection.execute(
            f"SELECT * FROM {table} WHERE phone LIKE ?{extra}",
            ("%" + wanted[-9:] + "%",),
        ).fetchall()

        for row in candidates:
            if (
                phone_key(row["phone"]) == wanted
                and row["email"].lower() == other
                and " ".join(row["full_name"].split()).casefold() == name
            ):
                return row

        return None

    def _forgot(kind):
        back_url = url_for("login") if kind == "guest" else url_for("staff_login")

        if request.method == "POST":
            if not validate_csrf():
                return redirect(request.path)

            identifier = request.form.get("identifier", "")
            full_name = request.form.get("full_name", "")
            other = request.form.get("other", "")
            keys = [f"forgot:{kind}:{client_ip()}", f"forgot:{kind}:{identifier.strip().lower()}"]

            connection = get_connection()

            try:
                if any(too_many_attempts(connection, k) for k in keys):
                    flash("Too many attempts. Please wait 15 minutes and try again.")
                    return redirect(request.path)

                account = _find_account(connection, kind, identifier, full_name, other)

                if account is None:
                    for k in keys:
                        record_attempt(connection, k)
                    flash(
                        "We could not match those details. Check them and try again"
                        + ("." if kind == "guest" else ", or ask the Super Admin to reset your password.")
                    )
                    return redirect(request.path)

                if kind == "staff":
                    role = get_staff_role(account["id"])

                    if role == "Super Admin" and not is_loopback_request():
                        flash("A Super Admin password can only be recovered on the server device itself.")
                        return redirect(request.path)

                for k in keys:
                    clear_attempts(connection, k)

                token = _issue_reset_token(connection, kind, account["id"])

                if kind == "staff":
                    _log(connection, account["id"], "staff_password_recovery_started", "")
                    connection.commit()

                target = "reset_password" if kind == "guest" else "staff_reset_password"
                return redirect(url_for(target, token=token))

            finally:
                connection.close()

        return render_template("forgot_password.html", back_url=back_url)

    @app.route("/forgot-password", methods=["GET", "POST"])
    def forgot_password():
        return _forgot("guest")

    @app.route("/staff/forgot-password", methods=["GET", "POST"])
    def staff_forgot_password():
        return _forgot("staff")

    def _reset(kind, token):
        table = "users" if kind == "guest" else "staff"
        minimum = GUEST_MIN_SELF if kind == "guest" else STAFF_MIN_SELF
        login_url = url_for("login") if kind == "guest" else url_for("staff_login")

        connection = get_connection()

        try:
            row = connection.execute(
                """
                SELECT * FROM password_resets
                WHERE token_hash = ? AND account_type = ?
                  AND used_at IS NULL AND expires_at > datetime('now')
                """,
                (_hash_token(token), kind),
            ).fetchone()

            if row is None:
                flash("That reset link is invalid or has expired. Please start again.")
                return redirect(
                    url_for("forgot_password" if kind == "guest" else "staff_forgot_password")
                )

            account = connection.execute(
                f"SELECT id, full_name FROM {table} WHERE id = ? AND deleted_at IS NULL",
                (row["account_id"],),
            ).fetchone()

            if account is None:
                return redirect(login_url)

            if request.method == "POST":
                if not validate_csrf():
                    return redirect(request.path)

                new = request.form.get("new_password", "")
                confirm = request.form.get("confirm_password", "")

                if len(new) < minimum:
                    flash(f"Password must contain at least {minimum} characters.")
                    return redirect(request.path)

                if new != confirm:
                    flash("The passwords do not match.")
                    return redirect(request.path)

                connection.execute(
                    f"UPDATE {table} SET password_hash = ? WHERE id = ?",
                    (generate_password_hash(new), account["id"]),
                )
                connection.execute(
                    "UPDATE password_resets SET used_at = datetime('now') WHERE id = ?",
                    (row["id"],),
                )

                if kind == "staff":
                    connection.execute(
                        "UPDATE staff_sessions SET active = 0, logout_at = CURRENT_TIMESTAMP "
                        "WHERE staff_id = ? AND active = 1",
                        (account["id"],),
                    )
                    _log(connection, account["id"], "staff_password_reset", "via recovery")

                connection.commit()
                flash("Password updated. You can now log in.")
                return redirect(login_url)

            first_name = account["full_name"].split(" ")[0]
            return render_template("reset_password.html", name=first_name, min_length=minimum)

        finally:
            connection.close()

    @app.route("/reset-password/<token>", methods=["GET", "POST"])
    def reset_password(token):
        return _reset("guest", token)

    @app.route("/staff/reset-password/<token>", methods=["GET", "POST"])
    def staff_reset_password(token):
        return _reset("staff", token)

    # -----------------------------------
    # STAFF: CHANGE OWN PASSWORD
    # -----------------------------------

    @app.route("/staff/account/password", methods=["GET", "POST"])
    def staff_account_password():
        staff = get_authenticated_staff()

        if staff is None:
            session.clear()
            return redirect(url_for("staff_login"))

        if request.method == "POST":
            if not validate_csrf():
                return redirect(url_for("staff_account_password"))

            current = request.form.get("current_password", "")
            new = request.form.get("new_password", "")
            confirm = request.form.get("confirm_password", "")

            connection = get_connection()

            try:
                row = connection.execute(
                    "SELECT password_hash FROM staff WHERE id = ?", (staff["id"],)
                ).fetchone()

                if row is None or not check_password_hash(row["password_hash"], current):
                    flash("Your current password is incorrect.")
                elif len(new) < STAFF_MIN_SELF:
                    flash(f"New password must contain at least {STAFF_MIN_SELF} characters.")
                elif new != confirm:
                    flash("The new passwords do not match.")
                else:
                    connection.execute(
                        "UPDATE staff SET password_hash = ? WHERE id = ?",
                        (generate_password_hash(new), staff["id"]),
                    )
                    _log(connection, staff["id"], "staff_password_changed", "")
                    connection.commit()
                    flash("Password changed successfully.")
                    return redirect(url_for("staff_dashboard"))
            finally:
                connection.close()

            return redirect(url_for("staff_account_password"))

        return render_template(
            "staff_account_password.html",
            staff=staff,
            staff_role=get_staff_role(staff["id"]),
            csrf_token=get_csrf_token(),
            min_length=STAFF_MIN_SELF,
        )

    # -----------------------------------
    # SUPER ADMIN GUARD
    # -----------------------------------

    def _admin():
        staff = require_staff_role("Super Admin")

        if staff is None:
            return None, redirect(url_for("staff_login"))

        if staff is False:
            flash("Only a Super Admin can open that page.")
            return None, redirect(url_for("staff_dashboard"))

        return staff, None

    def _render(template, staff, **context):
        return render_template(
            template, staff=staff, staff_role="Super Admin",
            csrf_token=get_csrf_token(), **context
        )

    # -----------------------------------
    # STAFF ACCOUNTS AND ROLES
    # -----------------------------------

    def _active_admins(connection):
        return connection.execute(
            """
            SELECT COUNT(*) AS n
            FROM staff
            JOIN staff_roles ON staff_roles.staff_id = staff.id
            JOIN roles ON roles.id = staff_roles.role_id
            WHERE roles.role_name = 'Super Admin'
              AND staff.active = 1 AND staff.deleted_at IS NULL
            """
        ).fetchone()["n"]

    def _is_admin(connection, staff_id):
        return connection.execute(
            """
            SELECT 1 FROM staff_roles JOIN roles ON roles.id = staff_roles.role_id
            WHERE staff_roles.staff_id = ? AND roles.role_name = 'Super Admin'
            """,
            (staff_id,),
        ).fetchone() is not None

    @app.route("/staff/manage/staff")
    def manage_staff():
        staff, redirect_response = _admin()

        if redirect_response:
            return redirect_response

        connection = get_connection()

        try:
            members = connection.execute(
                """
                SELECT staff.id, staff.full_name, staff.email, staff.phone,
                       staff.active, staff.created_at,
                       roles.id AS role_id, roles.role_name,
                       (SELECT MAX(login_at) FROM staff_sessions
                        WHERE staff_sessions.staff_id = staff.id) AS last_login,
                       (SELECT COUNT(*) FROM activity_logs
                        WHERE activity_logs.staff_id = staff.id) AS actions
                FROM staff
                LEFT JOIN staff_roles ON staff_roles.staff_id = staff.id
                LEFT JOIN roles ON roles.id = staff_roles.role_id
                WHERE staff.deleted_at IS NULL
                ORDER BY staff.id
                """
            ).fetchall()
            roles = connection.execute("SELECT id, role_name FROM roles ORDER BY id").fetchall()
        finally:
            connection.close()

        return _render("manage_staff.html", staff, members=members, roles=roles)

    @app.route("/staff/manage/staff/create", methods=["POST"])
    def staff_create():
        staff, redirect_response = _admin()

        if redirect_response:
            return redirect_response

        if not validate_csrf():
            return redirect(url_for("manage_staff"))

        full_name = request.form.get("full_name", "").strip()
        email = request.form.get("email", "").strip().lower()
        phone = request.form.get("phone", "").strip()
        password = request.form.get("password", "")

        try:
            role_id = int(request.form.get("role_id", ""))
        except ValueError:
            role_id = None

        if not (full_name and email and password and role_id):
            flash("Fill in name, email, password and choose a role.")
        elif not looks_like_email(email):
            flash("Enter a valid email address.")
        elif phone and len(phone_key(phone)) != 10:
            flash("Enter a valid phone number (or leave it blank).")
        elif len(password) < STAFF_MIN_ADMIN:
            flash(f"Password must contain at least {STAFF_MIN_ADMIN} characters.")
        else:
            connection = get_connection()

            try:
                if connection.execute("SELECT 1 FROM roles WHERE id = ?", (role_id,)).fetchone() is None:
                    flash("Choose a valid role.")
                else:
                    cursor = connection.execute(
                        """
                        INSERT INTO staff (full_name, email, phone, password_hash, active)
                        VALUES (?, ?, ?, ?, 1)
                        """,
                        (full_name, email, phone or None, generate_password_hash(password)),
                    )
                    connection.execute(
                        "INSERT INTO staff_roles (staff_id, role_id) VALUES (?, ?)",
                        (cursor.lastrowid, role_id),
                    )
                    _log(connection, staff["id"], "staff_created", f"{email}")
                    connection.commit()
                    flash(f"Staff account created for {full_name}. They can log in with that email and password.")
            except sqlite3.IntegrityError:
                connection.rollback()
                flash("A staff account with that email already exists.")
            finally:
                connection.close()

        return redirect(url_for("manage_staff"))

    @app.route("/staff/manage/staff/<int:staff_id>/role", methods=["POST"])
    def staff_set_role(staff_id):
        staff, redirect_response = _admin()

        if redirect_response:
            return redirect_response

        if not validate_csrf():
            return redirect(url_for("manage_staff"))

        try:
            role_id = int(request.form.get("role_id", ""))
        except ValueError:
            role_id = None

        connection = get_connection()

        try:
            target = connection.execute(
                "SELECT id, full_name FROM staff WHERE id = ? AND deleted_at IS NULL",
                (staff_id,),
            ).fetchone()
            role = connection.execute(
                "SELECT role_name FROM roles WHERE id = ?", (role_id,)
            ).fetchone()

            if target is None or role is None:
                flash("Staff member or role not found.")
            elif target["id"] == staff["id"]:
                flash("You cannot change your own role.")
            elif (
                _is_admin(connection, staff_id)
                and role["role_name"] != "Super Admin"
                and _active_admins(connection) <= 1
            ):
                flash("There must always be at least one Super Admin.")
            else:
                connection.execute("DELETE FROM staff_roles WHERE staff_id = ?", (staff_id,))
                connection.execute(
                    "INSERT INTO staff_roles (staff_id, role_id) VALUES (?, ?)",
                    (staff_id, role_id),
                )
                connection.execute(
                    "UPDATE staff_sessions SET active = 0, logout_at = CURRENT_TIMESTAMP "
                    "WHERE staff_id = ? AND active = 1",
                    (staff_id,),
                )
                _log(connection, staff["id"], "staff_role_changed", f"{target['full_name']} -> {role['role_name']}")
                connection.commit()
                flash(f"{target['full_name']} is now {role['role_name']}.")
        finally:
            connection.close()

        return redirect(url_for("manage_staff"))

    @app.route("/staff/manage/staff/<int:staff_id>/toggle", methods=["POST"])
    def staff_toggle_active(staff_id):
        staff, redirect_response = _admin()

        if redirect_response:
            return redirect_response

        if not validate_csrf():
            return redirect(url_for("manage_staff"))

        connection = get_connection()

        try:
            target = connection.execute(
                "SELECT id, full_name, active FROM staff WHERE id = ? AND deleted_at IS NULL",
                (staff_id,),
            ).fetchone()

            if target is None:
                flash("Staff member not found.")
            elif target["id"] == staff["id"]:
                flash("You cannot deactivate your own account.")
            elif target["active"] and _is_admin(connection, staff_id) and _active_admins(connection) <= 1:
                flash("There must always be at least one active Super Admin.")
            else:
                new_state = 0 if target["active"] else 1
                connection.execute("UPDATE staff SET active = ? WHERE id = ?", (new_state, staff_id))

                if not new_state:
                    connection.execute(
                        "UPDATE staff_sessions SET active = 0, logout_at = CURRENT_TIMESTAMP "
                        "WHERE staff_id = ? AND active = 1",
                        (staff_id,),
                    )

                _log(connection, staff["id"], "staff_activated" if new_state else "staff_deactivated", target["full_name"])
                connection.commit()
                flash(f"{target['full_name']} is now {'active' if new_state else 'deactivated'}.")
        finally:
            connection.close()

        return redirect(url_for("manage_staff"))

    @app.route("/staff/manage/staff/<int:staff_id>/password", methods=["POST"])
    def staff_admin_set_password(staff_id):
        staff, redirect_response = _admin()

        if redirect_response:
            return redirect_response

        if not validate_csrf():
            return redirect(url_for("manage_staff"))

        password = request.form.get("password", "")

        if len(password) < STAFF_MIN_ADMIN:
            flash(f"Password must contain at least {STAFF_MIN_ADMIN} characters.")
            return redirect(url_for("manage_staff"))

        connection = get_connection()

        try:
            target = connection.execute(
                "SELECT id, full_name FROM staff WHERE id = ? AND deleted_at IS NULL",
                (staff_id,),
            ).fetchone()

            if target is None:
                flash("Staff member not found.")
            else:
                connection.execute(
                    "UPDATE staff SET password_hash = ? WHERE id = ?",
                    (generate_password_hash(password), staff_id),
                )
                if staff_id != staff["id"]:
                    connection.execute(
                        "UPDATE staff_sessions SET active = 0, logout_at = CURRENT_TIMESTAMP "
                        "WHERE staff_id = ? AND active = 1",
                        (staff_id,),
                    )
                _log(connection, staff["id"], "staff_password_set", target["full_name"])
                connection.commit()
                flash(f"New password saved for {target['full_name']}. It works at the staff login page right away.")
        finally:
            connection.close()

        return redirect(url_for("manage_staff"))

    @app.route("/staff/manage/staff/<int:staff_id>/delete", methods=["POST"])
    def staff_delete(staff_id):
        staff, redirect_response = _admin()

        if redirect_response:
            return redirect_response

        if not validate_csrf():
            return redirect(url_for("manage_staff"))

        connection = get_connection()

        try:
            target = connection.execute(
                "SELECT id, full_name FROM staff WHERE id = ? AND deleted_at IS NULL",
                (staff_id,),
            ).fetchone()

            if target is None:
                flash("Staff member not found.")
                return redirect(url_for("manage_staff"))

            if target["id"] == staff["id"]:
                flash("You cannot delete your own account.")
                return redirect(url_for("manage_staff"))

            if _is_admin(connection, staff_id) and _active_admins(connection) <= 1:
                flash("There must always be at least one Super Admin.")
                return redirect(url_for("manage_staff"))

            history = 0

            for query in (
                "SELECT COUNT(*) FROM activity_logs WHERE staff_id = ?",
                "SELECT COUNT(*) FROM check_ins WHERE checked_in_by = ?",
                "SELECT COUNT(*) FROM ticket_scans WHERE staff_id = ?",
                "SELECT COUNT(*) FROM announcements WHERE created_by = ?",
                "SELECT COUNT(*) FROM refund_requests WHERE reviewed_by = ? OR decided_by = ? OR processed_by = ?",
                "SELECT COUNT(*) FROM payment_disputes WHERE raised_by = ? OR resolved_by = ?",
            ):
                params = (staff_id,) * query.count("?")
                history += connection.execute(query, params).fetchone()[0]

            connection.execute("DELETE FROM staff_roles WHERE staff_id = ?", (staff_id,))
            connection.execute("DELETE FROM staff_sessions WHERE staff_id = ?", (staff_id,))
            connection.execute("DELETE FROM password_resets WHERE account_type = 'staff' AND account_id = ?", (staff_id,))

            if history:
                # Keep the audit trail: the work they did stays on record.
                connection.execute(
                    """
                    UPDATE staff
                    SET full_name = ?, email = ?, phone = NULL, active = 0,
                        password_hash = ?, deleted_at = CURRENT_TIMESTAMP
                    WHERE id = ?
                    """,
                    (
                        f"Deleted staff #{staff_id}",
                        f"deleted-staff-{staff_id}@deleted.invalid",
                        generate_password_hash(secrets.token_hex(16)),
                        staff_id,
                    ),
                )
                outcome = "removed (their past work stays on the audit log)"
            else:
                connection.execute("DELETE FROM staff WHERE id = ?", (staff_id,))
                outcome = "deleted"

            _log(connection, staff["id"], "staff_deleted", target["full_name"])
            connection.commit()
            flash(f"{target['full_name']} was {outcome}.")

        except sqlite3.Error:
            connection.rollback()
            flash("That staff account could not be deleted.")
        finally:
            connection.close()

        return redirect(url_for("manage_staff"))

    # -----------------------------------
    # GUEST ACCOUNTS
    # -----------------------------------

    @app.route("/staff/manage/guests")
    def manage_guests():
        staff, redirect_response = _admin()

        if redirect_response:
            return redirect_response

        query = request.args.get("q", "").strip()[:60]

        try:
            page = max(1, int(request.args.get("page", "1")))
        except ValueError:
            page = 1

        per_page = 25
        where = "WHERE users.deleted_at IS NULL"
        params = []

        if query:
            escaped = query.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            where += (
                " AND (users.full_name LIKE ? ESCAPE '\\' OR users.email LIKE ? ESCAPE '\\' "
                "OR users.phone LIKE ? ESCAPE '\\')"
            )
            params = [f"%{escaped}%"] * 3

        connection = get_connection()

        try:
            total = connection.execute(
                f"SELECT COUNT(*) AS n FROM users {where}", params
            ).fetchone()["n"]

            guests = connection.execute(
                f"""
                SELECT users.id, users.full_name, users.email, users.phone,
                       users.profile_photo, users.created_at,
                       (SELECT COUNT(*) FROM tickets
                        WHERE tickets.user_id = users.id AND tickets.status = 'active') AS tickets,
                       (SELECT COALESCE(SUM(amount), 0) FROM payments
                        WHERE payments.user_id = users.id AND payments.status = 'verified') AS paid
                FROM users {where}
                ORDER BY users.id DESC LIMIT ? OFFSET ?
                """,
                params + [per_page, (page - 1) * per_page],
            ).fetchall()
        finally:
            connection.close()

        return _render(
            "manage_guests.html", staff, guests=guests, query=query,
            page=page, pages=max(1, -(-total // per_page)), total=total,
        )

    @app.route("/staff/manage/guests/create", methods=["POST"])
    def guest_create():
        staff, redirect_response = _admin()

        if redirect_response:
            return redirect_response

        if not validate_csrf():
            return redirect(url_for("manage_guests"))

        full_name = request.form.get("full_name", "").strip()
        email = request.form.get("email", "").strip().lower()
        phone = request.form.get("phone", "").strip()
        password = request.form.get("password", "")

        if not all([full_name, email, phone, password]):
            flash("Fill in every field to add a guest.")
        elif not looks_like_email(email):
            flash("Enter a valid email address.")
        elif len(phone_key(phone)) != 10:
            flash("Enter a valid phone number, for example 0712345678.")
        elif len(password) < GUEST_MIN_ADMIN:
            flash(f"Password must contain at least {GUEST_MIN_ADMIN} characters.")
        else:
            connection = get_connection()

            try:
                connection.execute(
                    "INSERT INTO users (full_name, email, phone, password_hash) VALUES (?, ?, ?, ?)",
                    (full_name, email, phone, generate_password_hash(password)),
                )
                _log(connection, staff["id"], "guest_created", email)
                connection.commit()
                flash(f"Guest account created for {full_name}. They can log in with that email and password.")
            except sqlite3.IntegrityError:
                connection.rollback()
                flash("A guest with that email or phone number already exists.")
            finally:
                connection.close()

        return redirect(url_for("manage_guests"))

    @app.route("/staff/manage/guests/<int:user_id>/password", methods=["POST"])
    def guest_admin_set_password(user_id):
        staff, redirect_response = _admin()

        if redirect_response:
            return redirect_response

        if not validate_csrf():
            return redirect(url_for("manage_guests"))

        password = request.form.get("password", "")

        if len(password) < GUEST_MIN_ADMIN:
            flash(f"Password must contain at least {GUEST_MIN_ADMIN} characters.")
            return redirect(url_for("manage_guests"))

        connection = get_connection()

        try:
            guest = connection.execute(
                "SELECT id, full_name FROM users WHERE id = ? AND deleted_at IS NULL",
                (user_id,),
            ).fetchone()

            if guest is None:
                flash("Guest not found.")
            else:
                connection.execute(
                    "UPDATE users SET password_hash = ? WHERE id = ?",
                    (generate_password_hash(password), user_id),
                )
                _log(connection, staff["id"], "guest_password_set", guest["full_name"])
                connection.commit()
                flash(f"New password saved for {guest['full_name']}. It works at the login page right away.")
        finally:
            connection.close()

        return redirect(url_for("manage_guests"))

    @app.route("/staff/manage/guests/<int:user_id>/delete", methods=["POST"])
    def guest_delete(user_id):
        staff, redirect_response = _admin()

        if redirect_response:
            return redirect_response

        if not validate_csrf():
            return redirect(url_for("manage_guests"))

        connection = get_connection()

        try:
            guest = connection.execute(
                "SELECT * FROM users WHERE id = ? AND deleted_at IS NULL", (user_id,)
            ).fetchone()

            if guest is None:
                flash("Guest not found.")
                return redirect(url_for("manage_guests"))

            has_payments = connection.execute(
                "SELECT COUNT(*) AS n FROM payments WHERE user_id = ?", (user_id,)
            ).fetchone()["n"]

            if has_payments:
                # Payments are financial records: keep them, remove the person.
                connection.execute(
                    "UPDATE tickets SET status = 'cancelled' WHERE user_id = ?", (user_id,)
                )
                connection.execute(
                    """
                    UPDATE users
                    SET full_name = ?, email = ?, phone = ?, password_hash = ?,
                        profile_photo = NULL, deleted_at = CURRENT_TIMESTAMP
                    WHERE id = ?
                    """,
                    (
                        "Deleted guest",
                        f"deleted-guest-{user_id}@deleted.invalid",
                        f"deleted-{user_id}",
                        generate_password_hash(secrets.token_hex(16)),
                        user_id,
                    ),
                )
                connection.execute("DELETE FROM notifications WHERE user_id = ?", (user_id,))
                connection.execute(
                    "DELETE FROM password_resets WHERE account_type = 'guest' AND account_id = ?",
                    (user_id,),
                )
                outcome = "removed. Their payments stay on the finance records under “Deleted guest”"
            else:
                connection.execute("DELETE FROM notifications WHERE user_id = ?", (user_id,))
                connection.execute("DELETE FROM registrations WHERE user_id = ?", (user_id,))
                connection.execute("DELETE FROM cancellation_requests WHERE user_id = ?", (user_id,))
                connection.execute(
                    "DELETE FROM password_resets WHERE account_type = 'guest' AND account_id = ?",
                    (user_id,),
                )
                connection.execute("DELETE FROM users WHERE id = ?", (user_id,))
                outcome = "deleted"

            _log(connection, staff["id"], "guest_deleted", guest["full_name"])
            connection.commit()
            _delete_photo(guest["profile_photo"])
            flash(f"{guest['full_name']} was {outcome}.")

        except sqlite3.Error:
            connection.rollback()
            flash("That guest account could not be deleted.")
        finally:
            connection.close()

        return redirect(url_for("manage_guests"))

    # -----------------------------------
    # DATABASE BROWSER (read-only view of every table)
    # -----------------------------------

    def _tables(connection):
        return list_tables(connection)

    @app.route("/staff/database")
    def database_browser():
        staff, redirect_response = _admin()

        if redirect_response:
            return redirect_response

        connection = get_connection()

        try:
            tables = [
                {"name": name, "rows": connection.execute(f'SELECT COUNT(*) FROM "{name}"').fetchone()[0]}
                for name in _tables(connection)
            ]
        finally:
            connection.close()

        return _render("database_browser.html", staff, tables=tables, table=None)

    @app.route("/staff/database/<table>")
    def database_table(table):
        staff, redirect_response = _admin()

        if redirect_response:
            return redirect_response

        connection = get_connection()

        try:
            if table not in _tables(connection):
                flash("That table does not exist.")
                return redirect(url_for("database_browser"))

            columns = table_columns(connection, table)
            query = request.args.get("q", "").strip()[:60]

            try:
                page = max(1, int(request.args.get("page", "1")))
            except ValueError:
                page = 1

            per_page = 25
            where, params = "", []

            if query:
                escaped = query.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
                searchable = [c for c in columns if c not in SENSITIVE_COLUMNS]
                where = "WHERE " + " OR ".join(
                    f'CAST("{c}" AS TEXT) LIKE ? ESCAPE \'\\\'' for c in searchable
                )
                params = [f"%{escaped}%"] * len(searchable)

            total = connection.execute(
                f'SELECT COUNT(*) FROM "{table}" {where}', params
            ).fetchone()[0]

            rows = connection.execute(
                f'SELECT * FROM "{table}" {where} ORDER BY 1 DESC LIMIT ? OFFSET ?',
                params + [per_page, (page - 1) * per_page],
            ).fetchall()

            display = []

            for row in rows:
                cells = []

                for column in columns:
                    value = row[column]

                    if column in SENSITIVE_COLUMNS and value:
                        value = "••••••••"
                    elif isinstance(value, str) and len(value) > 90:
                        value = value[:90] + "…"

                    cells.append("" if value is None else value)

                display.append(cells)

            tables = [{"name": n, "rows": None} for n in _tables(connection)]

        finally:
            connection.close()

        return _render(
            "database_browser.html", staff, tables=tables, table=table,
            columns=columns, rows=display, total=total, query=query,
            page=page, pages=max(1, -(-total // per_page)),
        )

    # -----------------------------------
    # STAFF ACTIVITY MONITOR
    # -----------------------------------

    @app.route("/staff/activity")
    def activity_monitor():
        staff, redirect_response = _admin()

        if redirect_response:
            return redirect_response

        try:
            staff_filter = int(request.args.get("staff_id", "0"))
        except ValueError:
            staff_filter = 0

        try:
            page = max(1, int(request.args.get("page", "1")))
        except ValueError:
            page = 1

        per_page = 40
        where, params = "", []

        if staff_filter:
            where = "WHERE activity_logs.staff_id = ?"
            params = [staff_filter]

        connection = get_connection()

        try:
            members = connection.execute(
                """
                SELECT staff.id, staff.full_name, roles.role_name,
                       (SELECT MAX(login_at) FROM staff_sessions WHERE staff_id = staff.id) AS last_login,
                       (SELECT COUNT(*) FROM activity_logs WHERE staff_id = staff.id
                          AND created_at >= datetime('now', '-7 days')) AS week_actions,
                       (SELECT COUNT(*) FROM ticket_scans WHERE staff_id = staff.id) AS scans,
                       (SELECT COUNT(*) FROM staff_sessions WHERE staff_id = staff.id
                          AND active = 1 AND logout_at IS NULL) AS online
                FROM staff
                LEFT JOIN staff_roles ON staff_roles.staff_id = staff.id
                LEFT JOIN roles ON roles.id = staff_roles.role_id
                WHERE staff.deleted_at IS NULL
                ORDER BY staff.full_name
                """
            ).fetchall()

            total = connection.execute(
                f"SELECT COUNT(*) AS n FROM activity_logs {where}", params
            ).fetchone()["n"]

            logs = connection.execute(
                f"""
                SELECT activity_logs.*, staff.full_name, roles.role_name
                FROM activity_logs
                LEFT JOIN staff ON staff.id = activity_logs.staff_id
                LEFT JOIN staff_roles ON staff_roles.staff_id = staff.id
                LEFT JOIN roles ON roles.id = staff_roles.role_id
                {where}
                ORDER BY activity_logs.id DESC LIMIT ? OFFSET ?
                """,
                params + [per_page, (page - 1) * per_page],
            ).fetchall()
        finally:
            connection.close()

        return _render(
            "activity_monitor.html", staff, members=members, logs=logs,
            staff_filter=staff_filter, page=page,
            pages=max(1, -(-total // per_page)), total=total,
        )
