# Paperang P2 Studio

![Python](https://img.shields.io/badge/Python-3.11%2B-3776AB?logo=python&logoColor=white)
![uv](https://img.shields.io/endpoint?url=https://raw.githubusercontent.com/astral-sh/uv/main/assets/badge/v0.json)
![Ruff](https://img.shields.io/endpoint?url=https://raw.githubusercontent.com/astral-sh/ruff/main/assets/badge/v2.json)
![GUI](https://img.shields.io/badge/GUI-PySide6-41CD52?logo=qt&logoColor=white)
![Transport](https://img.shields.io/badge/Transport-USB%20%2B%20BLE-2563EB)

A pure-Python desktop studio and CLI for the **Paperang P2** (300 DPI, 576 px wide) pocket thermal printer, supporting both **native USB** (Windows `USBPRINT`, no Zadig or custom drivers required) and **Bluetooth Low Energy (BLE)**, paired with physics-aware thermal halftoning algorithms and a live thermal-paper simulator.

---

## Screenshots

### Photo Lab — Live Thermal Paper Simulation (`Dot-Gain-Aware ED`)
![Paperang P2 Studio — Photo Lab](screenshots/photo_lab_thermal_sim.png)

### Interactive Split Compare (Preprocessed vs. Simulated Thermal Output)
![Paperang P2 Studio — Split Compare](screenshots/split_compare.png)

### Thermal Calibration Lab (20%–100% Multi-Density Heat Ramp)
![Paperang P2 Studio — Calibration Lab](screenshots/calibration_lab.png)

---

## Quick Start

Managed with [`uv`](https://docs.astral.sh/uv/) and linted/formatted with [`ruff`](https://docs.astral.sh/ruff/):

```powershell
# Install dependencies (creates .venv from uv.lock)
uv sync
```

### Desktop GUI (`PySide6`)

```powershell
# Launch Paperang P2 Studio
uv run paperang-studio

# Launch with a preloaded image
uv run paperang-studio path\to\photo.jpg
```

### Standalone CLI

```powershell
# Query printer status (auto-selects USB, falls back to BLE)
uv run paperang-cli info
uv run paperang-cli --transport ble info

# Print a photo with Atkinson dithering and midtone gamma lift
uv run paperang-cli image photo.jpg --dither atkinson --gamma 1.22 --density 95

# Save a 1-bit dithered preview without printing
uv run paperang-cli image photo.jpg --preview preview.png --dry-run

# Print a formatted text card
uv run paperang-cli text "Hello from Paperang P2!" --font-size 36 --center --border

# Feed blank paper
uv run paperang-cli feed --lines 120
```

### Development (Lint & Format)

```powershell
uv run ruff check .
uv run ruff format --check .
```

---

## Thermal Printing Physics & Processing Pipeline

A direct thermal print head is a single line of **576 resistive heating elements** spaced at **300 DPI** (~85 µm pitch). Each dot is strictly **1-bit (ON or OFF)**, yet real thermal paper exhibits three non-ideal physical effects:

```text
  Paper feed direction (y)
           │
           ▼
   ┌───────────────┐    1. Isotropic dot gain (radial heat bloom):
   │   .  ───  .   │       each heated resistor burns a round spot slightly
   │  (   ███   )  │       larger than its 85×85 µm cell, closing white gaps.
   │   '  ─┬─  '   │
   │       │       │    2. Vertical thermal hysteresis (heat memory):
   │     ░░▼░░     │       resistors don't cool instantaneously between rows,
   │       ░       │       leaving a downward heat tail into row y+1, y+2.
   └───────────────┘
                        3. Non-linear dye threshold:
                           leuco-dye activates steeply above ~70–90 °C,
                           crushing uncompensated midtones toward black.
```

To compensate for these effects before sending 1-bit rows to the head, **Paperang P2 Studio** runs a 5-stage pipeline:

```mermaid
flowchart LR
    A["Source Image<br/>(RGB / Gray)"] --> B["Resize 576 px<br/>+ Auto-Levels"]
    B --> C["Unsharp Mask<br/>+ Local CLAHE"]
    C --> D["Midtone Gamma<br/>out = in^(1/γ)"]
    D --> E["Causal Vertical<br/>Hysteresis Comp"]
    E --> F["Halftoning<br/>(8 Algorithms)"]
    F --> G["576-Dot Thermal Head<br/>(USB or BLE)"]
    F -.-> H["Thermal PSF<br/>Simulator Preview"]
```

---

## Halftoning Algorithms Explained (with Visual Comparison)

All 8 algorithms below were rendered from the exact same preprocessed 576 px input and passed through the physical thermal PSF simulator:

![8 Halftoning Algorithms Comparison](screenshots/algorithms_comparison.png)

### 1. Dot-Gain-Aware Error Diffusion (`dot_gain_ed`) — *Default for Photos & Portraits*

Standard error diffusion assumes every black dot is an ideal crisp square. **Dot-Gain-Aware ED** models physical thermal bloom *inside* the quantization loop: whenever a black dot `★` is burned, it injects pre-lightening compensation (`+h`, `+v`, `+d`) into unvisited neighbors (stronger vertically to counter resistor heat memory) alongside serpentine Floyd-Steinberg error diffusion.

```text
  Scan direction alternates every row (Serpentine: → on even rows, ← on odd rows)

  Error diffusion (Floyd-Steinberg):         Physical thermal bleed compensation (when ★ = BLACK):
  ┌───────┬───────┬───────┐                  ┌───────┬───────┬───────┐
  │       │  ★    │ +7/16 │  row y           │       │  ★    │ +h    │  h = 0.28 · dot_gain
  ├───────┼───────┼───────┤                  ├───────┼───────┼───────┤
  │ +3/16 │ +5/16 │ +1/16 │  row y+1         │  +d   │  +v   │  +d   │  v = 0.44 · dot_gain
  └───────┴───────┴───────┘                  └───────┴───────┴───────┘  d = 0.14 · dot_gain
```

- **Strengths:** Preserves delicate skin tones, bright highlights, and fine detail without midtone muddying.

---

### 2. Atkinson Dithering (`atkinson`) — *Classic Crisp Highlights*

Invented by Bill Atkinson for the original Macintosh. It diffuses only **6/8 (75%)** of the quantization error across 6 neighbors and **discards 25%** — which naturally suppresses dot clustering on thermal paper.

```text
  Total diffused = 6/8 (25% discarded → airy highlights & high local contrast)

  ┌───────┬───────┬───────┬───────┐
  │       │  ★    │  1/8  │  1/8  │  row y
  ├───────┼───────┼───────┼───────┤
  │  1/8  │  1/8  │  1/8  │       │  row y+1
  ├───────┼───────┼───────┼───────┤
  │       │  1/8  │       │       │  row y+2
  └───────┴───────┴───────┴───────┘
```

- **Strengths:** Very clean highlights and punchy portraits; slightly clips the darkest shadow gradients.

---

### 3. Floyd-Steinberg Serpentine (`floyd`) — *Classic All-Rounder*

Diffuses **100%** of the quantization error to 4 immediate neighbors. Alternating scan direction each row (**serpentine**) breaks up the diagonal "worm" artifacts of standard left-to-right scanning.

```text
  Even rows (→):                             Odd rows (←):
  ┌───────┬───────┬───────┐                  ┌───────┬───────┬───────┐
  │       │  ★    │  7/16 │  row y           │  7/16 │  ★    │       │  row y
  ├───────┼───────┼───────┤                  ├───────┼───────┼───────┤
  │  3/16 │  5/16 │  1/16 │  row y+1         │  1/16 │  5/16 │  3/16 │  row y+1
  └───────┴───────┴───────┘                  └───────┴───────┴───────┘
```

- **Strengths:** Accurate global tone reproduction across the full dynamic range.

---

### 4. Jarvis-Judice-Ninke (`jjn`) & 5. Stucki (`stucki`) — *Wide-Kernel Smooth Gradients*

Both spread 100% of the error across **12 neighbors over 3 rows** (serpentine). Spreading error further produces smoother sky/cloud gradients with fewer micro-artifacts, at the cost of slightly softer sharp edges.

```text
  Jarvis-Judice-Ninke (÷ 48):                Stucki (÷ 42 — slightly sharper):
  ┌────┬────┬────┬────┬────┐                 ┌────┬────┬────┬────┬────┐
  │    │    │ ★  │ 7  │ 5  │  y              │    │    │ ★  │ 8  │ 4  │  y
  ├────┼────┼────┼────┼────┤                 ├────┼────┼────┼────┼────┤
  │ 3  │ 5  │ 7  │ 5  │ 3  │  y+1            │ 2  │ 4  │ 8  │ 4  │ 2  │  y+1
  ├────┼────┼────┼────┼────┤                 ├────┼────┼────┼────┼────┤
  │ 1  │ 3  │ 5  │ 3  │ 1  │  y+2            │ 1  │ 2  │ 4  │ 2  │ 1  │  y+2
  └────┴────┴────┴────┴────┘                 └────┴────┴────┴────┴────┘
```

---

### 6. Blue Noise (`blue_noise`) — *Void-and-Cluster 64×64 Mask*

Instead of sequential error diffusion, every pixel is compared directly against a **tileable 64×64 blue-noise threshold matrix** generated via Ulichney's *void-and-cluster* algorithm.

```text
  White Noise (clumpy)      Bayer (grid lines)        Blue Noise (isotropic)
  ██  █   ███  █            █ · █ · █ · █ ·           █   ·   █     ·   █
    ██  █    ██             · · · · · · · ·             ·   █   ·   █
  █   ███  █                █ · █ · █ · █ ·           ·   █   ·   ·   █
```

- **Strengths:** Completely free of directional worms or grid lines, naturally keeps thermal dots evenly spaced, and runs in a single vectorized comparison.

---

### 7. Ordered Bayer 8×8 (`bayer8`) — *Structured Retro Halftone*

Thresholds the image against a recursive 8×8 Bayer dispersal matrix:

```text
  Base 2×2 Bayer:       Recursive 4×4 (÷ 16):
  ┌───┬───┐             ┌────┬────┬────┬────┐
  │ 0 │ 2 │             │  0 │  8 │  2 │ 10 │
  ├───┼───┤     ──►     ├────┼────┼────┼────┤
  │ 3 │ 1 │             │ 12 │  4 │ 14 │  6 │   ──►  8×8 tiled across 576 px
  └───┴───┘             ├────┼────┼────┼────┤
                        │  3 │ 11 │  1 │  9 │
                        ├────┼────┼────┼────┤
                        │ 15 │  7 │ 13 │  5 │
                        └────┴────┴────┴────┘
```

- **Strengths:** Instant, deterministic, stylized crosshatch/newspaper aesthetic.

---

### 8. Hard Threshold (`threshold`) — *Line Art & Text*

Pure binary cutoff (`pixel >= 0.5 ? white : black`) with zero dithering speckles — ideal for diagrams, QR codes, barcodes, schematics, and crisp typography.

---

## Paperang P2 Protocol Notes

Implemented in [`printer.py`](printer.py) and [`paperang_p2.py`](paperang_p2.py):

```text
  Packet Frame:
  ┌──────┬──────┬──────┬────────────┬─────────────┬──────────────┬──────┐
  │ 0x02 │  op  │ idx  │ len (u16)  │ payload ... │ crc32 (u32)  │ 0x03 │
  │  1B  │  1B  │  1B  │   2B LE    │   len B     │    4B LE     │  1B  │
  └──────┴──────┴──────┴────────────┴─────────────┴──────────────┴──────┘
```

- **CRC32 handshake:** `SET_CRC_KEY` (`op = 24`) is signed with `0x35769521` and sends a 4-byte seed `K`; all subsequent packets use `active_key = 0x35769521 ^ K`.
- **Raster payload limit:** `PRINT_DATA` (`op = 0`) takes 72 bytes/row (`576 px`, `1 = black`, MSB first). Firmware rejects single packets larger than ~1024 bytes with error `0x02`, so both USB and BLE stream in **12-row (864 B)** packets.
- **BLE GATT service (`0000ff00`):**
  - `0000ff01` — notifications (printer replies)
  - `0000ff02` — write-without-response (outgoing packets)
  - `0000ff03` — flow control (`01 <n>` grants `n` write credits; `02 <len LE>` reports max chunk size, typically `100` bytes)
- **USB (`VID_4348&PID_5584`):** Enumerates on Windows as a standard USB Printing Support device (`GUID_DEVINTERFACE_USBPRINT`) speaking the exact same binary frame protocol.

---

## Repository Layout

```text
thermal-printer-paperangp2/
├── pyproject.toml      # uv project metadata, scripts, and ruff configuration
├── uv.lock             # Reproducible dependency lockfile
├── run_studio.py       # Entry point for `uv run paperang-studio`
├── gui.py              # PySide6 dark-mode Studio frontend
├── algorithms.py       # Preprocessing, 8 halftoning algorithms & thermal PSF simulator
├── printer.py          # Unified USB (Windows USBPRINT) + BLE (bleak) protocol driver
├── paperang_p2.py      # Standalone CLI (`uv run paperang-cli`)
├── screenshots/        # GUI & algorithm comparison screenshots
└── README.md
```

## Requirements

- **Python:** 3.11+ (managed automatically via `uv`)
- **OS:** Windows 10/11 for native USB (`USBPRINT`); BLE (`bleak`) works cross-platform
- **Dependencies:** `PySide6`, `bleak`, `numpy`, `pillow`, `scipy` (auto-resolved by `uv run`)
