"""
The original PIR scans an IDR's Construction Reports ZIP carries (Phase 2c): each property's live PIR pages, as stored
in the pir-images bucket (a PNG a page), made into one PDF, a JPEG a page. The ZIP is the response's body, which Vercel
caps at 4.5 MB, so the scans take what the reports leave of MAX_ZIP_BYTES; one that doesn't fit, or can't be fetched, is
left out and named in a text file. The reports themselves always go in.
"""

import io
import logging
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Optional

from PIL import Image
from reportlab.lib.utils import ImageReader
from reportlab.pdfgen.canvas import Canvas

from api.core.config import PIR_IMAGE_BUCKET_NAME
from api.storage.client import download_file

logger = logging.getLogger(__name__)

# The most the ZIP's files may come to, under Vercel's 4.5 MB response limit
MAX_ZIP_BYTES = 4 * 1024 * 1024
JPEG_QUALITY = 80
# A page's long side in the PDF, in points: a letter page's
LONG_SIDE = 792.0
# How many pages are fetched and converted at once
WORKERS = 3
# How long a page's second, last try waits after its first one failed
RETRY_SECONDS = 0.5
SCAN_PREFIX = "ORIGINAL_PIR_"
MISSING_FILENAME = "SCANS_NOT_INCLUDED.txt"
UNAVAILABLE = "the scan couldn't be read; try the download again"
TOO_LARGE = "too large for this download; open the PIR in ICID to see it"


def _fetch(image_path: str) -> bytes:
    """
    Fetch one page's scan, trying once more after RETRY_SECONDS when the first try fails in any way (both logged).
    Takes its path in the pir-images bucket.
    Returns the file's bytes; raises the second try's error when that fails too.
    """
    try:
        return download_file(image_path, PIR_IMAGE_BUCKET_NAME)
    except Exception as exc:  # noqa: BLE001 - a dropped connection, a timeout or Storage's own error alike
        logger.warning("PIR scan %s: first fetch failed, trying once more: %s", image_path, exc)
    time.sleep(RETRY_SECONDS)
    try:
        content = download_file(image_path, PIR_IMAGE_BUCKET_NAME)
    except Exception as exc:
        logger.warning("PIR scan %s: second fetch failed too: %s", image_path, exc)
        raise
    logger.warning("PIR scan %s: second fetch succeeded", image_path)
    return content


def _jpeg(image_path: str) -> Optional[bytes]:
    """
    Fetch one page's scan and make it a JPEG, best-effort.
    Takes its path in the pir-images bucket.
    Returns the JPEG's bytes, or None when it can't be fetched or read (logged).
    """
    try:
        with Image.open(io.BytesIO(_fetch(image_path))) as image:
            if image.mode in ("RGBA", "LA", "P"):
                # A see-through scan prints on white
                clear = image.convert("RGBA")
                page = Image.new("RGB", clear.size, "white")
                page.paste(clear, mask=clear.getchannel("A"))
            else:
                page = image.convert("RGB")
            buffer = io.BytesIO()
            page.save(buffer, "JPEG", quality=JPEG_QUALITY)
            return buffer.getvalue()
    except Exception as exc:  # noqa: BLE001 - a missing scan mustn't stop the reports
        logger.warning("PIR scan %s unavailable for the Construction Reports: %s", image_path, exc)
        return None


def _pdf(pages: list[bytes]) -> bytes:
    """
    Put JPEGs in one PDF, a page each, as large as a letter page either way up.
    Takes the JPEGs, in page order.
    Returns the PDF's bytes.
    """
    buffer = io.BytesIO()
    canvas = Canvas(buffer)
    for page in pages:
        image = ImageReader(io.BytesIO(page))
        width, height = image.getSize()
        ratio = LONG_SIDE / max(width, height)
        canvas.setPageSize((width * ratio, height * ratio))
        canvas.drawImage(image, 0, 0, width * ratio, height * ratio)
        canvas.showPage()
    canvas.save()
    return buffer.getvalue()


def scan_pdfs(pages: list[dict[str, Any]]) -> dict[str, Optional[bytes]]:
    """
    Make each property's scan one PDF, its pages fetched a few at a time.
    Takes the pages (list_report_scans: property_id, image_path; in page order).
    Returns {property id: its PDF's bytes, or None when any of its pages can't be read}; a property without pages has none.
    """
    with ThreadPoolExecutor(WORKERS) as workers:
        images = list(workers.map(_jpeg, [page["image_path"] for page in pages]))
    by_property: dict[str, list[Optional[bytes]]] = {}
    for page, image in zip(pages, images):
        by_property.setdefault(str(page["property_id"]), []).append(image)
    return {key: _pdf(found) if all(found) else None for key, found in by_property.items()}


def with_scans(reports: list[tuple[str, str, bytes]], scans: dict[str, Optional[bytes]]) -> list[tuple[str, bytes]]:
    """
    List the ZIP's files: each report, its property's scan right after it when there is one and it fits, and last, when any scan is left out, the text file naming them and why.
    Takes the reports (property id, file name, PDF) and the scans (scan_pdfs).
    Returns [(file name, bytes)].
    """
    room = MAX_ZIP_BYTES - sum(len(content) for _, _, content in reports)
    files: list[tuple[str, bytes]] = []
    missing: list[str] = []
    for property_id, name, content in reports:
        files.append((name, content))
        if property_id not in scans:
            continue
        scan_name = SCAN_PREFIX + name.replace("_construction_report", "")
        scan = scans[property_id]
        if scan is None:
            missing.append(f"{scan_name}: {UNAVAILABLE}")
        elif len(scan) > room:
            logger.warning("%s left out of the Construction Reports: %d bytes, %d left", scan_name, len(scan), room)
            missing.append(f"{scan_name}: {TOO_LARGE}")
        else:
            room -= len(scan)
            files.append((scan_name, scan))
    if missing:
        text = "Original PIR scans not in this download:\r\n\r\n" + "\r\n".join(missing) + "\r\n"
        files.append((MISSING_FILENAME, text.encode("utf-8")))
    return files
