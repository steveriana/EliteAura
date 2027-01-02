"""
Event background images for the Elite Aura booking page.

Uploads are checked by their real file contents (not the file name), given a
random server-made name, and stored under DATA_DIR/uploads/events/.
Legacy files under static/uploads/events/ remain readable and are not copied.
Works with or without Pillow: when Pillow is installed the image is also
resized and re-encoded (this removes hidden camera/location metadata).
"""

import io
import re
import secrets
from pathlib import Path

from database import DB_FOLDER

EVENT_IMAGE_FOLDER = (
    DB_FOLDER / "uploads" / "events"
)
LEGACY_EVENT_IMAGE_FOLDER = (
    Path(__file__).resolve().parent / "static" / "uploads" / "events"
)

MAX_IMAGE_BYTES = 8 * 1024 * 1024
MAX_PIXELS = 40_000_000
MAX_SIDE = 1920

_SAFE_NAME = re.compile(r"^event-\d+-[0-9a-f]{16}\.(jpg|png|webp)$")


def detect_image_type(data):
    """Return 'jpg', 'png', 'webp' or None, judged from the file's bytes."""

    if data[:3] == b"\xff\xd8\xff":
        return "jpg"

    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "png"

    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"

    return None


def save_event_image(file_storage, event_id):
    """
    Validate and store an uploaded image.
    Returns the new file name, or raises ValueError with a message
    that is safe to show to the Super Admin.
    """

    data = file_storage.stream.read(MAX_IMAGE_BYTES + 1)

    if not data:
        raise ValueError("The file is empty.")

    if len(data) > MAX_IMAGE_BYTES:
        raise ValueError("That image is too large. Use one under 8 MB.")

    extension = detect_image_type(data)

    if extension is None:
        raise ValueError("Please upload a JPG, PNG or WebP image.")

    output = data

    try:
        from PIL import Image, ImageOps
    except ImportError:
        Image = None

    if Image is not None:
        try:
            probe = Image.open(io.BytesIO(data))
            width, height = probe.size

            if width * height > MAX_PIXELS:
                raise ValueError("That image has too many pixels. Use a smaller one.")

            image = Image.open(io.BytesIO(data))
            image = ImageOps.exif_transpose(image)
            image = image.convert("RGB")
            image.thumbnail((MAX_SIDE, MAX_SIDE))

            buffer = io.BytesIO()
            image.save(buffer, format="JPEG", quality=85, optimize=True)
            output = buffer.getvalue()
            extension = "jpg"

        except ValueError:
            raise
        except Exception:
            raise ValueError("That image file could not be read. Try another one.")

    EVENT_IMAGE_FOLDER.mkdir(parents=True, exist_ok=True)

    filename = f"event-{int(event_id)}-{secrets.token_hex(8)}.{extension}"
    (EVENT_IMAGE_FOLDER / filename).write_bytes(output)

    return filename


def delete_event_image(filename):
    """Delete a stored image. Only server-made names are ever touched."""

    if not filename or not _SAFE_NAME.match(str(filename)):
        return

    for folder in (EVENT_IMAGE_FOLDER, LEGACY_EVENT_IMAGE_FOLDER):
        try:
            (folder / filename).unlink()
        except OSError:
            pass
