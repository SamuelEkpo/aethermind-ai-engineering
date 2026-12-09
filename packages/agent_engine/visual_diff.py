"""Pixel diff for Visual Testing Intelligence (Rev 2.0 Capability 6, T11).

Pure, deterministic comparison of two PNG captures. A pixel counts as
*differing* when its per-channel absolute difference exceeds a small
noise tolerance (JPEG-like ringing and sub-pixel anti-aliasing should
not register as layout changes); the run-level verdict compares the
differing-pixel ratio against the run's configured threshold. The
highlight image is the *current* capture with differing pixels painted
red, so a reviewer sees exactly what moved.

Size mismatches are handled honestly: both images are placed on a
shared white canvas of the union size and the out-of-bounds area
counts as differing — a viewport/layout change that resizes the page
is a real visual change, never silently cropped away.
"""

from __future__ import annotations

import io
from dataclasses import dataclass

from PIL import Image, ImageChops

# Per-channel absolute difference above which a pixel counts as changed.
_NOISE_TOLERANCE = 8


@dataclass(frozen=True)
class DiffResult:
    diff_ratio: float  # differing pixels / total pixels, 0.0 .. 1.0
    differing_pixels: int
    total_pixels: int
    size_mismatch: bool
    passed: bool  # diff_ratio <= threshold
    diff_image_png: bytes  # current capture with differing pixels in red


def _load(png: bytes) -> Image.Image:
    image = Image.open(io.BytesIO(png))
    image.load()
    return image.convert("RGB")


def _on_canvas(image: Image.Image, size: tuple[int, int]) -> Image.Image:
    if image.size == size:
        return image
    canvas = Image.new("RGB", size, (255, 255, 255))
    canvas.paste(image, (0, 0))
    return canvas


def diff_pngs(baseline_png: bytes, current_png: bytes, *, threshold: float) -> DiffResult:
    """Compare two PNG byte strings; ``threshold`` is the max passing ratio."""
    baseline = _load(baseline_png)
    current = _load(current_png)
    size_mismatch = baseline.size != current.size
    baseline_size, current_size = baseline.size, current.size
    size = (max(baseline.width, current.width), max(baseline.height, current.height))
    baseline = _on_canvas(baseline, size)
    current = _on_canvas(current, size)

    difference = ImageChops.difference(baseline, current)
    gray = difference.convert("L")
    mask = gray.point(lambda value: 255 if value > _NOISE_TOLERANCE else 0)
    if size_mismatch:
        # Area covered by only one of the two captures counts as
        # differing even when the padding colour happens to match —
        # a page that changed height changed visually.
        cover_a = Image.new("L", size, 0)
        cover_b = Image.new("L", size, 0)
        from PIL import ImageDraw

        ImageDraw.Draw(cover_a).rectangle(
            (0, 0, baseline_size[0] - 1, baseline_size[1] - 1), fill=255
        )
        ImageDraw.Draw(cover_b).rectangle(
            (0, 0, current_size[0] - 1, current_size[1] - 1), fill=255
        )
        mask = ImageChops.lighter(mask, ImageChops.difference(cover_a, cover_b))
    histogram = mask.histogram()
    differing = sum(histogram[1:])
    total = size[0] * size[1]
    ratio = differing / total if total else 0.0
    highlight = current.copy()
    red = Image.new("RGB", size, (255, 0, 0))
    highlight.paste(red, (0, 0), mask)
    buffer = io.BytesIO()
    highlight.save(buffer, format="PNG")

    return DiffResult(
        diff_ratio=ratio,
        differing_pixels=differing,
        total_pixels=total,
        size_mismatch=size_mismatch,
        passed=ratio <= threshold,
        diff_image_png=buffer.getvalue(),
    )


__all__ = ["DiffResult", "diff_pngs"]
