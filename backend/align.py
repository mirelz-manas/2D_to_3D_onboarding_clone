"""Line a try-on result up with the photo it was made from.

The try-on API always returns a square image. For a portrait photo it keeps the full width
and crops top and bottom (and may shift or rescale slightly), so a before/after slider of the
raw pair "jumps". This finds the scale and offset that map the original photo onto the result,
then cuts both to the area they share, so the two images match pixel for pixel.

Pure numpy / Pillow; about a second for a 1024x1024 result.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import numpy as np
from numpy.lib.stride_tricks import sliding_window_view
from PIL import Image, ImageOps

MIN_SCORE = 0.6  # below this the match is not trusted and nothing is changed


@dataclass
class Fit:
    sx: float  # result pixels per original pixel, horizontally
    sy: float  # ... and vertically (the API's resize is not always uniform)
    tx: float  # where the original's top-left lands in result pixels
    ty: float
    score: float  # normalised cross-correlation of the shared area, -1..1


def _gray(img: Image.Image, size: tuple[int, int]) -> np.ndarray:
    return np.asarray(img.convert("L").resize(size, Image.BILINEAR), dtype=np.float32)


def _ncc(a: np.ndarray, b: np.ndarray) -> float:
    a = a - a.mean()
    b = b - b.mean()
    d = float(np.sqrt((a * a).sum() * (b * b).sum()))
    return float((a * b).sum() / d) if d else -1.0


def _overlap(orig: Image.Image, result: Image.Image, f: Fit):
    """Shared rectangle, as (box in result px, box in original px), or None."""
    W, H = orig.size
    x0, y0 = max(0.0, f.tx), max(0.0, f.ty)
    x1, y1 = min(result.width, f.tx + W * f.sx), min(result.height, f.ty + H * f.sy)
    if x1 - x0 < 32 or y1 - y0 < 32:
        return None
    rbox = (x0, y0, x1, y1)
    obox = ((x0 - f.tx) / f.sx, (y0 - f.ty) / f.sy, (x1 - f.tx) / f.sx, (y1 - f.ty) / f.sy)
    return rbox, obox


def _score(orig: Image.Image, result: Image.Image, f: Fit, work: int = 256) -> float:
    ov = _overlap(orig, result, f)
    if not ov:
        return -1.0
    rbox, obox = ov
    w = work
    h = max(8, round(work * (rbox[3] - rbox[1]) / (rbox[2] - rbox[0])))
    a = np.asarray(result.convert("L").resize((w, h), Image.BILINEAR, box=rbox), dtype=np.float32)
    b = np.asarray(orig.convert("L").resize((w, h), Image.BILINEAR, box=obox), dtype=np.float32)
    return _ncc(a, b)


def fit(orig: Image.Image, result: Image.Image) -> Fit:
    """Coarse search over scale with sliding-window NCC, then a local refinement."""
    f = max(4, result.width // 160)  # working downscale for the coarse pass
    Rs = _gray(result, (result.width // f, result.height // f))
    best: Fit | None = None
    base = max(result.width / orig.width, result.height / orig.height)  # "cover" scale
    for s in base * np.exp(np.linspace(np.log(0.45), np.log(1.15), 36)):
        T = _gray(orig, (max(1, round(orig.width * s / f)), max(1, round(orig.height * s / f))))
        if T.shape[0] >= Rs.shape[0] and T.shape[1] >= Rs.shape[1]:
            big, small, inside = T, Rs, True  # result is a crop of the (scaled) original
        elif T.shape[0] <= Rs.shape[0] and T.shape[1] <= Rs.shape[1]:
            big, small, inside = Rs, T, False  # original sits inside the result
        else:
            continue
        win = sliding_window_view(big, small.shape)
        sz = (small - small.mean()) / (small.std() + 1e-6)
        m = win.mean(axis=(-1, -2))
        sd = win.std(axis=(-1, -2)) + 1e-6
        ncc = np.einsum("ijkl,kl->ij", win, sz) / sz.size / sd - m * sz.mean() / sd
        i, j = np.unravel_index(int(ncc.argmax()), ncc.shape)
        tx, ty = (-j * f, -i * f) if inside else (j * f, i * f)
        cand = Fit(float(s), float(s), float(tx), float(ty), float(ncc[i, j]))
        if best is None or cand.score > best.score:
            best = cand
    if best is None:
        return Fit(1.0, 1.0, 0.0, 0.0, -1.0)
    # refine both scales and the offset by coordinate descent on the shared-area NCC
    best.score = _score(orig, result, best)
    p = [best.sx, best.sy, best.tx, best.ty]
    step = [best.sx * 0.01, best.sy * 0.01, f / 2.0, f / 2.0]
    for _ in range(300):
        improved = False
        for k in range(4):
            for d in (1, -1):
                q = p.copy()
                q[k] += d * step[k]
                c = Fit(*q, 0.0)
                c.score = _score(orig, result, c)
                if c.score > best.score + 1e-5:
                    best, p, improved = c, q, True
        if not improved:
            step = [v / 2 for v in step]
            if step[2] < 0.2:
                break
    return best


def align(orig_path: Path, result_path: Path, before_out: Path, after_out: Path) -> dict:
    """Write a before/after pair that share one frame. Returns what was done."""
    orig = ImageOps.exif_transpose(Image.open(orig_path)).convert("RGB")
    result = Image.open(result_path).convert("RGB")
    f = fit(orig, result)
    info = {"sx": round(f.sx, 4), "sy": round(f.sy, 4), "tx": round(f.tx, 1), "ty": round(f.ty, 1), "score": round(f.score, 3)}
    ov = _overlap(orig, result, f) if f.score >= MIN_SCORE else None
    if ov:
        # a believable fit keeps the photo's proportions (within 15 %) and covers half the result
        rbox = ov[0]
        shared = (rbox[2] - rbox[0]) * (rbox[3] - rbox[1]) / (result.width * result.height)
        if not 0.85 <= f.sx / f.sy <= 1.15 or shared < 0.5:
            ov = None
    if not ov:
        return {**info, "aligned": False}
    rbox, obox = ov
    rbox_i = tuple(round(v) for v in rbox)
    after = result.crop(rbox_i)
    before = orig.resize(after.size, Image.LANCZOS, box=obox)
    after.save(after_out)
    before.save(before_out)
    return {**info, "aligned": True, "size": list(after.size)}


if __name__ == "__main__":
    import json
    import sys

    o, r, b, a = map(Path, sys.argv[1:5])
    print(json.dumps(align(o, r, b, a)))
