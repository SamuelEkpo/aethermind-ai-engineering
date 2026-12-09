"""Visual diff math (T11): identical captures diff to zero, shifted
content diffs above threshold, and the highlight artifact is a real
PNG marking the changed region."""

from __future__ import annotations

import io

from packages.agent_engine.visual_diff import diff_pngs
from PIL import Image


def _png(draw: str, size: tuple[int, int] = (200, 100)) -> bytes:
    image = Image.new("RGB", size, (255, 255, 255))
    if draw == "block-left":
        for x in range(20, 80):
            for y in range(20, 80):
                image.putpixel((x, y), (0, 0, 0))
    elif draw == "block-right":
        for x in range(120, 180):
            for y in range(20, 80):
                image.putpixel((x, y), (0, 0, 0))
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    return buffer.getvalue()


def test_identical_images_have_zero_diff() -> None:
    result = diff_pngs(_png("block-left"), _png("block-left"), threshold=0.01)
    assert result.diff_ratio == 0.0
    assert result.differing_pixels == 0
    assert result.passed is True
    assert result.size_mismatch is False


def test_shifted_content_exceeds_threshold() -> None:
    result = diff_pngs(_png("block-left"), _png("block-right"), threshold=0.01)
    # Two 60x60 blocks fully moved: 7200 of 20000 pixels differ.
    assert result.diff_ratio > 0.3
    assert result.passed is False
    highlight = Image.open(io.BytesIO(result.diff_image_png))
    assert highlight.size == (200, 100)
    # The vacated block area is painted red in the highlight image.
    assert highlight.getpixel((50, 50)) == (255, 0, 0)


def test_size_mismatch_counts_as_change() -> None:
    result = diff_pngs(
        _png("blank", size=(200, 100)), _png("blank", size=(200, 160)), threshold=0.01
    )
    assert result.size_mismatch is True
    assert result.diff_ratio > 0.01
    assert result.passed is False


def test_tiny_noise_stays_under_tolerance() -> None:
    base = _png("blank")
    noisy_image = Image.open(io.BytesIO(base)).copy()
    noisy_image.putpixel((5, 5), (250, 250, 250))  # within the noise tolerance
    buffer = io.BytesIO()
    noisy_image.save(buffer, format="PNG")
    result = diff_pngs(base, buffer.getvalue(), threshold=0.01)
    assert result.diff_ratio == 0.0
    assert result.passed is True
