# omr_utils.py
import os
import sys
import subprocess
import math
import re
from itertools import product
import cv2
import numpy as np

def normalize_exam_type(value):
    """Normalize OCR/CSV exam type values for answer-key lookup.

    Exam variants are normally numeric, but OCR can confuse zero/one-like
    glyphs, for example reading "01" as "o1". This function maps common OCR
    confusions to digits and returns canonical numeric strings without leading
    zeros. Non-numeric labels are returned stripped so legacy non-numeric exam
    types still have a chance to match their answer keys.
    """
    if value is None:
        return ""

    if isinstance(value, float) and math.isnan(value):
        return ""

    text = str(value).strip()
    if not text or text.lower() in {"nan", "none"}:
        return ""

    replacements = {
        "O": "0",
        "o": "0",
        "Q": "0",
        "D": "0",
        "I": "1",
        "l": "1",
        "|": "1",
    }
    normalized = "".join(replacements.get(char, char) for char in text)

    numeric_match = re.fullmatch(r"\d+(?:\.0+)?", normalized)
    if numeric_match:
        return str(int(float(normalized)))

    digits = "".join(char for char in normalized if char.isdigit())
    if digits:
        return str(int(digits))

    return normalized


def manage_image_cache(pdf_path, image_dir, image_prefix=None, is_template=False):
    """
    Convert a PDF to 300 DPI PNG images, or reuse matching cached images.

    When ``image_prefix`` is omitted, derive it from the PDF filename. This
    namespaces template and student-sheet images by exam when the PDFs use
    names such as ``EE2.template-sheet.pdf`` and
    ``EE2.student-sheets.pdf``.
    """
    os.makedirs(image_dir, exist_ok=True)
    if not image_prefix and pdf_path:
        image_prefix = os.path.splitext(os.path.basename(pdf_path))[0]
    elif not image_prefix:
        raise ValueError("Image prefix is required when the PDF is not provided.")

    image_list = sorted([
        os.path.join(image_dir, f) for f in os.listdir(image_dir)
        if f.startswith(image_prefix) and f.endswith('.png')
    ])

    if pdf_path and not image_list:
        print(f"  -> No cached images found. Converting PDF to images with prefix '{image_prefix}'...")
        output_prefix_path = os.path.join(image_dir, image_prefix)
        cmd = ['pdftoppm', '-png', '-r', '300']
        if is_template:
            cmd.extend(['-f', '1', '-l', '1'])
        cmd.extend([pdf_path, output_prefix_path])
        subprocess.run(cmd, check=True)
        image_list = sorted([
            os.path.join(image_dir, f) for f in os.listdir(image_dir)
            if f.startswith(image_prefix) and f.endswith('.png')
        ])
    elif image_list:
         print(f"  -> Found images in cache. Skipping conversion.")

    if not image_list:
        print(f"ERROR: No images found in directory '{image_dir}' with prefix '{image_prefix}'.", file=sys.stderr)
        sys.exit(1)
    return image_list

# ExamForge's printed 5 mm squares are near the page corners. The nominal
# dimensions below are for A4; the measured template takes precedence for scans.
FIDUCIAL_THRESHOLDS = (100, 127, 150, 175, 200)
FIDUCIAL_SEARCH_FRACTION = 0.15
FIDUCIAL_CORNERS = ('tl', 'tr', 'bl')


class AlignmentError(RuntimeError):
    """No sufficiently reliable alignment could be established."""


def validate_affine_transform(transform, student_shape, template_shape):
    """Check scanner geometry relative to the expected page-size conversion.

    Three point pairs alone cannot provide a meaningful reprojection error.
    Return (valid, diagnostics) so every alignment path uses the same guard.
    """
    if transform is None or transform.shape != (2, 3) or not np.isfinite(transform).all():
        return False, "missing or non-finite affine matrix"

    sh, sw = student_shape[:2]
    th, tw = template_shape[:2]
    linear = transform[:, :2] @ np.diag([sw / tw, sh / th])
    sx, sy = np.linalg.norm(linear, axis=0)
    if min(sx, sy) <= 1e-8 or np.linalg.det(linear) <= 0:
        return False, "singular or reflected affine transform"

    rotation = math.degrees(math.atan2(linear[1, 0], linear[0, 0]))
    shear = float(np.dot(linear[:, 0], linear[:, 1]) / (sx * sy))
    corners = np.array([[0., 0.], [sw, 0.], [0., sh], [sw, sh]])
    expected = corners * [tw / sw, th / sh]
    actual = corners @ transform[:, :2].T + transform[:, 2]
    displacement = np.max(np.abs((actual - expected) / [tw, th]))

    diagnostics = (
        f"scale_x={sx:.4f}, scale_y={sy:.4f}, rotation={rotation:.2f} deg, "
        f"shear={shear:.4f}, corner displacement={displacement:.3f}"
    )
    valid = (
        0.90 <= sx <= 1.10 and 0.90 <= sy <= 1.10
        and abs(rotation) <= 5.0 and abs(shear) <= 0.05
        and displacement <= 0.10
    )
    return valid, diagnostics


def _warp_if_valid(student_img, template_shape, transform, method):
    valid, diagnostics = validate_affine_transform(
        transform, student_img.shape, template_shape
    )
    if not valid:
        print(f"  -> Warning: Rejected {method}: {diagnostics}.")
        return None
    print(f"  -> {method}: {diagnostics}.")
    h, w = template_shape[:2]
    return cv2.warpAffine(
        student_img, transform, (w, h),
        borderMode=cv2.BORDER_CONSTANT, borderValue=(255, 255, 255),
    )


def align_image_affine_fallback(template_img, student_img):
    """Feature fallback, with RANSAC support and the same geometry guard."""
    print("  -> Using affine feature-based alignment (fallback)...")
    try:
        template_gray = cv2.cvtColor(template_img, cv2.COLOR_BGR2GRAY)
        student_gray = cv2.cvtColor(student_img, cv2.COLOR_BGR2GRAY)
        orb = cv2.ORB_create(nfeatures=2000, scoreType=cv2.ORB_FAST_SCORE)
        kp1, des1 = orb.detectAndCompute(template_gray, None)
        kp2, des2 = orb.detectAndCompute(student_gray, None)

        if des1 is None or des2 is None or min(len(des1), len(des2)) < 50:
            print("  -> Warning: Insufficient feature points.")
            return None

        bf = cv2.BFMatcher(cv2.NORM_HAMMING)
        matches = bf.knnMatch(des1, des2, k=2)
        good_matches = [pair[0] for pair in matches
                        if len(pair) == 2 and pair[0].distance < 0.75 * pair[1].distance]
        if len(good_matches) < 10:
            print("  -> Warning: Insufficient feature matches.")
            return None

        dst = np.float32([kp1[m.queryIdx].pt for m in good_matches])
        src = np.float32([kp2[m.trainIdx].pt for m in good_matches])
        transform, inliers = cv2.estimateAffinePartial2D(src, dst, method=cv2.RANSAC)
        if transform is None or inliers is None:
            print("  -> Warning: Could not estimate feature transform.")
            return None

        mask = inliers.ravel().astype(bool)
        h, w = template_img.shape[:2]
        if (mask.sum() < 10 or mask.mean() < 0.30
                or np.any(np.ptp(dst[mask], axis=0) < [0.25 * w, 0.25 * h])):
            print(f"  -> Warning: Insufficient distributed RANSAC inliers "
                  f"({mask.sum()}/{len(mask)}).")
            return None

        print(f"  -> Feature inliers: {mask.sum()}/{len(mask)}.")
        return _warp_if_valid(student_img, template_img.shape, transform, "Feature alignment")
    except cv2.error as exc:
        print(f"  -> Warning: OpenCV feature alignment failed: {exc}.")
        return None


def _corner_search_region(image_shape, corner, search_fraction=FIDUCIAL_SEARCH_FRACTION):
    """Return the ROI bounds used to look for one corner fiducial marker."""
    height, width = image_shape[:2]
    region_w = max(1, int(width * search_fraction))
    region_h = max(1, int(height * search_fraction))
    if corner == 'tl':
        return 0, 0, region_w, region_h
    if corner == 'tr':
        return width - region_w, 0, region_w, region_h
    if corner == 'bl':
        return 0, height - region_h, region_w, region_h
    raise ValueError(f"Unsupported fiducial corner: {corner}")


def _expected_marker(image_shape, corner, reference=None, reference_shape=None):
    h, w = image_shape[:2]
    if reference is not None:
        rh, rw = reference_shape[:2]
        return (np.array(reference['center']) * [w / rw, h / rh],
                np.array(reference['bbox'][2:]) * [w / rw, h / rh])
    # 10 mm inset plus half the 5 mm square, on an A4 portrait page.
    size = min(w, h) * 5 / 210
    x, y = 2.5 * size, 2.5 * size
    if corner == 'tr':
        x = w - x
    if corner == 'bl':
        y = h - y
    return np.array([x, y]), np.array([size, size])


def _fiducial_candidates(image, corner, search_fraction=FIDUCIAL_SEARCH_FRACTION,
                         thresholds=FIDUCIAL_THRESHOLDS, reference=None,
                         reference_shape=None):
    """Rank filled, template-sized squares stable across intensity thresholds."""
    h, w = image.shape[:2]
    x0, y0, rw, rh = _corner_search_region(image.shape, corner, search_fraction)
    gray = cv2.cvtColor(image[y0:y0+rh, x0:x0+rw], cv2.COLOR_BGR2GRAY)
    expected, size = _expected_marker(image.shape, corner, reference, reference_shape)
    kernel = np.ones((3, 3), np.uint8)
    groups = []
    for threshold in thresholds:
        _, binary = cv2.threshold(gray, threshold, 255, cv2.THRESH_BINARY_INV)
        closed = cv2.morphologyEx(binary, cv2.MORPH_CLOSE, kernel)
        contours, _ = cv2.findContours(closed, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
        for contour in contours:
            x, y, bw, bh = cv2.boundingRect(contour)
            ratios = np.array([bw, bh]) / size
            if np.any(ratios < 0.55) or np.any(ratios > 1.55):
                continue
            if not 0.70 <= bw / bh <= 1.43:
                continue
            # Use actual dark pixels, not contour area alone (hollow boxes can
            # have a large external contour).
            fill = cv2.countNonZero(binary[y:y+bh, x:x+bw]) / (bw * bh)
            if fill < 0.65 or cv2.contourArea(contour) / (bw * bh) < 0.70:
                continue
            center = np.array([x0+x+bw/2, y0+y+bh/2])
            offset = (center - expected) / [w, h]
            if np.any(np.abs(offset) > 0.045):
                continue
            score = (4 * np.linalg.norm(offset) / 0.045
                     + np.sum(np.abs(np.log(ratios))) + 1 - fill)
            candidate = dict(center=tuple(map(float, center)), bbox=(x0+x, y0+y, bw, bh),
                             fill_ratio=fill, score=float(score), threshold=threshold)
            # Group repeated observations of the same physical component.
            group = next((g for g in groups if np.linalg.norm(
                center - np.array(g[0]['center'])) <= 0.20 * min(size)), None)
            if group is None:
                groups.append([candidate])
            else:
                group.append(candidate)

    ranked = []
    for group in groups:
        support = len({candidate['threshold'] for candidate in group})
        if len(thresholds) > 1 and support < 2:
            continue
        best = min(group, key=lambda c: c['score']).copy()
        best['support'] = support
        best['score'] -= 0.20 * support
        ranked.append(best)
    return sorted(ranked, key=lambda c: c['score'])[:4]


def detect_corner_fiducial(image, corner, search_fraction=FIDUCIAL_SEARCH_FRACTION,
                           threshold=None):
    """Return the best marker candidate, or None (single threshold optional)."""
    thresholds = FIDUCIAL_THRESHOLDS if threshold is None else (threshold,)
    candidates = _fiducial_candidates(image, corner, search_fraction, thresholds)
    return candidates[0] if candidates else None


def detect_fiducial_markers(image, image_label="image"):
    """Return the three best marker centers for diagnostic callers."""
    markers = {}
    for corner in FIDUCIAL_CORNERS:
        marker = detect_corner_fiducial(image, corner)
        if marker is None:
            print(f"  -> Warning: Could not detect {corner.upper()} marker in {image_label}.")
            return None
        markers[corner] = marker['center']
    return markers


def align_image_using_detected_markers(student_img, template_img):
    """Try ranked three-marker combinations, rejecting implausible geometry."""
    print("  -> Attempting alignment using detected fiducial markers...")
    reference = {c: detect_corner_fiducial(template_img, c) for c in FIDUCIAL_CORNERS}
    if any(marker is None for marker in reference.values()):
        print("  -> Warning: Template fiducial detection failed.")
        return None
    dst = np.float32([reference[c]['center'] for c in FIDUCIAL_CORNERS])
    # Reject a false template triangle as well as a false student triangle:
    # compare it with the known nominal marker positions.
    nominal = np.float32([_expected_marker(template_img.shape, c)[0]
                         for c in FIDUCIAL_CORNERS])
    template_transform = cv2.getAffineTransform(dst, nominal)
    valid, diagnostics = validate_affine_transform(
        template_transform, template_img.shape, template_img.shape)
    if not valid:
        print(f"  -> Warning: Implausible template fiducials: {diagnostics}.")
        return None

    choices = [_fiducial_candidates(student_img, c, reference=reference[c],
                                    reference_shape=template_img.shape)
               for c in FIDUCIAL_CORNERS]
    for corner, candidates in zip(FIDUCIAL_CORNERS, choices):
        if not candidates:
            print(f"  -> Warning: Student {corner.upper()} fiducial not found.")
            return None

    combinations = sorted(product(*choices), key=lambda group: sum(c['score'] for c in group))
    for group in combinations:
        src = np.float32([candidate['center'] for candidate in group])
        transform = cv2.getAffineTransform(src, dst)
        aligned = _warp_if_valid(student_img, template_img.shape, transform, "Detected fiducials")
        if aligned is not None:
            for corner, candidate in zip(FIDUCIAL_CORNERS, group):
                print(f"  -> {corner.upper()} marker center={candidate['center']}, "
                      f"threshold={candidate['threshold']}, support={candidate['support']}.")
            print("  -> Alignment by detected fiducial markers successful.")
            return aligned
    print("  -> Warning: No plausible student fiducial combination.")
    return None


def _has_valid_marker_zones(zones_map):
    """Returns True only when legacy marker zones have non-zero dimensions."""
    try:
        for key in ('marker_tl', 'marker_tr', 'marker_bl'):
            zone = zones_map[key]
            if len(zone) != 4 or zone[2] <= 0 or zone[3] <= 0:
                return False
        return True
    except (KeyError, TypeError):
        return False


def align_image_using_markers(student_img, zones_map, template_img_shape):
    """Legacy marker alignment using marker coordinates from the zone map.

    Newer sheets are aligned by detecting printed markers directly from the
    template and scanned images. This legacy path is kept for compatibility with
    zone maps that already contain valid marker rectangles.
    """
    print("  -> Attempting alignment using fiducial marker zones...")
    try:
        tl_ideal = zones_map['marker_tl']
        tr_ideal = zones_map['marker_tr']
        bl_ideal = zones_map['marker_bl']
        pts_dst = np.float32([
            [tl_ideal[0] + tl_ideal[2]/2, tl_ideal[1] + tl_ideal[3]/2],
            [tr_ideal[0] + tr_ideal[2]/2, tr_ideal[1] + tr_ideal[3]/2],
            [bl_ideal[0] + bl_ideal[2]/2, bl_ideal[1] + bl_ideal[3]/2]
        ])
    except KeyError:
        return None

    gray = cv2.cvtColor(student_img, cv2.COLOR_BGR2GRAY)
    _, thresh = cv2.threshold(gray, 127, 255, cv2.THRESH_BINARY_INV)
    contours, _ = cv2.findContours(thresh, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)

    marker_contours = []
    min_area = (tl_ideal[2] * tl_ideal[3]) * 0.5
    max_area = (tl_ideal[2] * tl_ideal[3]) * 1.5
    for cnt in contours:
        if min_area < cv2.contourArea(cnt) < max_area:
            marker_contours.append(cnt)

    if len(marker_contours) != 3:
        print(f"  -> Warning: Found {len(marker_contours)} markers instead of 3. Marker-zone alignment failed.")
        return None

    centroids = []
    for cnt in marker_contours:
        M = cv2.moments(cnt)
        if M['m00'] == 0:
            continue
        centroids.append((int(M['m10']/M['m00']), int(M['m01']/M['m00'])))

    if len(centroids) != 3:
        print("  -> Warning: Failed to calculate centroids. Marker-zone alignment failed.")
        return None

    centroids.sort(key=lambda p: p[0] + p[1])
    tl_found = centroids[0]
    if centroids[1][0] > centroids[2][0]:
        tr_found, bl_found = centroids[1], centroids[2]
    else:
        tr_found, bl_found = centroids[2], centroids[1]

    pts_src = np.float32([tl_found, tr_found, bl_found])
    h, w, _ = template_img_shape
    transform = cv2.getAffineTransform(pts_src, pts_dst)
    aligned_img = _warp_if_valid(student_img, template_img_shape, transform, "Legacy marker zones")
    if aligned_img is None:
        return None

    print("  -> Alignment by marker zones successful.")
    return aligned_img


def align_image(student_img, template_img, zones_map):
    """Aligns a scanned answer sheet to the template image.

    The primary path detects the three printed corner fiducials directly in both
    the template and scanned sheet, then computes a full affine transform. This
    corrects translation, rotation, independent X/Y scaling, and shear from the
    scanner. If direct marker detection fails, legacy marker-zone alignment and
    feature-based alignment remain available as fallbacks.
    """
    if student_img is None or template_img is None:
        raise AlignmentError("Unreadable student or template image.")
    aligned_img = align_image_using_detected_markers(student_img, template_img)
    if aligned_img is not None:
        return aligned_img

    if _has_valid_marker_zones(zones_map):
        aligned_img = align_image_using_markers(student_img, zones_map, template_img.shape)
        if aligned_img is not None:
            return aligned_img

    aligned_img = align_image_affine_fallback(template_img, student_img)
    if aligned_img is None:
        raise AlignmentError("No reliable alignment; manual review required.")
    return aligned_img
