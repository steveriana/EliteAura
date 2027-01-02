"""Contact page (WhatsApp) and the Super Admin settings that control it."""

import os
import re
from urllib.parse import quote

from flask import (
    flash, g, redirect, render_template, request, session, url_for,
)

from auth_helpers import (
    get_authenticated_staff, get_csrf_token, get_staff_role,
    require_staff_role, validate_csrf,
)
from database import get_connection
from qr_generator import make_qr_svg

DEFAULT_HOURS = "Every day, 8:00 AM – 8:00 PM (EAT)"
DEFAULT_MESSAGE = "Hello Elite Aura, I need some help."

TOPICS = (
    ("🎟️", "Ticket help", "Hello Elite Aura, I need help with my ticket."),
    ("💳", "Payment issue", "Hello Elite Aura, I have a question about my M-Pesa payment."),
    ("↩️", "Refund question", "Hello Elite Aura, I would like to ask about a refund."),
    ("📅", "Event information", "Hello Elite Aura, I would like more information about an event."),
)


def normalize_whatsapp(raw):
    """
    Return the number as digits with country code (e.g. 254712345678),
    or None when it does not look like a phone number.
    """

    text = re.sub(r"[\s\-().]", "", str(raw or ""))

    if not text:
        return None

    if text.startswith("+"):
        digits = text[1:]
    elif text.startswith("00"):
        digits = text[2:]
    elif text.startswith("0") and len(text) == 10:
        digits = "254" + text[1:]
    else:
        digits = text

    if not digits.isdigit() or not 9 <= len(digits) <= 15:
        return None

    return digits


def pretty_number(digits):
    if digits.startswith("254") and len(digits) == 12:
        return f"+254 {digits[3:6]} {digits[6:9]} {digits[9:]}"

    return "+" + digits


def load_contact():
    """Contact settings for the current request (cached on flask.g)."""

    if "site_contact" in g:
        return g.site_contact

    values = {}
    connection = get_connection()

    try:
        for row in connection.execute(
            "SELECT key, value FROM site_settings WHERE key LIKE 'contact_%'"
        ).fetchall():
            values[row["key"]] = row["value"]
    finally:
        connection.close()

    number = normalize_whatsapp(values.get("contact_whatsapp") or os.getenv("WHATSAPP_NUMBER", ""))
    message = values.get("contact_message") or DEFAULT_MESSAGE

    g.site_contact = {
        "configured": bool(number),
        "number": number or "",
        "pretty": pretty_number(number) if number else "",
        "hours": values.get("contact_hours") or DEFAULT_HOURS,
        "message": message,
        "link": (f"https://wa.me/{number}?text={quote(message)}" if number else ""),
    }
    return g.site_contact


def register_contact_routes(app):

    @app.context_processor
    def inject_contact():
        return {"site_contact": load_contact}

    @app.route("/contact")
    def contact():
        info = load_contact()
        name = ""

        if session.get("user_id"):
            name = (session.get("user_name") or "").strip()

        topics = []

        if info["configured"]:
            for icon, label, text in TOPICS:
                full = text + (f" My name is {name}." if name else "")
                topics.append({
                    "icon": icon,
                    "label": label,
                    "link": f"https://wa.me/{info['number']}?text={quote(full)}",
                })

        qr_svg = make_qr_svg(f"https://wa.me/{info['number']}") if info["configured"] else ""

        return render_template(
            "contact.html", info=info, topics=topics, qr_svg=qr_svg,
            is_admin=bool(session.get("staff_id")),
        )

    # -----------------------------------
    # SUPER ADMIN: CONTACT SETTINGS
    # -----------------------------------

    @app.route("/staff/settings", methods=["GET", "POST"])
    def site_settings():
        staff = require_staff_role("Super Admin")

        if staff is None:
            return redirect(url_for("staff_login"))

        if staff is False:
            flash("Only a Super Admin can open that page.")
            return redirect(url_for("staff_dashboard"))

        connection = get_connection()

        try:
            if request.method == "POST":
                if not validate_csrf():
                    return redirect(url_for("site_settings"))

                number = normalize_whatsapp(request.form.get("whatsapp", ""))
                hours = request.form.get("hours", "").strip()[:80] or DEFAULT_HOURS
                message = request.form.get("message", "").strip()[:200] or DEFAULT_MESSAGE

                if number is None:
                    flash("Enter a valid WhatsApp number, for example 0712345678 or +254712345678.")
                    return redirect(url_for("site_settings"))

                for key, value in (
                    ("contact_whatsapp", number),
                    ("contact_hours", hours),
                    ("contact_message", message),
                ):
                    connection.execute(
                        """
                        INSERT INTO site_settings (key, value) VALUES (?, ?)
                        ON CONFLICT(key) DO UPDATE SET value = excluded.value,
                            updated_at = CURRENT_TIMESTAMP
                        """,
                        (key, value),
                    )

                connection.execute(
                    "INSERT INTO activity_logs (staff_id, action, description) VALUES (?, ?, ?)",
                    (staff["id"], "contact_settings_changed", "WhatsApp contact updated"),
                )
                connection.commit()
                flash("Contact settings saved. The Contact page is updated.")
                return redirect(url_for("site_settings"))

            g.pop("site_contact", None)
            info = load_contact()

        finally:
            connection.close()

        return render_template(
            "site_settings.html", staff=staff, staff_role="Super Admin",
            csrf_token=get_csrf_token(), info=info,
        )
