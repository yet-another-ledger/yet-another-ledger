"""Bounded, local recognition of uncertain bank statement pages."""

import asyncio
import os
import shutil
import subprocess
from dataclasses import dataclass
from time import monotonic

from pypdfium2 import PdfiumError

from jai.services.ai import rasterize_pdf_pages

# Keep page images and the recognizer's worker processes bounded. PDFium runs
# on the event loop, alongside the application's other PDFium callers.
_WORKERS = asyncio.Semaphore(2)
_PAGE_SECONDS = 5.0
_MAX_TEXT = 100_000
_MAX_OUTPUT = 4_000_000
_TSV_HEADER = "level\tpage_num\tblock_num\tpar_num\tline_num\tword_num\t"


@dataclass(frozen=True)
class OcrLine:
    top: int
    height: int
    word_lefts: tuple[int, ...]


@dataclass(frozen=True)
class OcrPage:
    text: str
    positions: dict[int, OcrLine]


def _read_output(output: str) -> OcrPage | None:
    lines = output.splitlines()
    if not lines:
        return None
    if not lines[0].startswith(_TSV_HEADER):
        return OcrPage(output, {}) if len(output) <= _MAX_TEXT else None

    # Tesseract emits both renderings from the same recognition pass. Keep
    # the original text and only use a box when the two renderings agree.
    boxes: list[tuple[int, int, list[tuple[str, int]]]] = []
    records = iter(lines[1:])
    for line in records:
        fields = line.split("\t", 11)
        if len(fields) != 12 or fields[0] not in {"1", "2", "3", "4", "5"}:
            break
        if fields[0] == "4":
            boxes.append((int(fields[7]), int(fields[9]), []))
        elif fields[0] == "5" and boxes:
            boxes[-1][2].append((fields[11], int(fields[6])))
    else:
        return None

    text_lines = [line, *records]
    text = "\n".join(text_lines)
    if len(text) > _MAX_TEXT:
        return None
    nonblank = [(number, line) for number, line in enumerate(text_lines, 1) if line.strip()]
    if len(nonblank) != len(boxes):
        return OcrPage(text, {})
    positions = {
        number: OcrLine(top, height, tuple(left for _, left in words))
        for (number, line), (top, height, words) in zip(nonblank, boxes, strict=True)
        if line.split() == [word for word, _ in words]
    }
    return OcrPage(text, positions)


def _read_image(command: str, image: bytes, timeout: float) -> OcrPage | None:
    try:
        result = subprocess.run(  # noqa: S603
            [command, "stdin", "stdout", "-l", "eng+nld", "--psm", "6",
             "-c", "preserve_interword_spaces=1", "txt", "tsv"],
            input=image,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            env={**os.environ, "OMP_THREAD_LIMIT": "1"},
            timeout=timeout,
            check=True,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    # A truncated transcription cannot confirm that all visible rows were reviewed.
    if len(result.stdout) > _MAX_OUTPUT:
        return None
    return _read_output(result.stdout.decode("utf-8", errors="replace"))


async def recognize_page(content: bytes, page: int, deadline: float) -> OcrPage | None:
    command = shutil.which("tesseract")
    if command is None:
        return None
    try:
        async with asyncio.timeout(max(0, deadline - monotonic())):
            async with _WORKERS:
                if deadline <= monotonic():
                    return None
                (image,) = rasterize_pdf_pages(
                    content, [page - 1], max_pixels=4_000_000, render_scale=3.5
                )
                timeout = min(_PAGE_SECONDS, deadline - monotonic())
                if timeout > 0:
                    return await asyncio.to_thread(_read_image, command, image, timeout)
    except (PdfiumError, ValueError, OSError, OverflowError, TimeoutError):
        return None
    return None
