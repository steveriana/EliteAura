"""Brand assets served from the site root: favicon, web app manifest, service worker."""

import json
from pathlib import Path

from flask import Response, send_from_directory, url_for

IMG_FOLDER = Path(__file__).resolve().parent / "static" / "img"

SERVICE_WORKER = """\
// Elite Aura: minimal service worker.
// It makes the site installable as an app on a phone; it does not cache
// anything, so guests always see live tickets, prices and availability.
self.addEventListener('install', function () { self.skipWaiting(); });
self.addEventListener('activate', function (event) { event.waitUntil(self.clients.claim()); });
self.addEventListener('fetch', function () {});
"""


def register_brand_routes(app):

    @app.route("/favicon.ico")
    def favicon():
        response = send_from_directory(IMG_FOLDER, "favicon.ico", mimetype="image/x-icon")
        response.headers["Cache-Control"] = "public, max-age=86400"
        return response

    @app.route("/manifest.webmanifest")
    def web_manifest():
        def icon(name, size, purpose):
            return {
                "src": url_for("static", filename=f"img/{name}"),
                "sizes": f"{size}x{size}",
                "type": "image/png",
                "purpose": purpose,
            }

        manifest = {
            "name": "Elite Aura",
            "short_name": "Elite Aura",
            "description": "Book • Pay • Attend. Experience more.",
            "id": "/",
            "start_url": "/",
            "scope": "/",
            "display": "standalone",
            "orientation": "portrait-primary",
            "background_color": "#0b0420",
            "theme_color": "#0b0420",
            "icons": [
                icon("logo-192.png", 192, "any"),
                icon("logo-512.png", 512, "any"),
                icon("maskable-192.png", 192, "maskable"),
                icon("maskable-512.png", 512, "maskable"),
            ],
            "shortcuts": [
                {"name": "My tickets", "url": "/ticket"},
                {"name": "Upcoming events", "url": "/#events"},
                {"name": "Contact us", "url": "/contact"},
                {"name": "Staff login", "url": "/staff/login"},
            ],
        }

        return Response(
            json.dumps(manifest),
            mimetype="application/manifest+json",
            headers={"Cache-Control": "public, max-age=3600"},
        )

    @app.route("/sw.js")
    def service_worker():
        return Response(
            SERVICE_WORKER,
            mimetype="application/javascript",
            headers={"Cache-Control": "no-cache", "Service-Worker-Allowed": "/"},
        )
