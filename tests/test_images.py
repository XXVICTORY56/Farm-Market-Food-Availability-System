"""Image upload validation, storage and graceful handling of unavailable images."""
from __future__ import annotations

import io

import pytest
from PIL import Image

from farm_market.db import PermissionDenied, ValidationError
from farm_market.services import images


def png_bytes(fmt="PNG"):
    buf = io.BytesIO()
    Image.new("RGB", (40, 30), (200, 50, 50)).save(buf, format=fmt)
    return buf.getvalue()


def test_valid_upload_is_stored_and_retrievable(users):
    image_id = images.add_image(users["khalid"], 2, "tomatoes.png", png_bytes())
    data, mime = images.get_image(image_id)
    assert mime == "image/png" and data == png_bytes()
    jpg_id = images.add_image(users["khalid"], 2, "tomatoes.jpg", png_bytes("JPEG"))
    assert images.get_image(jpg_id)[1] == "image/jpeg"


@pytest.mark.parametrize("name,data,msg", [
    ("notes.txt", b"hello", "Only JPG and PNG"),
    ("fake.png", b"not really an image", "not a valid"),
    ("empty.png", b"", "empty"),
    ("mismatch.jpg", None, "does not match"),
    ("anim.gif", None, "Only JPG and PNG"),
])
def test_invalid_uploads_rejected(users, name, data, msg):
    if data is None:
        data = png_bytes()
    with pytest.raises(ValidationError, match=msg):
        images.add_image(users["khalid"], 2, name, data)


def test_oversized_upload_rejected(users):
    big = b"\x89PNG" + b"0" * (6 * 1024 * 1024)
    with pytest.raises(ValidationError, match="too large"):
        images.add_image(users["khalid"], 2, "big.png", big)


def test_only_lot_owner_can_upload(users):
    with pytest.raises(PermissionDenied):
        images.add_image(users["mariam"], 2, "x.png", png_bytes())
    with pytest.raises(PermissionDenied):
        images.add_image(users["omar"], 2, "x.png", png_bytes())


def test_missing_external_file_is_handled_gracefully(db):
    assert images.get_image(7) is None          # seed row 7 points at a file that does not exist
    assert images.get_image(99999) is None      # unknown id


def test_removed_image_is_hidden_but_kept(users):
    images.deactivate_image(users["khalid"], 1)
    assert images.get_image(1) is None
    assert all(i["image_id"] != 1 for i in images.list_images(1))
