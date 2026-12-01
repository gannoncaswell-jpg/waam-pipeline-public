from __future__ import annotations

import math
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import tempfile
import time
import warnings

import numpy as np

from . import run_packet_layout as spec

PX_PER_MM = 12.0
RENDER_DPI = 300
MAX_SIDE_PX = 6000
MAX_PAGE_OBJECTS = 5000
MAX_FORM_DEPTH = 8
CORNER_ORDER = (0, 1, 3, 2)


def _quad_sides(page_family) -> tuple[float, float]:
    tl, tr, bl = (np.array(box.center) for box in page_family.fiducials[:3])
    across, down = float(np.linalg.norm(tr - tl)), float(np.linalg.norm(bl - tl))
    return max(across, down), min(across, down)


_QUAD_LONG_MM, _QUAD_SHORT_MM = _quad_sides(spec.FAMILIES["landscape"])
if any(abs(a - b) > 1e-6 for family in spec.FAMILIES.values()
       for a, b in zip(_quad_sides(family), (_QUAD_LONG_MM, _QUAD_SHORT_MM))):
    raise RuntimeError("page families must share one fiducial quad shape")


INK_LEVEL = 0.72
LIGHT_LEVEL = 0.95
LIGHT_SIGMAS = 2.25


TRACE_LENGTH_PX = 12
TRACE_WIDTH_PX = 0.8
TRACE_SIGMAS = 3.0
TRACE_CONTRAST = 0.012
TRACE_MM = 2.5
FRINGE_PX = 2
REVIEW_GAMMA = 2.0
MIN_COMPONENT_MM2 = 0.12
INK_MM2 = 0.45
TALL_FRACTION = 0.3


DIGIT_HEIGHT_PX = 20
MIN_STROKE = 0.16

RETRIES = ((13, 20, 0.16), (10, 24, 0.13))
RETRY_CONFIDENCE = 40.0
TESSERACT_PROCESSES = 4
NARROW_ONE = 0.38
SEARCH_MM = 2.5
_QR_TEXT = re.compile(r"WRL1:RL-[0-9]{6,9}:[A-Z2-7]{5}:[0-9]{1,3}:[0-9]{1,3}:WAAM-RL-[0-9]{2}:[A-Z]{1,2}:"
                      r"([MI]):([0-9]{1,2}):[A-Z2-7]{16}")


class Refused(Exception):


    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def _cv2():
    import cv2
    cv2.setNumThreads(1)
    return cv2


def _inspect(raw_page, number: int, max_pixels: int) -> None:

    import ctypes
    import pypdfium2.raw as pdfium_c
    count, pixels, stack = 0, 0, [(None, 0)]
    while stack:
        form, depth = stack.pop()
        total = pdfium_c.FPDFPage_CountObjects(raw_page) if form is None else pdfium_c.FPDFFormObj_CountObjects(form)
        for position in range(max(0, total)):
            item = (pdfium_c.FPDFPage_GetObject(raw_page, position) if form is None
                    else pdfium_c.FPDFFormObj_GetObject(form, position))
            count += 1
            if count > MAX_PAGE_OBJECTS:
                raise Refused("page-complex", f"PDF page {number} draws more than {MAX_PAGE_OBJECTS} objects; "
                                              f"a scanned page holds a few. Upload the scan itself.")
            kind = pdfium_c.FPDFPageObj_GetType(item)
            if kind == pdfium_c.FPDF_PAGEOBJ_IMAGE:
                width, height = ctypes.c_uint(), ctypes.c_uint()
                if pdfium_c.FPDFImageObj_GetImagePixelSize(item, ctypes.byref(width), ctypes.byref(height)):
                    pixels += width.value * height.value
                    if width.value * height.value > max_pixels or pixels > 2 * max_pixels:
                        raise Refused("pixels", f"PDF page {number} holds an image of {width.value} x {height.value} "
                                                f"pixels; scan at 300-600 dpi.")
            elif kind == pdfium_c.FPDF_PAGEOBJ_FORM:
                if depth >= MAX_FORM_DEPTH:
                    raise Refused("page-complex", f"PDF page {number} nests its drawing too deeply.")
                stack.append((item, depth + 1))


def _render(document, index: int, max_pixels: int) -> np.ndarray:
    page = document[index]
    try:
        _inspect(page.raw, index + 1, max_pixels)
        width, height = page.get_size()

        if not (144 <= min(width, height) and max(width, height) <= 72 * 24):
            raise Refused("page-size", f"PDF page {index + 1} is not a letter-sized page.")
        scale = min(RENDER_DPI / 72, MAX_SIDE_PX / max(width, height))
        if width * height * scale * scale > max_pixels:
            scale = math.sqrt(max_pixels / (width * height))
        bitmap = page.render(scale=scale, grayscale=True, may_draw_forms=False, draw_annots=False)
        try:
            image = np.array(bitmap.to_numpy(), copy=True)
        finally:
            bitmap.close()
    finally:
        page.close()
    if image.ndim == 3:
        image = image[..., 0] if image.shape[2] == 1 else image[..., :3].mean(axis=2).astype(np.uint8)
    return image


def _undumpable() -> None:


    if sys.platform.startswith("linux"):
        import ctypes
        ctypes.CDLL(None).prctl(4, 0, 0, 0, 0)


def _isolated(function, arguments: tuple, seconds: float | None, number: int, scratch: Path):


    if seconds is None or not hasattr(os, "fork"):
        try:
            return function(*arguments)
        except Refused as exc:
            return exc
    import json
    import resource
    image_path, error_path = scratch / "render.npy", scratch / "render.json"
    pid = os.fork()
    if pid == 0:
        code = 3
        try:
            _undumpable()
            budget = max(1, int(seconds))
            resource.setrlimit(resource.RLIMIT_CPU, (budget, budget + 1))
            np.save(image_path, function(*arguments), allow_pickle=False)
            code = 0
        except Refused as exc:
            error_path.write_text(json.dumps({"code": exc.code, "message": str(exc)[:300]}), encoding="utf-8")
            code = 2
        except BaseException:
            code = 3
        finally:
            os._exit(code)
    _, status = os.waitpid(pid, 0)
    try:
        if os.WIFEXITED(status) and os.WEXITSTATUS(status) == 0:
            return np.load(image_path, allow_pickle=False)
        if os.WIFEXITED(status) and os.WEXITSTATUS(status) == 2:
            error = json.loads(error_path.read_text(encoding="utf-8"))
            return Refused(str(error["code"])[:40], str(error["message"])[:300])
        if os.WIFSIGNALED(status) and os.WTERMSIG(status) in (signal.SIGXCPU, signal.SIGKILL):
            return Refused("page-time", f"PDF page {number} took more than {seconds:.0f} s to draw; "
                                        f"upload the scan itself, not a converted document.")
        return Refused("page-limits", f"PDF page {number} could not be drawn within the server's limits.")
    finally:
        for path in (image_path, error_path):
            path.unlink(missing_ok=True)


def _pdf_pages(path: Path, max_pages: int, max_pixels: int, page_seconds: float | None = None):
    import pypdfium2
    try:
        document = pypdfium2.PdfDocument(str(path))
    except Exception:
        raise Refused("pdf", "The PDF could not be opened (damaged or password-protected).") from None
    try:
        count = len(document)
        if count < 1:
            raise Refused("pdf", "The PDF has no pages.")
        if count > max_pages:
            raise Refused("pages", f"The PDF has {count} pages; upload at most {max_pages} at a time.")
        for index in range(count):
            yield _isolated(_render, (document, index, max_pixels), page_seconds, index + 1, path.parent)
    finally:
        document.close()


def _image(path: Path, max_pixels: int) -> np.ndarray:
    from PIL import Image, ImageOps
    Image.MAX_IMAGE_PIXELS = max_pixels
    with warnings.catch_warnings():
        warnings.simplefilter("error", Image.DecompressionBombWarning)
        try:
            with Image.open(path, formats=("JPEG", "PNG")) as image:
                if image.width * image.height > max_pixels:
                    raise Refused("pixels", f"The image is {image.width} x {image.height} pixels; the limit is "
                                            f"{max_pixels // 1_000_000} megapixels.")
                longest = max(image.size)
                if image.format == "JPEG" and longest > MAX_SIDE_PX:

                    image.draft("L", (image.width * MAX_SIDE_PX // longest, image.height * MAX_SIDE_PX // longest))
                image = ImageOps.exif_transpose(image)
                gray = image.convert("L")
        except (Image.DecompressionBombError, Image.DecompressionBombWarning):
            raise Refused("pixels", f"The image has more than {max_pixels // 1_000_000} megapixels.") from None
        except (OSError, SyntaxError, ValueError, EOFError):
            raise Refused("image", "The image could not be read (damaged or not a JPEG/PNG).") from None
    return np.asarray(gray)


def load_pages(path: Path, kind: str, *, max_pages: int, max_pixels: int, page_seconds: float | None = None):


    cv2 = _cv2()
    if kind == "pdf":
        source = _pdf_pages(path, max_pages, max_pixels, page_seconds)
    else:
        source = iter([_image(path, max_pixels)])
    for image in source:
        if isinstance(image, Refused):
            yield image
            continue
        if min(image.shape[:2]) < 400:
            refusal = Refused("small", "The image is too small to read: photograph or scan the whole page.")
            if kind != "pdf":
                raise refusal
            yield refusal
            continue
        longest = max(image.shape[:2])
        if longest > MAX_SIDE_PX:
            factor = MAX_SIDE_PX / longest
            image = cv2.resize(image, None, fx=factor, fy=factor, interpolation=cv2.INTER_AREA)
        yield image


def flatten(gray: np.ndarray) -> np.ndarray:

    cv2 = _cv2()
    factor = min(1.0, 900 / max(gray.shape))
    small = cv2.resize(gray, None, fx=factor, fy=factor, interpolation=cv2.INTER_AREA) if factor < 1 else gray

    size = max(15, int(max(small.shape) * 0.14)) | 1
    background = cv2.morphologyEx(small, cv2.MORPH_CLOSE, cv2.getStructuringElement(cv2.MORPH_RECT, (size, size)))
    background = cv2.GaussianBlur(background, (0, 0), size / 4)
    background = cv2.resize(background, (gray.shape[1], gray.shape[0]), interpolation=cv2.INTER_LINEAR)
    return np.clip(gray.astype(np.float32) / np.maximum(background.astype(np.float32), 16.0), 0.0, 1.0)


def _squares(dark: np.ndarray, longest: int) -> list[dict]:

    cv2 = _cv2()
    contours, hierarchy = cv2.findContours(dark, cv2.RETR_CCOMP, cv2.CHAIN_APPROX_SIMPLE)
    found = []
    if hierarchy is None:
        return found
    hierarchy = hierarchy[0]
    low, high = (longest * 0.005) ** 2, (longest * 0.07) ** 2
    for index, contour in enumerate(contours):
        if hierarchy[index][3] != -1:
            continue
        area = cv2.contourArea(contour)
        if not low <= area <= high:
            continue
        (cx, cy), (w, h), _ = cv2.minAreaRect(contour)
        if min(w, h) < 3 or min(w, h) / max(w, h) < 0.72 or area / (w * h) < 0.82:
            continue
        hull = cv2.contourArea(cv2.convexHull(contour))
        if hull <= 0 or area / hull < 0.9:
            continue
        holes = []
        child = hierarchy[index][2]
        while child != -1:
            holes.append(contours[child])
            child = hierarchy[child][0]
        hole_area = sum(cv2.contourArea(hole) for hole in holes)
        hollow = False
        if hole_area / area > 0.04:
            biggest = max(holes, key=cv2.contourArea)
            moments = cv2.moments(biggest)
            ratio = cv2.contourArea(biggest) / area
            if not moments["m00"] or not 0.07 <= ratio <= 0.36 or hole_area - cv2.contourArea(biggest) > 0.03 * area:
                continue
            hx, hy = moments["m10"] / moments["m00"], moments["m01"] / moments["m00"]
            if math.hypot(hx - cx, hy - cy) > 0.2 * math.sqrt(area):
                continue
            hollow = True
        found.append({"x": cx, "y": cy, "side": math.sqrt(area), "hollow": hollow})
    return found


def _quad_score(points: np.ndarray, sides: np.ndarray) -> float | None:

    if sides.max() / sides.min() > 1.7:
        return None
    vectors = np.roll(points, -1, axis=0) - points
    cross = vectors[:, 0] * np.roll(vectors, -1, axis=0)[:, 1] - vectors[:, 1] * np.roll(vectors, -1, axis=0)[:, 0]
    if not (np.all(cross > 0) or np.all(cross < 0)):
        return None
    edges = np.hypot(vectors[:, 0], vectors[:, 1])
    pair_a, pair_b = (edges[0] + edges[2]) / 2, (edges[1] + edges[3]) / 2
    if min(edges[0], edges[2]) / max(edges[0], edges[2]) < 0.6 or min(edges[1], edges[3]) / max(edges[1], edges[3]) < 0.6:
        return None
    long, short = max(pair_a, pair_b), min(pair_a, pair_b)
    aspect, relative = _QUAD_LONG_MM / _QUAD_SHORT_MM, spec.FIDUCIAL_MM / _QUAD_LONG_MM
    size = sides.mean() / long
    if not 0.9 <= long / short <= 2.2 or not relative / 2.2 <= size <= relative * 2.2:
        return None
    return (abs(math.log(long / short / aspect)) + abs(math.log(size / relative))
            + abs(math.log(sides.max() / sides.min())) + abs(math.log(edges[0] / edges[2])) / 2
            + abs(math.log(edges[1] / edges[3])) / 2)


def _refine(norm: np.ndarray, x: float, y: float, side: float) -> tuple[float, float]:

    cv2 = _cv2()
    radius = int(side * 1.2) + 4
    x0, y0 = max(0, int(x) - radius), max(0, int(y) - radius)
    window = norm[y0:int(y) + radius, x0:int(x) + radius]
    mask = (window < 0.5).astype(np.uint8)
    count, labels, stats, centroids = cv2.connectedComponentsWithStats(mask, connectivity=8)
    if count < 2:
        return x, y
    target = np.array([x - x0, y - y0])
    best = min(range(1, count), key=lambda i: np.hypot(*(centroids[i] - target)) - stats[i, cv2.CC_STAT_AREA] * 1e-6)
    filled = cv2.morphologyEx((labels == best).astype(np.uint8), cv2.MORPH_CLOSE, np.ones((3, 3), np.uint8))

    contours, _ = cv2.findContours(filled, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_NONE)
    moments = cv2.moments(max(contours, key=cv2.contourArea))
    if not moments["m00"]:
        return x, y
    return x0 + moments["m10"] / moments["m00"], y0 + moments["m01"] / moments["m00"]


def find_fiducials(norm: np.ndarray) -> tuple[np.ndarray, int | None] | None:


    cv2 = _cv2()
    factor = min(1.0, 1600 / max(norm.shape))
    small = cv2.resize(norm, None, fx=factor, fy=factor, interpolation=cv2.INTER_AREA) if factor < 1 else norm
    dark = (small < 0.5).astype(np.uint8)
    candidates = sorted(_squares(dark, max(small.shape)), key=lambda c: -c["side"])[:18]
    best = None
    count = len(candidates)
    for a in range(count):
        for b in range(a + 1, count):
            for c in range(b + 1, count):
                for d in range(c + 1, count):
                    group = [candidates[i] for i in (a, b, c, d)]
                    points = np.array([[item["x"], item["y"]] for item in group])
                    centre = points.mean(axis=0)
                    order = np.argsort(np.arctan2(points[:, 1] - centre[1], points[:, 0] - centre[0]))
                    points = points[order]
                    group = [group[i] for i in order]
                    score = _quad_score(points, np.array([item["side"] for item in group]))
                    if score is not None and (best is None or score < best[0]):
                        best = (score, group)
    if best is None or best[0] > 1.2:
        return None
    group = best[1]
    centres = np.array([_refine(norm, item["x"] / factor, item["y"] / factor, item["side"] / factor)
                        for item in group], dtype=np.float64)
    hollow = [index for index, item in enumerate(group) if item["hollow"]]
    return centres, hollow[0] if len(hollow) == 1 else None


def _family_for(clockwise: np.ndarray, top_left: int) -> str:
    corners = np.roll(clockwise, -top_left, axis=0)
    edges = np.hypot(*(np.roll(corners, -1, axis=0) - corners).T)
    across = (edges[0] + edges[2]) / 2
    down = (edges[1] + edges[3]) / 2
    return "landscape" if across > down else "portrait"


def homography(clockwise: np.ndarray, top_left: int, family: str) -> np.ndarray:

    cv2 = _cv2()
    source = np.roll(clockwise, -top_left, axis=0).astype(np.float32)
    centres = [box.center for box in spec.FAMILIES[family].fiducials]
    target = np.array([centres[i] for i in CORNER_ORDER], dtype=np.float32) * PX_PER_MM
    return cv2.getPerspectiveTransform(source, target)


def _qr_symbol_mm(layout) -> np.ndarray:

    module = layout.qr.w / (spec.QR_MODULES + 2 * spec.QR_BORDER_MODULES)
    x0, y0 = layout.qr.x + spec.QR_BORDER_MODULES * module, layout.qr.y + spec.QR_BORDER_MODULES * module
    size = spec.QR_MODULES * module
    return np.array([[x0, y0], [x0 + size, y0], [x0 + size, y0 + size], [x0, y0 + size]])


def decode_qr(gray: np.ndarray) -> tuple[str, np.ndarray | None] | None:

    cv2 = _cv2()
    detector = cv2.QRCodeDetector()
    image = gray if gray.dtype == np.uint8 else np.clip(gray * 255, 0, 255).astype(np.uint8)
    longest = max(image.shape)
    scales = [factor for factor in (1.0, 0.5, 0.35, 2.0) if 300 <= longest * factor <= 7000]
    for factor in scales:
        scaled = image if factor == 1.0 else cv2.resize(
            image, None, fx=factor, fy=factor, interpolation=cv2.INTER_AREA if factor < 1 else cv2.INTER_CUBIC)
        _, otsu = cv2.threshold(scaled, 0, 255, cv2.THRESH_BINARY | cv2.THRESH_OTSU)
        block = max(31, int(max(scaled.shape) * 0.02) | 1)
        adaptive = cv2.adaptiveThreshold(scaled, 255, cv2.ADAPTIVE_THRESH_MEAN_C, cv2.THRESH_BINARY, block, 10)
        for candidate in (scaled, otsu, adaptive):
            try:
                text, points, _ = detector.detectAndDecode(candidate)
            except cv2.error:
                continue
            if text:
                corners = None if points is None else np.asarray(points, dtype=np.float64).reshape(-1, 2)[:4] / factor
                return text.strip(), corners
    return None


def decode_qr_at(region: np.ndarray, corners: np.ndarray) -> str | None:


    cv2 = _cv2()
    detector = cv2.QRCodeDetector()
    for factor in (2.0, 1.0, 3.0):
        scaled = cv2.resize(region, None, fx=factor, fy=factor, interpolation=cv2.INTER_CUBIC)
        points = (corners * factor).astype(np.float32).reshape(1, 4, 2)
        for level in (None, 0.5, 0.62, 0.4):
            image = scaled if level is None else (scaled >= level).astype(np.float32)
            try:
                text, _ = detector.decode(np.clip(image * 255, 0, 255).astype(np.uint8), points)
            except cv2.error:
                continue
            if text:
                return text.strip()
    return None


def _layout_for(text: str) -> spec.Layout:
    match = _QR_TEXT.fullmatch(text.strip())
    if not match:
        raise Refused("qr-format", "The QR code is not a WAAM run-log packet page.")
    try:
        return spec.layout("metric" if match[1] == "M" else "imperial", int(match[2]))
    except ValueError:
        raise Refused("qr-version", "This packet's layout version is not one this server reads.") from None


def _map(matrix: np.ndarray, points: np.ndarray) -> np.ndarray:
    homogeneous = np.c_[points, np.ones(len(points))] @ matrix.T
    return homogeneous[:, :2] / homogeneous[:, 2:3]


def _qr_error_mm(corners_px: np.ndarray, layout) -> float:


    return float(np.abs(corners_px - _qr_symbol_mm(layout) * PX_PER_MM).max()) / PX_PER_MM


def straighten(gray: np.ndarray) -> dict:


    cv2 = _cv2()
    norm = flatten(gray)
    found = find_fiducials(norm)
    if found is None:
        raise Refused("fiducials", "The four corner squares were not found. Photograph or scan the whole page, "
                                   "flat, with all four corners in view.")
    full = decode_qr(gray)
    centres, hollow = found
    named_layout = None
    if full is not None:
        try:
            named_layout = _layout_for(full[0])
        except Refused:
            pass
    qr_corners = named_layout is not None and full[1] is not None and len(full[1]) == 4
    choices = [hollow] if hollow is not None else [0, 1, 2, 3]
    best = None
    for top_left in choices:
        if named_layout is None:
            family = _family_for(centres, top_left)
        else:

            family = spec.family(named_layout.version)
            if not qr_corners and family != _family_for(centres, top_left):
                continue
        matrix = homography(centres, top_left, family)
        error = _qr_error_mm(_map(matrix, full[1]), named_layout) if qr_corners else None
        if best is None or (error is not None and (best[2] is None or error < best[2])):
            best = (top_left, family, error, matrix)
    if best is None:
        raise Refused("alignment", "The page orientation and the layout named by its QR code do not agree.")
    top_left, family, qr_error, matrix = best
    if hollow is None and qr_error is None:
        raise Refused("orientation", "The page's orientation could not be found: the hollow top-left corner "
                                     "square and the QR code are both unreadable.")
    page_family = spec.FAMILIES[family]
    width, height = round(page_family.page.w * PX_PER_MM), round(page_family.page.h * PX_PER_MM)
    page = cv2.warpPerspective(norm, matrix, (width, height), flags=cv2.INTER_LINEAR,
                               borderMode=cv2.BORDER_CONSTANT, borderValue=1.0)
    text = full[0] if full is not None else None
    if text is None:
        qr = page_family.qr
        left, top = qr.x - 3.0, qr.y - 3.0
        region = page[_px(top):_px(qr.bottom + 3.0), _px(left):_px(qr.right + 3.0)]
        local = decode_qr(np.clip(region * 255, 0, 255).astype(np.uint8))
        if local is not None and local[1] is not None and len(local[1]) == 4:
            qr_error = _qr_error_mm(local[1] + [_px(left), _px(top)], page_family)
        text = local[0] if local else decode_qr_at(region, (_qr_symbol_mm(page_family) - [left, top]) * PX_PER_MM)
    if qr_error is not None and qr_error > 4.0:
        raise Refused("alignment", "The corner squares and the QR code disagree about where the page is; "
                                   "photograph or scan the page again, flat.")
    if not text:
        raise Refused("qr", "The QR code could not be read. Make sure it is in focus and not covered.")
    corners = np.roll(centres, -top_left, axis=0)
    across = corners[1] - corners[0]
    return {"page": page, "text": text, "family": family, "qr_error_mm": qr_error, "hollow": hollow is not None,
            "fiducials": corners.round(1).tolist(), "angle": round(math.degrees(math.atan2(across[1], across[0])), 1)}


def _px(value_mm: float) -> int:
    return int(round(value_mm * PX_PER_MM))


def _row_template(boxes: list[spec.Box], origin: tuple[float, float], shape: tuple[int, int]) -> np.ndarray:
    cv2 = _cv2()
    template = np.zeros(shape, np.float32)
    for box in boxes:
        cv2.rectangle(template, (_px(box.x - origin[0]), _px(box.y - origin[1])),
                      (_px(box.right - origin[0]), _px(box.bottom - origin[1])), 1.0, 2)
    return cv2.GaussianBlur(template, (0, 0), 1.0)


def row_offset(page: np.ndarray, row: spec.Row, segment: spec.Segment | None = None) -> tuple[float, float, float]:


    cv2 = _cv2()
    if segment is None:
        boxes = [row.layer, row.pass_, row.initials] + [box for comb in row.combs for box in comb.boxes]
        left = min(row.layer.x, row.combs[0].boxes[0].x) - 1.0
        right = row.initials.right + 1.0
        top, bottom = row.layer.y - 1.0, row.layer.bottom + 1.0
    else:
        combs = [comb for comb in row.combs if comb.field in segment.fields]
        marks = [mark for mark in row.marks if mark.field in segment.marks]
        boxes = [segment.layer] + [box for comb in combs for box in comb.boxes] + [mark.box for mark in marks]
        left, right = segment.band.x - 1.0, segment.band.right + 1.0
        top, bottom = segment.band.y - 1.0, segment.band.bottom + 1.0
    x0, y0 = _px(left - SEARCH_MM), _px(top - SEARCH_MM)
    x1, y1 = _px(right + SEARCH_MM), _px(bottom + SEARCH_MM)
    strip = 1.0 - page[max(0, y0):y1, max(0, x0):x1]
    if strip.shape != (y1 - y0, x1 - x0):
        return 0.0, 0.0, 0.0
    horizontal = cv2.morphologyEx(strip, cv2.MORPH_OPEN, np.ones((1, _px(4.0)), np.uint8))
    vertical = cv2.morphologyEx(strip, cv2.MORPH_OPEN, np.ones((_px(6.0), 1), np.uint8))
    lines = np.maximum(horizontal, vertical)
    template = _row_template(boxes, (left, top), (_px(bottom - top), _px(right - left)))
    scores = cv2.matchTemplate(lines, template, cv2.TM_CCORR_NORMED)
    _, peak, _, (px, py) = cv2.minMaxLoc(scores)
    centre = _px(SEARCH_MM)
    if peak < 0.2 or scores[centre, centre] >= peak - 0.02:
        return 0.0, 0.0, float(peak)
    return (px - centre) / PX_PER_MM, (py - centre) / PX_PER_MM, float(peak)


def _crop(page: np.ndarray, box: spec.Box, offset: tuple[float, float]) -> np.ndarray:
    x0, y0 = _px(box.x + offset[0]), _px(box.y + offset[1])
    x1, y1 = _px(box.right + offset[0]), _px(box.bottom + offset[1])
    return page[max(0, y0):max(0, y1), max(0, x0):max(0, x1)]


def _mask(crop: np.ndarray, level: float) -> np.ndarray:
    mask = (crop < level).astype(np.uint8)
    height, width = mask.shape

    edge = max(2, _px(1.0))
    for columns in (range(edge), range(width - edge, width)):
        for column in columns:
            if mask[:, column].mean() > 0.8:
                mask[:, column] = 0
    for rows in (range(edge), range(height - edge, height)):
        for row in rows:
            if mask[row, :].mean() > 0.8:
                mask[row, :] = 0
    return mask


def _judge(mask: np.ndarray) -> tuple[str, np.ndarray | None, bool]:

    cv2 = _cv2()
    count, labels, stats, _ = cv2.connectedComponentsWithStats(mask, connectivity=8)
    minimum = MIN_COMPONENT_MM2 * PX_PER_MM ** 2
    keep = [i for i in range(1, count) if stats[i, cv2.CC_STAT_AREA] >= minimum]
    if not keep:
        return ("faint" if mask.sum() >= minimum else "blank"), None, False
    ink = np.isin(labels, keep)
    tall = max(stats[i, cv2.CC_STAT_HEIGHT] for i in keep) / mask.shape[0]
    if int(ink.sum()) < INK_MM2 * PX_PER_MM ** 2 or tall < TALL_FRACTION:
        return "faint", ink, True
    return "ink", ink, True


def _paper(values: np.ndarray) -> tuple[float, float]:


    middle, upper = np.percentile(values, (50, 75))
    return float(middle), 1.4826 * float(upper - middle)


_LINES: list = []


def _lines() -> list:
    cv2 = _cv2()
    if not _LINES:
        size, centre = TRACE_LENGTH_PX | 1, TRACE_LENGTH_PX // 2
        for degrees in range(0, 180, 15):
            kernel = np.zeros((size, size), np.float32)
            dx, dy = math.cos(math.radians(degrees)) * size / 2, math.sin(math.radians(degrees)) * size / 2
            cv2.line(kernel, (round(centre - dx), round(centre - dy)), (round(centre + dx), round(centre + dy)), 1.0, 1)
            kernel = cv2.GaussianBlur(kernel, (0, 0), TRACE_WIDTH_PX)
            _LINES.append(kernel / kernel.sum())
    return _LINES


def _trace(crop: np.ndarray) -> bool:


    cv2 = _cv2()
    edge = max(2, _px(1.0))
    if min(crop.shape) <= 2 * edge:
        return False
    darkness = (_paper(crop)[0] - crop).astype(np.float32)
    hit = np.zeros(crop.shape, bool)
    for kernel in _lines():
        response = cv2.filter2D(darkness, -1, kernel, borderType=cv2.BORDER_REFLECT)
        middle = float(np.median(response))
        below = middle - response[response <= middle]
        sigma = 1.4826 * float(np.median(below)) if below.size else 0.0
        hit |= (response - middle > TRACE_SIGMAS * sigma) & (response - middle > TRACE_CONTRAST)
    count, labels, stats, _ = cv2.connectedComponentsWithStats(hit.astype(np.uint8), connectivity=8)
    longest = TRACE_MM * PX_PER_MM

    inner = set(np.unique(labels[edge:-edge, edge:-edge]).tolist()) - {0}
    return any(max(stats[i, cv2.CC_STAT_WIDTH], stats[i, cv2.CC_STAT_HEIGHT]) >= longest for i in inner)


def classify(crop: np.ndarray) -> tuple[str, np.ndarray | None]:


    cv2 = _cv2()
    if crop.size == 0:
        return "blank", None
    paper = max(float(np.percentile(crop, 90)), 0.35)
    dark = _mask(crop, paper * INK_LEVEL)
    state, ink, _ = _judge(dark)
    middle, sigma = _paper(crop)
    light = _mask(crop, max(paper * INK_LEVEL, min(paper * LIGHT_LEVEL, middle - LIGHT_SIGMAS * sigma)))
    if state == "ink":
        grown = cv2.dilate(dark, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (2 * FRINGE_PX + 1,) * 2))
        if _judge(light & (1 - grown))[2]:
            return "light", _judge(light)[1]
        return "ink", ink
    light_state, light_ink, components = _judge(light)
    if light_state == "ink":
        return "light", light_ink
    if state == "faint" or components or _trace(crop):
        return "faint", None
    return "blank", None


def digit_image(ink: np.ndarray, height: int = DIGIT_HEIGHT_PX, stroke: float = MIN_STROKE) -> np.ndarray:

    cv2 = _cv2()
    ys, xs = np.nonzero(ink)
    digit = ink[ys.min():ys.max() + 1, xs.min():xs.max() + 1].astype(np.uint8)
    factor = height / max(digit.shape[0], 1)
    if digit.shape[1] * factor > height * 1.4:
        factor = height * 1.4 / digit.shape[1]
    size = (max(1, round(digit.shape[1] * factor)), max(1, round(digit.shape[0] * factor)))

    fine = (cv2.resize(digit * 255, (size[0] * 4, size[1] * 4), interpolation=cv2.INTER_LINEAR) > 127).astype(np.uint8)
    contours, _ = cv2.findContours(fine, cv2.RETR_LIST, cv2.CHAIN_APPROX_NONE)
    width = 2 * fine.sum() / max(sum(cv2.arcLength(contour, True) for contour in contours), 1.0)
    target = stroke * height * 4
    if width < target:
        kernel = int(round(target - width)) | 1
        fine = cv2.dilate(fine, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (kernel, kernel)))
    digit = cv2.resize(fine * 255, size, interpolation=cv2.INTER_AREA)
    pad = height // 2
    canvas = np.full((digit.shape[0] + 2 * pad, digit.shape[1] + 2 * pad), 255, np.uint8)
    canvas[pad:pad + digit.shape[0], pad:pad + digit.shape[1]] = 255 - digit
    return canvas


def _tsv_words(text: str) -> list[dict]:
    words = []
    lines = text.splitlines()
    for line in lines[1:]:
        parts = line.split("\t")
        if len(parts) != 12 or parts[0] != "5":
            continue
        try:
            words.append({"page": int(parts[1]), "line": (int(parts[2]), int(parts[3]), int(parts[4])),
                          "left": int(parts[6]), "top": int(parts[7]), "width": int(parts[8]),
                          "height": int(parts[9]), "conf": float(parts[10]), "text": parts[11].strip()})
        except ValueError:
            continue
    return words


def _address_space(limit: int):
    import resource

    def apply() -> None:
        resource.setrlimit(resource.RLIMIT_AS, (limit, limit))
    return apply


def tesseract(images: list[np.ndarray], *, binary: str, psm: int, timeout: float, workers: int = TESSERACT_PROCESSES,
              environment: dict | None = None, memory_bytes: int | None = None) -> list[tuple[str, float]]:


    cv2 = _cv2()
    if not images:
        return []
    limit = _address_space(memory_bytes) if memory_bytes and os.name == "posix" else None
    results: list[tuple[str, float]] = [("", -1.0)] * len(images)
    chunks = [list(range(start, len(images), max(1, min(workers, len(images))))) for start in
              range(max(1, min(workers, len(images))))]
    with tempfile.TemporaryDirectory(prefix="tess-", dir=os.getcwd()) as work:
        running = []
        for number, indices in enumerate(chunks):
            names = []
            for index in indices:
                name = os.path.join(work, f"c{number}-{index:05d}.png")
                cv2.imwrite(name, images[index])
                names.append(name)
            listing = os.path.join(work, f"c{number}.txt")
            Path(listing).write_text("\n".join(names) + "\n", encoding="ascii")
            command = [binary, listing, "stdout", "--psm", str(psm), "--oem", "1", "-l", "eng",
                       "-c", "tessedit_char_whitelist=0123456789", "tsv"]
            running.append((indices, subprocess.Popen(
                command, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=environment, cwd=work,
                preexec_fn=limit)))
        deadline = time.monotonic() + timeout
        try:
            for indices, process in running:
                try:
                    output, _ = process.communicate(timeout=max(1.0, deadline - time.monotonic()))
                except subprocess.TimeoutExpired:
                    raise Refused("timeout", "Reading the digits took too long.") from None
                if process.returncode != 0:
                    raise Refused("tesseract", "Tesseract could not read the digit boxes.")
                by_page: dict[int, list[dict]] = {}
                for word in _tsv_words(output.decode("utf-8", "replace")):
                    by_page.setdefault(word["page"], []).append(word)
                for page_number, index in enumerate(indices, 1):
                    words = [word for word in by_page.get(page_number, []) if word["text"]]
                    if words:
                        text = "".join(word["text"] for word in words)
                        results[index] = (text, min(word["conf"] for word in words))
        finally:
            for _, process in running:
                if process.poll() is None:
                    process.kill()
                process.wait()
    return results


def read_digits(masks: list[np.ndarray], *, binary: str, timeout: float, environment: dict | None = None,
                memory_bytes: int | None = None) -> list[tuple[str, float, str]]:


    deadline = time.monotonic() + timeout
    reads = [(text, conf, "read") for text, conf in tesseract(
        [digit_image(mask) for mask in masks], binary=binary, psm=10, timeout=timeout, environment=environment,
        memory_bytes=memory_bytes)]
    for psm, height, stroke in RETRIES:
        empty = [index for index, item in enumerate(reads) if not item[0]]
        if not empty:
            break
        again = tesseract([digit_image(masks[index], height, stroke) for index in empty], binary=binary, psm=psm,
                          timeout=max(1.0, deadline - time.monotonic()), environment=environment,
                          memory_bytes=memory_bytes)
        for index, (text, conf) in zip(empty, again):
            if text:
                reads[index] = (text, min(conf, RETRY_CONFIDENCE), "retry")
    for index, (text, _, _) in enumerate(reads):
        if not text:
            ys, xs = np.nonzero(masks[index])
            if (np.ptp(xs) + 1) / (np.ptp(ys) + 1) < NARROW_ONE:
                reads[index] = ("1", RETRY_CONFIDENCE / 2, "shape")
    return reads


def _png(path: Path, image: np.ndarray) -> None:
    cv2 = _cv2()
    ok, encoded = cv2.imencode(".png", image, [cv2.IMWRITE_PNG_COMPRESSION, 6])
    if not ok:
        raise Refused("crop", "A crop could not be written.")
    path.write_bytes(encoded.tobytes())


def _gray8(region: np.ndarray, scale: float = 1.0, gamma: float = 1.0) -> np.ndarray:


    cv2 = _cv2()
    image = np.clip(np.clip(region, 0.0, 1.0) ** gamma * 255, 0, 255).astype(np.uint8)
    if scale != 1.0:
        image = cv2.resize(image, None, fx=scale, fy=scale, interpolation=cv2.INTER_AREA)
    return (image & 0xF8) | 0x04


def read_page(gray: np.ndarray, index: int, out: Path, *, binary: str, timeout: float,
              environment: dict | None = None, memory_bytes: int | None = None) -> dict:

    started = time.monotonic()
    found = straighten(gray)
    page, text = found["page"], found["text"]
    layout = _layout_for(text)
    if spec.family(layout.version) != found["family"]:
        raise Refused("alignment", "The straightened page orientation does not match the layout named by its QR code.")
    aligned = time.monotonic()
    slots, masks, where = [], [], []
    for row in layout.rows:
        if not row.segments:
            dx, dy, score = row_offset(page, row)
            offset = (dx, dy)
            fields = {}
            for comb in row.combs:
                boxes = []
                for number, box in enumerate(comb.boxes):
                    state, ink = classify(_crop(page, spec.ocr_crop(box), offset))
                    boxes.append({"state": state, "text": "", "conf": None, "how": None})
                    if state in ("ink", "light"):
                        masks.append(ink)
                        where.append((row.slot, comb.field, number))
                fields[comb.field] = boxes
                outline = comb.outline
                crop = _crop(page, spec.Box(outline.x - 1.0, outline.y - 1.0, outline.w + 2.0, outline.h + 2.0), offset)
                _png(out / f"p{index}-r{row.slot:02d}-{comb.field}.png", _gray8(crop, 0.6, REVIEW_GAMMA))
            initials = _crop(page, spec.ocr_crop(row.initials), offset)
            initials_state = classify(initials)[0].replace("light", "faint")
            _png(out / f"p{index}-r{row.slot:02d}-initials.png", _gray8(_crop(page, row.initials, offset), 0.6))
            slots.append({"slot": row.slot, "offset_mm": [round(dx, 2), round(dy, 2)], "match": round(score, 3),
                          "fields": fields, "initials": initials_state})
            continue
        segment_results = {}
        offsets = {}
        for segment in row.segments:
            dx, dy, score = row_offset(page, row, segment)
            offsets.update((field, (dx, dy)) for field in segment.fields)
            offsets.update((field, (dx, dy)) for field in segment.marks)
            segment_results[segment.name] = {"offset_mm": [round(dx, 2), round(dy, 2)],
                                             "match": round(score, 3)}
        first = segment_results[row.segments[0].name]
        fields = {}
        for comb in row.combs:
            offset = offsets[comb.field]
            boxes = []
            for number, box in enumerate(comb.boxes):
                state, ink = classify(_crop(page, spec.ocr_crop(box), offset))
                boxes.append({"state": state, "text": "", "conf": None, "how": None})
                if state in ("ink", "light"):
                    masks.append(ink)
                    where.append((row.slot, comb.field, number))
            fields[comb.field] = boxes
            outline = comb.outline
            crop = _crop(page, spec.Box(outline.x - 1.0, outline.y - 1.0, outline.w + 2.0, outline.h + 2.0), offset)
            _png(out / f"p{index}-r{row.slot:02d}-{comb.field}.png", _gray8(crop, 0.6, REVIEW_GAMMA))
        marks = {}
        for mark in row.marks:
            offset = offsets[mark.field]

            inside = spec.Box(mark.box.x + 0.4, mark.box.y + 0.4, mark.box.w - 0.8, mark.box.h - 0.8)
            marks[mark.field] = classify(_crop(page, inside, offset))[0]
            crop = _crop(page, spec.Box(mark.box.x - 1.5, mark.box.y - 1.5,
                                        mark.box.w + 3.0, mark.box.h + 3.0), offset)
            _png(out / f"p{index}-r{row.slot:02d}-{mark.field}.png", _gray8(crop, 0.6, REVIEW_GAMMA))
        slot = {"slot": row.slot, "offset_mm": first["offset_mm"], "match": first["match"],
                "fields": fields, "segments": segment_results}
        if marks:
            slot["marks"] = marks
        slots.append(slot)
    if len(layout.scan_regions) == 1:
        notes = layout.notes
        _png(out / f"p{index}-notes.png", _gray8(_crop(page, notes, (0.0, 0.0)), 0.4, REVIEW_GAMMA))
    else:
        regions = [_gray8(_crop(page, box, (0.0, 0.0)), 0.4, REVIEW_GAMMA) for box in layout.scan_regions]
        gap, width = 6, max(region.shape[1] for region in regions)
        notes = np.full((sum(region.shape[0] for region in regions) + gap * (len(regions) - 1), width),
                        255, np.uint8)
        top = 0
        for region in regions:
            left = (width - region.shape[1]) // 2
            notes[top:top + region.shape[0], left:left + region.shape[1]] = region
            top += region.shape[0] + gap
        _png(out / f"p{index}-notes.png", notes)
    _png(out / f"p{index}-page.png", _gray8(page, 1000 / page.shape[1]))
    cropped = time.monotonic()
    reads = read_digits(masks, binary=binary, timeout=timeout, environment=environment, memory_bytes=memory_bytes)
    for (slot, field, number), (digits, confidence, how) in zip(where, reads):
        box = slots[slot]["fields"][field][number]
        box["text"], box["conf"], box["how"] = digits, round(confidence, 1), how
    done = time.monotonic()
    return {"index": index, "qr": text, "family": found["family"],
            "qr_error_mm": None if found["qr_error_mm"] is None else
            round(found["qr_error_mm"], 2), "hollow": found["hollow"], "angle": found["angle"],
            "fiducials": found["fiducials"], "slots": slots, "boxes_read": len(masks),
            "seconds": {"align": round(aligned - started, 2), "crop": round(cropped - aligned, 2),
                        "ocr": round(done - cropped, 2)}}
