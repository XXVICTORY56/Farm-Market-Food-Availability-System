"""Harvest-lot images: validated JPG/PNG uploads stored as BLOBs in MySQL.

Images live in the database, so they remain available after the application
restarts. Rows that only hold an external file path are also supported; if
that file is missing or unreadable the GUI shows a placeholder instead of failing.
"""
from __future__ import annotations

import io
from pathlib import Path

from PIL import Image, UnidentifiedImageError

from ..config import settings
from ..db import NotFound, ValidationError, query, query_one, transaction
from .common import require_farm_access

ALLOWED = {"JPEG": "image/jpeg", "PNG": "image/png"}
EXTENSIONS = {".jpg": "JPEG", ".jpeg": "JPEG", ".png": "PNG"}


def validate_image(filename: str, data: bytes) -> str:
    """Return the MIME type, or raise ValidationError. Checks extension, size and real content."""
    ext = Path(filename or "").suffix.lower()
    if ext not in EXTENSIONS:
        raise ValidationError("Only JPG and PNG images can be uploaded.")
    if not data:
        raise ValidationError("The uploaded file is empty.")
    if len(data) > settings.max_image_bytes:
        raise ValidationError(f"The image is too large (maximum {settings.max_image_bytes // (1024 * 1024)} MB).")
    try:
        with Image.open(io.BytesIO(data)) as img:
            fmt = img.format
            img.verify()  # detects truncated / corrupted files
    except (UnidentifiedImageError, OSError, SyntaxError):
        raise ValidationError("The file is not a valid JPG or PNG image.") from None
    if fmt not in ALLOWED:
        raise ValidationError("Only JPG and PNG images can be uploaded.")
    if fmt != EXTENSIONS[ext]:
        raise ValidationError(f"The file extension ({ext}) does not match its content ({fmt}).")
    return ALLOWED[fmt]


def add_image(user: dict, lot_id, filename: str, data: bytes) -> int:
    mime = validate_image(filename, data)
    safe_name = Path(filename).name[:120]
    with transaction() as cur:
        cur.execute("SELECT cc.farm_id FROM HarvestLots hl JOIN CropCycles cc ON cc.cycle_id = hl.cycle_id "
                    "WHERE hl.lot_id = %s", (lot_id,))
        row = cur.fetchone()
        if not row:
            raise NotFound("Harvest lot not found.")
        require_farm_access(cur, user, row["farm_id"])
        cur.execute("INSERT INTO HarvestLotImages (lot_id, file_name, mime_type, image_data, file_size, uploaded_by) "
                    "VALUES (%s, %s, %s, %s, %s, %s)", (lot_id, safe_name, mime, data, len(data), user["user_id"]))
        return cur.lastrowid


def deactivate_image(user: dict, image_id) -> None:
    with transaction() as cur:
        cur.execute("SELECT cc.farm_id FROM HarvestLotImages i JOIN HarvestLots hl ON hl.lot_id = i.lot_id "
                    "JOIN CropCycles cc ON cc.cycle_id = hl.cycle_id WHERE i.image_id = %s", (image_id,))
        row = cur.fetchone()
        if not row:
            raise NotFound("Image not found.")
        require_farm_access(cur, user, row["farm_id"])
        cur.execute("UPDATE HarvestLotImages SET is_active = FALSE WHERE image_id = %s", (image_id,))


def list_images(lot_id) -> list[dict]:
    return query("SELECT i.image_id, i.lot_id, i.file_name, i.mime_type, i.file_size, i.file_path, i.uploaded_at, "
                 "u.full_name AS uploaded_by_name FROM HarvestLotImages i JOIN Users u ON u.user_id = i.uploaded_by "
                 "WHERE i.lot_id = %s AND i.is_active = TRUE ORDER BY i.uploaded_at, i.image_id", (lot_id,))


def get_image(image_id) -> tuple[bytes, str] | None:
    """Image bytes and MIME type, or None when the image is unavailable (missing file, corrupt data)."""
    row = query_one("SELECT image_data, file_path, mime_type FROM HarvestLotImages "
                    "WHERE image_id = %s AND is_active = TRUE", (image_id,))
    if not row:
        return None
    data = row["image_data"]
    if data is None and row["file_path"]:
        path = Path(row["file_path"])
        if not path.is_absolute():
            path = Path(settings.image_dir).parent / path
        try:
            data = path.read_bytes()
        except OSError:
            return None
    if not data:
        return None
    try:
        with Image.open(io.BytesIO(data)) as img:
            img.verify()
    except Exception:
        return None
    return bytes(data), row["mime_type"]


PLACEHOLDER_SVG = (
    '<svg xmlns="http://www.w3.org/2000/svg" width="480" height="320" viewBox="0 0 480 320">'
    '<rect width="480" height="320" fill="#eceae4"/>'
    '<path d="M190 200l40-50 30 35 20-25 40 40z" fill="#c9c4b8"/><circle cx="210" cy="125" r="16" fill="#c9c4b8"/>'
    '<text x="240" y="250" font-family="sans-serif" font-size="18" fill="#6b665c" text-anchor="middle">'
    'Image unavailable</text></svg>'
)
