"""Profile pictures.

An upload is accepted only when Pillow can decode it as a PNG, JPEG, WebP or GIF image within the size limits. It is then cropped
to a square, scaled to 256x256 and written again as a PNG: the stored file contains only pixels (no metadata such as GPS location,
no embedded scripts, no polyglot payload). One file per user id; the user id comes from the session, never from the request.
"""
from __future__ import annotations

import io
import os

from config import Config

SIZE = 256
ALLOWED_FORMATS = {"PNG", "JPEG", "WEBP", "GIF"}
MAX_PIXELS = 40_000_000          # refuses decompression bombs before any pixel is decoded


class AvatarError(ValueError):
    pass


def path_for(user_id: int) -> str:
    return os.path.join(Config.AVATAR_DIR, f"{int(user_id)}.png")


def exists(user_id: int) -> bool:
    return os.path.isfile(path_for(user_id))


def version(user_id: int) -> int | None:
    """Changes whenever the picture changes, so the browser does not show a cached older one."""
    try:
        return int(os.path.getmtime(path_for(user_id)))
    except OSError:
        return None


def save(user_id: int, data: bytes) -> None:
    from PIL import Image, ImageOps, UnidentifiedImageError

    if not data:
        raise AvatarError("Choose an image file.")
    if len(data) > Config.AVATAR_MAX_BYTES:
        raise AvatarError(f"The image is larger than {Config.AVATAR_MAX_BYTES // (1024 * 1024)} MB.")
    try:
        with Image.open(io.BytesIO(data)) as probe:
            if probe.format not in ALLOWED_FORMATS:
                raise AvatarError("Use a PNG, JPEG, WebP or GIF image.")
            if probe.width * probe.height > MAX_PIXELS:
                raise AvatarError("The image has too many pixels.")
            probe.verify()
        with Image.open(io.BytesIO(data)) as img:
            img.seek(0)
            img = ImageOps.exif_transpose(img)
            img = img.convert("RGBA")
            img = ImageOps.fit(img, (SIZE, SIZE), method=Image.LANCZOS)
            out = io.BytesIO()
            img.save(out, format="PNG", optimize=True)
    except AvatarError:
        raise
    except (UnidentifiedImageError, OSError, ValueError, Image.DecompressionBombError) as exc:
        raise AvatarError("This file is not an image that can be used.") from exc
    os.makedirs(Config.AVATAR_DIR, exist_ok=True)
    target = path_for(user_id)
    tmp = target + ".tmp"
    with open(tmp, "wb") as fh:
        fh.write(out.getvalue())
    os.replace(tmp, target)


def delete(user_id: int) -> bool:
    try:
        os.remove(path_for(user_id))
        return True
    except FileNotFoundError:
        return False
