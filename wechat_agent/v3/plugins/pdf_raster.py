"""Single page codec. Read a verified byte stream only. No URL, path or device integration."""
import io
import sys


def raster(raw, page, expected):
    import pypdfium2 as pdfium

    with pdfium.PdfDocument(raw) as doc:
        if len(doc) != expected or not 1 <= page <= expected:
            raise ValueError
        selected = doc[page-1]
        width, height = selected.get_size()
        if not 1 <= min(width, height) <= max(width, height) <= 14400:
            raise ValueError
        bitmap = selected.render(scale=min(2, 1800 / max(width, height)), draw_annots=False)
        buf = io.BytesIO()
        bitmap.to_pil().convert("RGB").save(buf, format="PNG")
        return buf.getvalue()


if __name__ == "__main__":
    try:
        if sys.platform != "win32":
            import resource

            resource.setrlimit(resource.RLIMIT_CPU, (5, 6))
            resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
            if sys.platform == "linux":
                resource.setrlimit(resource.RLIMIT_AS, (384 << 20, 384 << 20))
        result = raster(sys.stdin.buffer.read(4 << 20), int(sys.argv[2]), int(sys.argv[3]))
        if len(result) > 4 << 20:
            raise ValueError
        sys.stdout.buffer.write(result)
    except ImportError:
        sys.exit(4)
    except Exception:  # noqa: BLE001 - never forward decoder errors
        sys.exit(2)
