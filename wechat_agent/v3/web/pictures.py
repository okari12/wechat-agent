"""Clean untrusted public images for publication. Keep clean originals intact."""

from io import BytesIO

from ..media import library, vision
from ..workspace import assets


def _static(image):
    """Rebuild frame zero from pixels. Never copy image.info, EXIF, GPS or XMP to the new file."""
    from PIL import Image, ImageOps

    # WeChat 4.x treats WebP files as documents, even for a single clean frame.
    keep_png = image.format == "PNG"
    image.seek(0)
    upright = ImageOps.exif_transpose(image)
    upright.thumbnail((2560, 2560))
    alpha = "A" in upright.getbands() or "transparency" in upright.info
    mode = "RGBA" if alpha else "RGB"
    clean = Image.new(mode, upright.size)
    clean.paste(upright.convert(mode))
    for edge in (2560, 1600, 1080, 896):
        clean.thumbnail((edge, edge))
        output = BytesIO()
        if alpha or keep_png:
            clean.save(output, "PNG")
            mime = "image/png"
        else:
            clean.save(output, "JPEG", quality=90)
            mime = "image/jpeg"
        if output.tell() <= assets.MAX_IMAGE:
            return output.getvalue(), mime
    raise ValueError("media_too_large")


def original_image(raw):
    """The preview and the delivered bytes must depict the same upright, static frame."""
    try:
        if len(raw) > assets.MAX_IMAGE:
            return "media_too_large"
        mime, _ = library.inspect_bytes(raw)
        from PIL import Image

        with Image.open(BytesIO(raw), formats=tuple(library.FORMAT)) as image:
            image.load()
            if (image.format not in ("JPEG", "PNG") or getattr(image, "is_animated", False)
                    or max(image.size) > 4096 or image.getexif()
                    or image.info.keys() - {"jfif", "jfif_version", "jfif_unit", "jfif_density",
                                            "dpi", "transparency", "loop", "background", "timestamp", "duration"}):
                raw, mime = _static(image)
        preview = vision.normalized_png(raw, limit=1080)
        if len(preview) > assets.MAX_IMAGE:
            preview = vision.normalized_png(raw, limit=896)
        if len(preview) > assets.MAX_IMAGE:
            return "media_too_large"
        return raw, mime, preview
    except (OSError, ValueError, TypeError, KeyError, SyntaxError, OverflowError, ImportError):
        return "media_unreadable"
