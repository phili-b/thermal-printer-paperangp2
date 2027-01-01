// Paperang P2 protocol + thermal image processing (pure JS, no DOM/Bluetooth).
// Unit-tested in Node via tests/check_protocol.mjs.

export const WIDTH_PX = 576;
export const BYTES_PER_ROW = WIDTH_PX / 8;
export const ROWS_PER_PACKET = 12; // 864 B; P2 rejects payloads > ~1024 B (error 0x02)

export const STD_CRC_KEY = 0x35769521;
export const KEY_SEED = 0x11111111;

export const Op = {
  PRINT_DATA: 0,
  GET_MODEL: 6,
  SENT_MODEL: 7,
  GET_BATTERY: 16,
  SENT_BATTERY: 17,
  SET_CRC_KEY: 24,
  SET_DENSITY: 25,
  FEED_LINE: 26,
};

export const BLE = {
  service: "0000ff00-0000-1000-8000-00805f9b34fb",
  notify: "0000ff01-0000-1000-8000-00805f9b34fb",
  write: "0000ff02-0000-1000-8000-00805f9b34fb",
  flow: "0000ff03-0000-1000-8000-00805f9b34fb",
};

// --- CRC32 with custom initial key (matches Python zlib.crc32(data, key)) ---

const TABLE = (() => {
  const t = new Uint32Array(256);
  for (let n = 0; n < 256; n++) {
    let c = n;
    for (let k = 0; k < 8; k++) c = c & 1 ? 0xedb88320 ^ (c >>> 1) : c >>> 1;
    t[n] = c >>> 0;
  }
  return t;
})();

export function crc32(data, key = 0) {
  let c = ~key >>> 0;
  for (let i = 0; i < data.length; i++) c = TABLE[(c ^ data[i]) & 0xff] ^ (c >>> 8);
  return ~c >>> 0;
}

export const activeKey = (seed = KEY_SEED) => (STD_CRC_KEY ^ seed) >>> 0;

/** Frame: 02 | op | idx | len u16 LE | payload | crc32 u32 LE | 03 */
export function makePacket(op, payload, key, idx = 0) {
  const out = new Uint8Array(5 + payload.length + 5);
  const v = new DataView(out.buffer);
  out[0] = 0x02;
  out[1] = op;
  out[2] = idx & 0xff;
  v.setUint16(3, payload.length, true);
  out.set(payload, 5);
  v.setUint32(5 + payload.length, crc32(payload, key), true);
  out[out.length - 1] = 0x03;
  return out;
}

export function parsePackets(buf) {
  const packets = [];
  let pos = 0;
  while (pos + 10 <= buf.length) {
    if (buf[pos] !== 0x02) { pos++; continue; }
    const len = buf[pos + 3] | (buf[pos + 4] << 8);
    const end = pos + 5 + len + 5;
    if (end > buf.length || buf[end - 1] !== 0x03) { pos++; continue; }
    packets.push({ op: buf[pos + 1], idx: buf[pos + 2], payload: buf.slice(pos + 5, pos + 5 + len) });
    pos = end;
  }
  return packets;
}

export const u32le = (n) => new Uint8Array([n & 0xff, (n >>> 8) & 0xff, (n >>> 16) & 0xff, (n >>> 24) & 0xff]);
export const u16le = (n) => new Uint8Array([n & 0xff, (n >>> 8) & 0xff]);

// --- Fast separable box blur (O(W*H) per pass, 2 passes ≈ Gaussian) ---------

function boxBlurH(src, dst, w, h, r) {
  const inv = 1 / (2 * r + 1);
  for (let y = 0; y < h; y++) {
    const row = y * w;
    let acc = src[row] * (r + 1);
    for (let x = 1; x <= r; x++) acc += src[row + Math.min(w - 1, x)];
    for (let x = 0; x < w; x++) {
      dst[row + x] = acc * inv;
      const add = src[row + Math.min(w - 1, x + r + 1)];
      const sub = src[row + Math.max(0, x - r)];
      acc += add - sub;
    }
  }
}

function boxBlurV(src, dst, w, h, r) {
  const inv = 1 / (2 * r + 1);
  for (let x = 0; x < w; x++) {
    let acc = src[x] * (r + 1);
    for (let y = 1; y <= r; y++) acc += src[Math.min(h - 1, y) * w + x];
    for (let y = 0; y < h; y++) {
      dst[y * w + x] = acc * inv;
      const add = src[Math.min(h - 1, y + r + 1) * w + x];
      const sub = src[Math.max(0, y - r) * w + x];
      acc += add - sub;
    }
  }
}

export function fastBlur(src, w, h, radius, passes = 2) {
  let a = Float32Array.from(src);
  let b = new Float32Array(w * h);
  for (let p = 0; p < passes; p++) {
    boxBlurH(a, b, w, h, radius);
    boxBlurV(b, a, w, h, radius);
  }
  return a;
}

// --- Image processing: Tone mapping, CLAHE, Unsharp Mask, Hysteresis --------

/**
 * RGBA -> float32 grayscale [0, 1] (0 = black, 1 = white) with:
 * - auto-levels (1% clip)
 * - local tone mapping (shadows/highlights + local contrast CLAHE)
 * - unsharp mask (edge clarity)
 * - brightness, contrast, midtone gamma lift
 * - causal vertical thermal hysteresis pre-compensation
 */
export function toGray(
  rgba,
  w,
  h,
  {
    brightness = 1,
    contrast = 1.12,
    gamma = 1.22,
    localTone = 0.3,
    shadows = 0.15,
    sharpness = 0.45,
    hysteresis = 0.18,
    autoLevels = true,
    invert = false,
  } = {},
) {
  const n = w * h;
  const g = new Float32Array(n);
  for (let i = 0; i < n; i++) {
    const a = rgba[i * 4 + 3] / 255;
    const l = (0.299 * rgba[i * 4] + 0.587 * rgba[i * 4 + 1] + 0.114 * rgba[i * 4 + 2]) / 255;
    g[i] = l * a + (1 - a);
  }

  // 1. Auto-levels (1% black/white clip)
  if (autoLevels) {
    const hist = new Uint32Array(256);
    for (let i = 0; i < n; i++) hist[Math.min(255, (g[i] * 255) | 0)]++;
    const clip = n * 0.01;
    let lo = 0, hi = 255, acc = 0;
    for (; lo < 255; lo++) { acc += hist[lo]; if (acc > clip) break; }
    acc = 0;
    for (; hi > 0; hi--) { acc += hist[hi]; if (acc > clip) break; }
    if (hi > lo) {
      const inv = 1 / (hi - lo);
      for (let i = 0; i < n; i++) g[i] = Math.min(1, Math.max(0, (g[i] * 255 - lo) * inv));
    }
  }

  // 2. Local tone mapping (shadow lift + pseudo-CLAHE local contrast)
  if (localTone > 0.001 || Math.abs(shadows) > 0.001) {
    const mu = fastBlur(g, w, h, 24, 2);
    let stdArr = null;
    if (localTone > 0.001) {
      const sq = new Float32Array(n);
      for (let i = 0; i < n; i++) sq[i] = g[i] * g[i];
      const sqMu = fastBlur(sq, w, h, 24, 2);
      stdArr = sqMu;
      for (let i = 0; i < n; i++) stdArr[i] = Math.sqrt(Math.max(sqMu[i] - mu[i] * mu[i], 1e-4));
    }
    for (let i = 0; i < n; i++) {
      let v = g[i];
      // Shadow recovery: lift dark regions based on local illumination without blowing highlights
      if (Math.abs(shadows) > 0.001) {
        const darkWeight = (1 - mu[i]) * (1 - mu[i]);
        v = Math.min(1, Math.max(0, v + shadows * 0.45 * darkWeight * (1 - v)));
      }
      // Local contrast (CLAHE-style clipped local gain)
      if (stdArr) {
        const gain = Math.min(2.1, Math.max(0.75, 0.22 / Math.max(stdArr[i], 0.06)));
        const local = Math.min(1, Math.max(0, mu[i] + (v - mu[i]) * gain));
        v = v * (1 - localTone) + local * localTone;
      }
      g[i] = v;
    }
  }

  // 3. Unsharp mask (radius = 2px, crisp eyes/glasses/text)
  if (sharpness > 0.001) {
    const blur = fastBlur(g, w, h, 2, 1);
    const amt = sharpness * 1.4;
    for (let i = 0; i < n; i++) {
      const diff = g[i] - blur[i];
      if (Math.abs(diff) > 0.008) g[i] = Math.min(1, Math.max(0, g[i] + diff * amt));
    }
  }

  // 4. Global brightness, contrast, midtone gamma lift
  const invGamma = 1 / gamma;
  for (let i = 0; i < n; i++) {
    let v = g[i] * brightness;
    v = (v - 0.5) * contrast + 0.5;
    v = Math.pow(Math.min(1, Math.max(0, v)), invGamma);
    g[i] = invert ? 1 - v : v;
  }

  // 5. Causal vertical thermal hysteresis pre-compensation
  if (hysteresis > 0.001) {
    const decay = 0.72;
    const prev = new Float32Array(w);
    for (let y = 0; y < h; y++) {
      const row = y * w;
      for (let x = 0; x < w; x++) {
        const d = 1 - g[row + x];
        g[row + x] = Math.min(1, g[row + x] + hysteresis * 0.26 * prev[x] * (1 - d * 0.35));
        prev[x] = decay * prev[x] + (1 - decay) * d;
      }
    }
  }

  return g;
}

// --- Halftoning -------------------------------------------------------------

const KERNELS = {
  atkinson: {
    serpentine: false,
    k: [[0, 1, 1 / 8], [0, 2, 1 / 8], [1, -1, 1 / 8], [1, 0, 1 / 8], [1, 1, 1 / 8], [2, 0, 1 / 8]],
  },
  floyd: {
    serpentine: true,
    k: [[0, 1, 7 / 16], [1, -1, 3 / 16], [1, 0, 5 / 16], [1, 1, 1 / 16]],
  },
};

/** Returns Uint8Array(w*h) where 1 = black dot, 0 = white. */
export function halftone(gray, w, h, algorithm = "dot_gain_ed", dotGain = 0.22) {
  const out = new Uint8Array(w * h);
  if (algorithm === "threshold") {
    for (let i = 0; i < out.length; i++) out[i] = gray[i] < 0.5 ? 1 : 0;
    return out;
  }

  const buf = Float32Array.from(gray);

  if (algorithm === "dot_gain_ed") {
    const hBleed = dotGain * 0.28;
    const vBleed = dotGain * 0.44;
    const dBleed = dotGain * 0.14;
    for (let y = 0; y < h; y++) {
      const rev = (y & 1) === 1;
      const sign = rev ? -1 : 1;
      const row = y * w;
      for (let i = 0; i < w; i++) {
        const x = rev ? w - 1 - i : i;
        const old = buf[row + x];
        const isWhite = old >= 0.5;
        out[row + x] = isWhite ? 0 : 1;
        if (!isWhite) {
          const nxR = x + sign;
          if (nxR >= 0 && nxR < w) buf[row + nxR] += hBleed;
          if (y + 1 < h) {
            const nRow = (y + 1) * w;
            buf[nRow + x] += vBleed;
            if (x - sign >= 0 && x - sign < w) buf[nRow + x - sign] += dBleed;
            if (x + sign >= 0 && x + sign < w) buf[nRow + x + sign] += dBleed;
          }
        }
        const err = old - (isWhite ? 1 : 0);
        const nxR = x + sign;
        if (nxR >= 0 && nxR < w) buf[row + nxR] += err * (7 / 16);
        if (y + 1 < h) {
          const nRow = (y + 1) * w;
          if (x - sign >= 0 && x - sign < w) buf[nRow + x - sign] += err * (3 / 16);
          buf[nRow + x] += err * (5 / 16);
          if (x + sign >= 0 && x + sign < w) buf[nRow + x + sign] += err * (1 / 16);
        }
      }
    }
    return out;
  }

  const { serpentine, k } = KERNELS[algorithm] ?? KERNELS.atkinson;
  for (let y = 0; y < h; y++) {
    const rev = serpentine && (y & 1) === 1;
    for (let i = 0; i < w; i++) {
      const x = rev ? w - 1 - i : i;
      const old = buf[y * w + x];
      const nw = old >= 0.5 ? 1 : 0;
      out[y * w + x] = nw ? 0 : 1;
      const err = old - nw;
      for (const [dy, dx, wt] of k) {
        const nx = x + (rev ? -dx : dx);
        const ny = y + dy;
        if (nx >= 0 && nx < w && ny < h) buf[ny * w + nx] += err * wt;
      }
    }
  }
  return out;
}

/**
 * Simulate physical thermal paper output (dot bloom + vertical cooling tail + warm paper).
 * Returns Uint8ClampedArray RGBA (w * h * 4) ready for Canvas ImageData.
 */
export function simulateThermalRgba(bits, w, h, { dotGain = 0.22, density = 95 } = {}) {
  const rgba = new Uint8ClampedArray(w * h * 4);
  const gainScale = (0.75 + 0.55 * (density / 100)) * (1 + dotGain * 1.4);
  // 4x3 asymmetric thermal PSF (stronger downward along feed axis y)
  const k00 = 0.024, k01 = 0.064, k02 = 0.024;
  const k10 = 0.080, k11 = 0.448, k12 = 0.080;
  const k20 = 0.032, k21 = 0.144, k22 = 0.032;
  const k30 = 0.008, k31 = 0.048, k32 = 0.008;

  for (let y = 0; y < h; y++) {
    const ym1 = y > 0 ? y - 1 : 0;
    const yp1 = y + 1 < h ? y + 1 : h - 1;
    const yp2 = y + 2 < h ? y + 2 : h - 1;
    for (let x = 0; x < w; x++) {
      const xm1 = x > 0 ? x - 1 : 0;
      const xp1 = x + 1 < w ? x + 1 : w - 1;
      const bloom =
        bits[ym1 * w + xm1] * k00 + bits[ym1 * w + x] * k01 + bits[ym1 * w + xp1] * k02 +
        bits[y * w + xm1] * k10 + bits[y * w + x] * k11 + bits[y * w + xp1] * k12 +
        bits[yp1 * w + xm1] * k20 + bits[yp1 * w + x] * k21 + bits[yp1 * w + xp1] * k22 +
        bits[yp2 * w + xm1] * k30 + bits[yp2 * w + x] * k31 + bits[yp2 * w + xp1] * k32;

      const ink = Math.min(1, Math.pow(Math.min(1.3, bloom * gainScale), 0.88));
      const inv = 1 - ink;
      const p = (y * w + x) * 4;
      rgba[p] = (246 * inv + 26 * ink) | 0;
      rgba[p + 1] = (244 * inv + 28 * ink) | 0;
      rgba[p + 2] = (238 * inv + 34 * ink) | 0;
      rgba[p + 3] = 255;
    }
  }
  return rgba;
}

/** 1 byte per dot (1 = black) -> packed raster rows, MSB first (P2 format). */
export function packRaster(bits, w, h) {
  const out = new Uint8Array((w / 8) * h);
  for (let y = 0; y < h; y++)
    for (let x = 0; x < w; x++) if (bits[y * w + x]) out[y * (w / 8) + (x >> 3)] |= 0x80 >> (x & 7);
  return out;
}
