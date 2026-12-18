"""Advanced thermal image processing, halftoning, and physical thermal PSF simulation."""

from __future__ import annotations

import textwrap
from dataclasses import dataclass
from functools import lru_cache

import numpy as np
from PIL import Image, ImageDraw, ImageEnhance, ImageFilter, ImageFont, ImageOps
from scipy.ndimage import convolve, gaussian_filter

WIDTH_PX = 576
BYTES_PER_ROW = WIDTH_PX // 8


@dataclass
class ProcessParams:
    algorithm: str = (
        "dot_gain_ed"  # atkinson, floyd, jjn, stucki, bayer8, blue_noise, dot_gain_ed, threshold
    )
    brightness: float = 1.0  # 0.5 .. 1.5
    contrast: float = 1.12  # 0.5 .. 2.0
    gamma: float = 1.22  # 0.6 .. 2.2 (midtone lift)
    sharpness: float = 1.35  # 0.0 .. 3.0 (unsharp mask)
    clahe: float = 0.25  # 0.0 .. 1.0 (local contrast blend)
    auto_levels: bool = True
    hysteresis_comp: float = 0.22  # 0.0 .. 0.6 (causal vertical thermal memory pre-comp)
    dot_gain: float = 0.22  # 0.0 .. 0.5 (used by dot_gain_ed + thermal simulator)
    invert: bool = False
    rotate: int = 0  # 0, 90, 180, 270
    border: bool = False


# ---------------------------------------------------------------------------
# Pre-processing: CLAHE (pure NumPy/SciPy), unsharp mask, thermal hysteresis
# ---------------------------------------------------------------------------


def _local_contrast_clahe(arr: np.ndarray, strength: float) -> np.ndarray:
    """Fast local contrast enhancement (pseudo-CLAHE via multi-scale local normalization)."""
    if strength <= 0.001:
        return arr
    # Local mean and local std via Gaussian window (~48px radius at 300 DPI)
    mu = gaussian_filter(arr, sigma=32.0)
    sq_mu = gaussian_filter(arr * arr, sigma=32.0)
    std = np.sqrt(np.maximum(sq_mu - mu * mu, 1e-4))
    # Clip local gain to avoid amplifying flat-background noise
    gain = np.clip(0.22 / np.maximum(std, 0.06), 0.7, 2.2)
    enhanced = np.clip(mu + (arr - mu) * gain, 0.0, 1.0)
    return arr * (1.0 - strength) + enhanced * strength


def _hysteresis_precompensate(arr: np.ndarray, strength: float) -> np.ndarray:
    """Causal vertical pre-compensation for thermal resistor heat retention.

    Rows directly below dense dark runs start hotter on the print head.
    We compute an exponential moving average of darkness (1 - arr) along y
    and slightly lift reflectance (lighten) proportionally to residual heat.
    """
    if strength <= 0.001:
        return arr
    decay = 0.72
    darkness = 1.0 - arr
    # Fast causal IIR along y (vectorized across all 576 columns!)
    heat = np.zeros_like(arr)
    prev = np.zeros(arr.shape[1], dtype=np.float32)
    for y in range(arr.shape[0]):
        heat[y] = prev
        prev = decay * prev + (1.0 - decay) * darkness[y]
    # Lift pixels proportional to accumulated heat from previous rows
    return np.clip(arr + strength * 0.28 * heat * (1.0 - darkness * 0.35), 0.0, 1.0)


def preprocess_image(img: Image.Image, params: ProcessParams) -> np.ndarray:
    """Return float32 array in [0, 1] (0=black, 1=white) of shape (H, 576)."""
    if params.rotate in (90, 180, 270):
        img = img.rotate(-params.rotate, expand=True)

    gray = img.convert("L")
    new_h = max(1, int(round(gray.height * (WIDTH_PX / gray.width))))
    gray = gray.resize((WIDTH_PX, new_h), Image.Resampling.LANCZOS)

    if params.auto_levels:
        gray = ImageOps.autocontrast(gray, cutoff=1)

    if params.brightness != 1.0:
        gray = ImageEnhance.Brightness(gray).enhance(params.brightness)
    if params.contrast != 1.0:
        gray = ImageEnhance.Contrast(gray).enhance(params.contrast)
    if params.sharpness != 1.0:
        # Unsharp mask gives cleaner edges than Pillow's basic Sharpness
        radius = 1.4
        percent = int(max(0, (params.sharpness - 1.0) * 140))
        if percent > 0:
            gray = gray.filter(ImageFilter.UnsharpMask(radius=radius, percent=percent, threshold=2))

    arr = np.asarray(gray, dtype=np.float32) / 255.0

    if params.clahe > 0:
        arr = _local_contrast_clahe(arr, params.clahe)

    if params.gamma != 1.0:
        arr = np.power(np.clip(arr, 0.0, 1.0), 1.0 / params.gamma)

    if params.hysteresis_comp > 0:
        arr = _hysteresis_precompensate(arr, params.hysteresis_comp)

    if params.invert:
        arr = 1.0 - arr

    if params.border:
        arr[:4, :] = 0.0
        arr[-4:, :] = 0.0
        arr[:, :4] = 0.0
        arr[:, -4:] = 0.0

    return np.clip(arr, 0.0, 1.0)


# ---------------------------------------------------------------------------
# Halftoning algorithms (all return uint8 in {0, 255}, 0=black, 255=white)
# ---------------------------------------------------------------------------


def _bayer_matrix(n: int) -> np.ndarray:
    if n == 2:
        return np.array([[0, 2], [3, 1]], dtype=np.float32)
    half = _bayer_matrix(n // 2)
    return np.block([[4 * half, 4 * half + 2], [4 * half + 3, 4 * half + 1]])


@lru_cache(maxsize=1)
def _blue_noise_tile(size: int = 64) -> np.ndarray:
    """Generate a deterministic tileable 64x64 blue-noise threshold mask via void-and-cluster."""
    rng = np.random.default_rng(20261218)
    # Start with ~10% random white pixels, relax via toroidal Gaussian energy
    n_total = size * size
    n_init = n_total // 10
    pattern = np.zeros((size, size), dtype=np.float32)
    idx = rng.choice(n_total, size=n_init, replace=False)
    pattern.flat[idx] = 1.0

    sigma = 1.5
    # Relax initial binary pattern (swap tightest cluster with largest void)
    for _ in range(120):
        energy = gaussian_filter(pattern, sigma=sigma, mode="wrap")
        # Tightest cluster among 1s
        cluster_e = np.where(pattern > 0.5, energy, -1.0)
        cy, cx = np.unravel_index(int(np.argmax(cluster_e)), pattern.shape)
        pattern[cy, cx] = 0.0
        energy2 = gaussian_filter(pattern, sigma=sigma, mode="wrap")
        void_e = np.where(pattern < 0.5, energy2, 1e9)
        vy, vx = np.unravel_index(int(np.argmin(void_e)), pattern.shape)
        if (vy, vx) == (cy, cx):
            pattern[cy, cx] = 1.0
            break
        pattern[vy, vx] = 1.0

    ranks = np.zeros((size, size), dtype=np.float32)

    # Phase 1: remove 1s down to 0
    p1 = pattern.copy()
    for rank in range(n_init - 1, -1, -1):
        e = gaussian_filter(p1, sigma=sigma, mode="wrap")
        e = np.where(p1 > 0.5, e, -1.0)
        y, x = np.unravel_index(int(np.argmax(e)), p1.shape)
        p1[y, x] = 0.0
        ranks[y, x] = rank

    # Phase 2: add 1s from n_init up to n_total // 2
    p2 = pattern.copy()
    half = n_total // 2
    for rank in range(n_init, half):
        e = gaussian_filter(p2, sigma=sigma, mode="wrap")
        e = np.where(p2 < 0.5, e, 1e9)
        y, x = np.unravel_index(int(np.argmin(e)), p2.shape)
        p2[y, x] = 1.0
        ranks[y, x] = rank

    # Phase 3: fill remaining voids (from inverted pattern)
    p3 = 1.0 - p2
    for rank in range(half, n_total):
        e = gaussian_filter(p3, sigma=sigma, mode="wrap")
        e = np.where(p3 > 0.5, e, -1.0)
        y, x = np.unravel_index(int(np.argmax(e)), p3.shape)
        p3[y, x] = 0.0
        ranks[y, x] = rank

    return (ranks + 0.5) / n_total


def _error_diffusion(
    arr: np.ndarray,
    kernel: list[tuple[int, int, float]],
    serpentine: bool = True,
) -> np.ndarray:
    """Generic serpentine error diffusion on float32 [0, 1] array."""
    h, w = arr.shape
    buf = arr.astype(np.float32).copy()
    out = np.zeros((h, w), dtype=np.uint8)

    for y in range(h):
        reverse = serpentine and (y % 2 == 1)
        xs = range(w - 1, -1, -1) if reverse else range(w)
        sign = -1 if reverse else 1
        row = buf[y]
        for x in xs:
            old = row[x]
            new = 1.0 if old >= 0.5 else 0.0
            out[y, x] = 255 if new > 0.5 else 0
            err = old - new
            for dy, dx, weight in kernel:
                ny = y + dy
                nx = x + dx * sign
                if 0 <= ny < h and 0 <= nx < w:
                    buf[ny, nx] += err * weight
    return out


def _dot_gain_error_diffusion(arr: np.ndarray, dot_gain: float = 0.22) -> np.ndarray:
    """Dot-gain & vertical-hysteresis aware serpentine error diffusion.

    Models physical thermal dot bloom: when a black pixel (0) is placed,
    adjacent white pixels lose a fraction of reflectance due to heat bleed
    (stronger vertically along the feed direction). Quantization error is
    computed against the *physical* printed reflectance, so the algorithm
    automatically spaces dots to preserve skin tones and fine highlights.
    """
    h, w = arr.shape
    buf = arr.astype(np.float32).copy()
    out = np.zeros((h, w), dtype=np.uint8)

    # Physical bleed weights when a black dot is burned at (y, x):
    # horizontal neighbors bleed `h_bleed`, next row bleeds `v_bleed` (thermal memory)
    h_bleed = dot_gain * 0.28
    v_bleed = dot_gain * 0.44
    d_bleed = dot_gain * 0.14

    # Floyd-Steinberg weights
    w_r = 7.0 / 16.0
    w_dl = 3.0 / 16.0
    w_d = 5.0 / 16.0
    w_dr = 1.0 / 16.0

    for y in range(h):
        reverse = (y % 2) == 1
        xs = range(w - 1, -1, -1) if reverse else range(w)
        sign = -1 if reverse else 1
        row = buf[y]
        for x in xs:
            old = row[x]
            is_white = old >= 0.5
            if is_white:
                out[y, x] = 255
                printed = 1.0
            else:
                out[y, x] = 0
                # A printed black dot physically darkens itself + bleeds into neighbors
                printed = 0.0
                # Subtract physical bleed from future unvisited neighbors' effective reflectance
                nx_r = x + sign
                if 0 <= nx_r < w:
                    row[nx_r] += h_bleed  # pre-lighten neighbor so it compensates for bleed
                if y + 1 < h:
                    buf[y + 1, x] += v_bleed
                    if 0 <= x - sign < w:
                        buf[y + 1, x - sign] += d_bleed
                    if 0 <= x + sign < w:
                        buf[y + 1, x + sign] += d_bleed

            err = old - printed
            nx_r = x + sign
            if 0 <= nx_r < w:
                row[nx_r] += err * w_r
            if y + 1 < h:
                if 0 <= x - sign < w:
                    buf[y + 1, x - sign] += err * w_dl
                buf[y + 1, x] += err * w_d
                if 0 <= x + sign < w:
                    buf[y + 1, x + sign] += err * w_dr

    return out


_KERNELS: dict[str, tuple[list[tuple[int, int, float]], bool]] = {
    "atkinson": (
        [
            (0, 1, 1 / 8),
            (0, 2, 1 / 8),
            (1, -1, 1 / 8),
            (1, 0, 1 / 8),
            (1, 1, 1 / 8),
            (2, 0, 1 / 8),
        ],
        False,
    ),
    "floyd": (
        [(0, 1, 7 / 16), (1, -1, 3 / 16), (1, 0, 5 / 16), (1, 1, 1 / 16)],
        True,
    ),
    "jjn": (
        [
            (0, 1, 7 / 48),
            (0, 2, 5 / 48),
            (1, -2, 3 / 48),
            (1, -1, 5 / 48),
            (1, 0, 7 / 48),
            (1, 1, 5 / 48),
            (1, 2, 3 / 48),
            (2, -2, 1 / 48),
            (2, -1, 3 / 48),
            (2, 0, 5 / 48),
            (2, 1, 3 / 48),
            (2, 2, 1 / 48),
        ],
        True,
    ),
    "stucki": (
        [
            (0, 1, 8 / 42),
            (0, 2, 4 / 42),
            (1, -2, 2 / 42),
            (1, -1, 4 / 42),
            (1, 0, 8 / 42),
            (1, 1, 4 / 42),
            (1, 2, 2 / 42),
            (2, -2, 1 / 42),
            (2, -1, 2 / 42),
            (2, 0, 4 / 42),
            (2, 1, 2 / 42),
            (2, 2, 1 / 42),
        ],
        True,
    ),
}


def halftone(arr: np.ndarray, params: ProcessParams) -> np.ndarray:
    """Convert float32 [0, 1] array to 1-bit uint8 {0, 255} image."""
    algo = params.algorithm
    if algo in _KERNELS:
        kernel, serp = _KERNELS[algo]
        return _error_diffusion(arr, kernel, serpentine=serp)
    if algo == "dot_gain_ed":
        return _dot_gain_error_diffusion(arr, dot_gain=params.dot_gain)
    if algo == "bayer8":
        b = (_bayer_matrix(8) + 0.5) / 64.0
        tiled = np.tile(b, (arr.shape[0] // 8 + 1, arr.shape[1] // 8 + 1))[
            : arr.shape[0], : arr.shape[1]
        ]
        return np.where(arr >= tiled, 255, 0).astype(np.uint8)
    if algo == "blue_noise":
        bn = _blue_noise_tile(64)
        tiled = np.tile(bn, (arr.shape[0] // 64 + 1, arr.shape[1] // 64 + 1))[
            : arr.shape[0], : arr.shape[1]
        ]
        return np.where(arr >= tiled, 255, 0).astype(np.uint8)
    if algo == "threshold":
        return np.where(arr >= 0.5, 255, 0).astype(np.uint8)
    raise ValueError(f"Unknown algorithm: {algo!r}")


def simulate_thermal_print(bw: np.ndarray, dot_gain: float = 0.22, density: int = 95) -> np.ndarray:
    """Simulate physical thermal paper output (dot bloom + vertical hysteresis + paper tone).

    Returns RGB uint8 image showing realistic slightly warm thermal paper appearance.
    """
    # Convert to ink (1=heated dot, 0=unheated)
    ink = (bw == 0).astype(np.float32)

    # Asymmetric thermal PSF: wider vertically downward due to resistor cooling tail
    psf = np.array(
        [
            [0.03, 0.08, 0.03],
            [0.10, 0.56, 0.10],
            [0.04, 0.18, 0.04],
            [0.01, 0.06, 0.01],
        ],
        dtype=np.float32,
    )
    psf /= psf.sum()

    # Blend sharp dots with thermally bloomed dots scaled by dot_gain and density
    bloom = convolve(ink, psf, mode="nearest")
    gain_scale = (0.75 + 0.55 * (density / 100.0)) * (1.0 + dot_gain * 1.4)
    # Non-linear leuco-dye activation curve
    effective_ink = np.clip(np.power(np.clip(bloom * gain_scale, 0.0, 1.3), 0.88), 0.0, 1.0)

    # Thermal paper is slightly off-white (~246, 244, 238) and carbon/dye black is (~26, 28, 34)
    r = 246.0 * (1.0 - effective_ink) + 26.0 * effective_ink
    g = 244.0 * (1.0 - effective_ink) + 28.0 * effective_ink
    b = 238.0 * (1.0 - effective_ink) + 34.0 * effective_ink
    return np.stack([r, g, b], axis=-1).clip(0, 255).astype(np.uint8)


def bw_to_raster(bw: np.ndarray) -> bytes:
    """Pack uint8 {0, 255} (H, 576) image into Paperang P2 raster bytes (1=black, MSB first)."""
    assert bw.shape[1] == WIDTH_PX
    black_bits = (bw == 0).astype(np.uint8)
    return np.packbits(black_bits, axis=1, bitorder="big").tobytes()


# ---------------------------------------------------------------------------
# Text & calibration strip generators
# ---------------------------------------------------------------------------


def _load_font(size: int, bold: bool = False) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    candidates = (
        [
            "C:/Windows/Fonts/consolab.ttf",
            "C:/Windows/Fonts/arialbd.ttf",
            "C:/Windows/Fonts/seguibd.ttf",
        ]
        if bold
        else [
            "C:/Windows/Fonts/consola.ttf",
            "C:/Windows/Fonts/arial.ttf",
            "C:/Windows/Fonts/segoeui.ttf",
        ]
    )
    for path in candidates:
        try:
            return ImageFont.truetype(path, size)
        except OSError:
            pass
    return ImageFont.load_default()


def render_text_bw(
    text: str,
    *,
    font_size: int = 34,
    bold: bool = False,
    align: str = "left",
    border: bool = False,
    invert_header: str = "",
) -> np.ndarray:
    font = _load_font(font_size, bold=bold)
    h_font = _load_font(min(48, font_size + 10), bold=True)
    pad = 24 if border else 12
    max_w = WIDTH_PX - 2 * pad
    sample_w = max(1, font.getlength("M") if hasattr(font, "getlength") else font_size * 0.6)
    cols = max(8, int(max_w / sample_w))

    lines: list[str] = []
    for para in text.splitlines() or [""]:
        lines.extend(textwrap.wrap(para, width=cols) or [""])

    header_h = 76 if invert_header.strip() else 0
    line_h = int(font_size * 1.38)
    height = max(80, header_h + 2 * pad + line_h * len(lines))

    img = Image.new("L", (WIDTH_PX, height), 255)
    draw = ImageDraw.Draw(img)

    if border:
        draw.rectangle([6, 6, WIDTH_PX - 7, height - 7], outline=0, width=4)

    y = pad
    if header_h:
        draw.rectangle([6, 6, WIDTH_PX - 7, 6 + header_h], fill=0)
        draw.text(
            (WIDTH_PX // 2, 6 + header_h // 2),
            invert_header.strip(),
            fill=255,
            font=h_font,
            anchor="mm",
        )
        y = 6 + header_h + 16

    for line in lines:
        if align == "center":
            draw.text((WIDTH_PX // 2, y + line_h // 2), line, fill=0, font=font, anchor="mm")
        elif align == "right":
            draw.text((WIDTH_PX - pad, y), line, fill=0, font=font, anchor="ra")
        else:
            draw.text((pad, y), line, fill=0, font=font)
        y += line_h

    return np.where(np.asarray(img) >= 128, 255, 0).astype(np.uint8)


def build_calibration_bands() -> tuple[list[tuple[int, bytes]], np.ndarray]:
    """Build a multi-density thermal calibration strip (20%..100%) + preview array."""
    font = _load_font(22, bold=True)
    bands: list[tuple[int, bytes]] = []
    preview_rows: list[np.ndarray] = []

    densities = [20, 40, 60, 75, 85, 95, 100]
    for d in densities:
        h = 48
        img = Image.new("L", (WIDTH_PX, h), 255)
        draw = ImageDraw.Draw(img)
        draw.text((10, h // 2), f"{d:3d}%", fill=0, font=font, anchor="lm")
        # Solid black bar + 50% checker + 25% sparse + 1px lines
        draw.rectangle([90, 6, 220, h - 6], fill=0)
        # 50% checkerboard
        arr = np.asarray(img).copy()
        yy, xx = np.mgrid[6 : h - 6, 235:365]
        arr[6 : h - 6, 235:365] = np.where((xx + yy) % 2 == 0, 0, 255)
        # Vertical 1px/2px line resolution test
        for x in range(380, 470, 2):
            arr[6 : h - 6, x] = 0
        # Horizontal 1px/2px thermal hysteresis test
        for y in range(6, h - 6, 2):
            arr[y, 485:565] = 0

        bw = np.where(arr >= 128, 255, 0).astype(np.uint8)
        bands.append((d, bw_to_raster(bw)))
        preview_rows.append(bw)

    return bands, np.vstack(preview_rows)
