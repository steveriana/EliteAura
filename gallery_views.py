"""Public event gallery and Super Admin gallery management."""
from flask import (render_template, request, redirect, url_for, flash,
                   session, send_from_directory, abort)
from datetime import datetime, timedelta, timezone
from database import get_connection, DB_FOLDER
from auth_helpers import require_staff_role, validate_csrf, get_staff_role
from profile_media import save_profile_photo as save_image

FOLDER = DB_FOLDER / "uploads" / "gallery"
CATEGORIES = {"promo": "Promotion", "venue": "Venue",
              "celebration": "Celebration", "background": "Page background"}


def register_gallery_routes(app):
    @app.before_request
    def allow_batch_upload():
        if request.endpoint == "manage_gallery":
            try:
                request.max_content_length = 40 * 1024 * 1024
            except AttributeError:
                pass  # older Flask keeps the 8 MB app limit

    def load(where="", values=()):
        db = get_connection()
        try:
            photos = db.execute(
                "SELECT g.*, e.event_name FROM gallery_photos g "
                "LEFT JOIN event e ON e.id = g.event_id " + where +
                " ORDER BY e.event_date DESC, g.event_id, g.id DESC", values).fetchall()
            events = db.execute(
                "SELECT id, event_name FROM event ORDER BY event_date DESC").fetchall()
            return photos, events
        finally:
            db.close()

    @app.route("/gallery")
    def gallery():
        where, values = "WHERE g.category != 'background'", []
        event_id = request.args.get("event", type=int)
        mine = bool(request.args.get("mine") and session.get("user_id"))
        if event_id:
            where += " AND g.event_id = ?"
            values.append(event_id)
        if mine:
            where += (" AND g.event_id IN (SELECT event_id FROM tickets "
                      "WHERE user_id = ? AND status = 'active')")
            values.append(session["user_id"])
        upcoming = bool(request.args.get("upcoming"))
        if upcoming:
            where += " AND e.event_date >= ? AND e.archived_at IS NULL"
            values.append(datetime.now(timezone(timedelta(hours=3))).date().isoformat())
        photos, events = load(where, values)
        background, _ = load("WHERE g.category = 'background'")
        return render_template("gallery.html", photos=photos, events=events,
                               selected=event_id, mine=mine, labels=CATEGORIES,
                               background=background[0] if background else None)

    @app.route("/gallery/media/<filename>")
    def gallery_media(filename):
        return send_from_directory(FOLDER, filename)

    @app.route("/staff/gallery", methods=["GET", "POST"])
    def manage_gallery():
        staff = require_staff_role("Super Admin")
        if not staff:
            return redirect(url_for("staff_login"))
        if request.method == "POST":
            if not validate_csrf():
                return redirect(url_for("manage_gallery"))
            db = get_connection()
            try:
                delete_id = request.form.get("delete", type=int)
                if delete_id:
                    row = db.execute("SELECT filename FROM gallery_photos WHERE id = ?",
                                     (delete_id,)).fetchone()
                    if row:
                        db.execute("DELETE FROM gallery_photos WHERE id = ?", (delete_id,))
                        db.commit()
                        (FOLDER / row["filename"]).unlink(missing_ok=True)
                        flash("Picture deleted.")
                else:
                    category = request.form.get("category")
                    event_id = request.form.get("event_id", type=int)
                    is_background = category == "background"
                    files = [f for f in request.files.getlist("photos") if f.filename]
                    valid_event = db.execute("SELECT 1 FROM event WHERE id = ?",
                                             (event_id,)).fetchone()
                    if category not in CATEGORIES or not files or not (is_background or valid_event):
                        flash("Choose an event, a type and at least one picture.")
                        return redirect(url_for("manage_gallery"))
                    saved = 0
                    for upload in files[:1] if is_background else files:
                        try:
                            path = save_image(upload, FOLDER, 1920)
                        except (ValueError, OSError):
                            flash(f"Could not upload {upload.filename}.")
                            continue
                        if is_background:
                            for old in db.execute("SELECT filename FROM gallery_photos "
                                                  "WHERE category = 'background'"):
                                (FOLDER / old["filename"]).unlink(missing_ok=True)
                            db.execute("DELETE FROM gallery_photos WHERE category = 'background'")
                        db.execute(
                            "INSERT INTO gallery_photos (event_id, category, caption, filename) "
                            "VALUES (?, ?, ?, ?)",
                            (None if is_background else event_id, category,
                             request.form.get("caption", "").strip()[:200], path.name))
                        db.commit()
                        saved += 1
                    flash(f"{saved} picture(s) published.")
            finally:
                db.close()
            return redirect(url_for("manage_gallery"))
        photos, events = load()
        return render_template("manage_gallery.html", photos=photos, events=events,
                               labels=CATEGORIES,
                               staff=staff, staff_role="Super Admin")
