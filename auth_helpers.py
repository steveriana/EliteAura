"""
Shared sign-in helpers (staff sessions, roles, CSRF) used by the app
and by the feature modules.
"""

import uuid
from urllib.parse import urlsplit

from flask import flash, request, session

from database import get_connection


def is_loopback_request():
    host = urlsplit("//" + request.host).hostname
    return (
        request.remote_addr in {"127.0.0.1", "::1"}
        and host in {"localhost", "127.0.0.1", "::1"}
    )


def get_authenticated_staff(required_role=None):

    staff_id = session.get("staff_id")
    session_token = session.get("staff_session_token")

    if not staff_id or not session_token:
        return None

    connection = get_connection()

    try:
        staff = connection.execute(
            """
            SELECT staff.id, staff.full_name
            FROM staff
            JOIN staff_sessions
                ON staff_sessions.staff_id = staff.id
            WHERE staff.id = ?
              AND staff_sessions.session_token = ?
              AND staff_sessions.active = 1
              AND staff_sessions.logout_at IS NULL
              AND staff.active = 1
            """,
            (staff_id, session_token)
        ).fetchone()

        if staff is None:
            return None

        if required_role:
            role = connection.execute(
                """
                SELECT 1
                FROM staff_roles
                JOIN roles ON roles.id = staff_roles.role_id
                WHERE staff_roles.staff_id = ?
                  AND roles.role_name = ?
                """,
                (staff_id, required_role)
            ).fetchone()

            if role is None:
                return None

        connection.execute(
            """
            UPDATE staff_sessions
            SET last_seen = CURRENT_TIMESTAMP
            WHERE session_token = ?
            """,
            (session_token,)
        )
        connection.commit()

        return {
            "id": staff["id"],
            "full_name": staff["full_name"]
        }

    finally:
        connection.close()


def get_staff_role(staff_id):
    connection = get_connection()
    try:
        rows = connection.execute(
            """
            SELECT roles.role_name
            FROM staff_roles
            JOIN roles ON roles.id = staff_roles.role_id
            WHERE staff_roles.staff_id = ?
            """,
            (staff_id,),
        ).fetchall()
        if len(rows) != 1:
            return None
        return rows[0]["role_name"]
    finally:
        connection.close()


def require_staff_role(role_name):
    staff = get_authenticated_staff()
    if staff is None:
        session.clear()
        return None
    if get_staff_role(staff["id"]) != role_name:
        return False
    return staff


def get_csrf_token():
    token = session.get("csrf_token")
    if not token:
        token = uuid.uuid4().hex
        session["csrf_token"] = token
    return token


def validate_csrf():
    if request.form.get("csrf_token") != session.get("csrf_token"):
        flash("Your session expired. Please try again.")
        return False
    return True
