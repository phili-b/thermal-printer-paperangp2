// Paperang P2 protocol + image processing. Pure functions, no DOM / Bluetooth here,
// so it can be unit-tested in Node (see tests/check_protocol.mjs).

export const WIDTH_PX = 576;
export const BYTES_PER_ROW = WIDTH_PX / 8;
export const ROWS_PER_PACKET = 12; // 864 B; the P2 rejects payloads > ~1024 B (reply 0x02)

export const STD_CRC_KEY = 0x35769521;
export const KEY_SEED = 0x11111111;

export const Op = {
  PRINT_DATA: 0,
  GET_BATTERY: 16,
  SENT_BATTERY: 17,
  GET_MODEL: 6,
  SENT_MODEL: 7,
  SET_CRC_KEY: 24,
  SET_DENSITY: 25,
  FEED_LINE: 26,
};

export const BLE = {
  service: "0000ff00-0000-1000-8000-00805f9b34fb",
  notify: "0000ff01-0000-1000-8000-00805f9b34fb", // printer replies
  write: "0000ff02-0000-1000-8000-00805f9b34fb", // commands + raster
  flow: "0000ff03-0000-1000-8000-00805f9b34fb", // 01 <n>: n write credits, 02 <u16>: chunk size
};

// --- CRC32 with a custom initial value (same as Python zlib.crc32(data, key)) ---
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

/** Parse all complete frames from a buffer. */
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

// --- Image processing -------------------------------------------------------

/** RGBA pixels (already resized to WIDTH_PX wide) -> float gray [0,1] with tone adjustments. */
export function toGray(rgba, w, h, { brightness = 1, contrast = 1.1, gamma = 1.22, autoLevels = true, invert = false } = {}) {
  const g = new Float32Array(w * h);
  for (let i = 0; i < g.length; i++) {
    const a = rgba[i * 4 + 3] / 255; // transparent -> white
    const l = (0.299 * rgba[i * 4] + 0.587 * rgba[i * 4 + 1] + 0.114 * rgba[i * 4 + 2]) / 255;
    g[i] = l * a + (1 - a);
  }
  if (autoLevels) {
    const hist = new Uint32Array(256);
    for (const v of g) hist[Math.min(255, (v * 255) | 0)]++;
    const clip = g.length * 0.01;
    let lo = 0, hi = 255, acc = 0;
    for (; lo < 255; lo++) { acc += hist[lo]; if (acc > clip) break; }
    acc = 0;
    for (; hi > 0; hi--) { acc += hist[hi]; if (acc > clip) break; }
    if (hi > lo) for (let i = 0; i < g.length; i++) g[i] = Math.min(1, Math.max(0, (g[i] * 255 - lo) / (hi - lo)));
  }
  for (let i = 0; i < g.length; i++) {
    let v = g[i] * brightness;
    v = (v - 0.5) * contrast + 0.5;
    v = Math.pow(Math.min(1, Math.max(0, v)), 1 / gamma); // lift midtones: thermal dots bloom
    g[i] = invert ? 1 - v : v;
  }
  return g;
}

const KERNELS = {
  // [dy, dx, weight]; serpentine mirrors dx on odd rows
  atkinson: { serpentine: false, k: [[0, 1, 1 / 8], [0, 2, 1 / 8], [1, -1, 1 / 8], [1, 0, 1 / 8], [1, 1, 1 / 8], [2, 0, 1 / 8]] },
  floyd: { serpentine: true, k: [[0, 1, 7 / 16], [1, -1, 3 / 16], [1, 0, 5 / 16], [1, 1, 1 / 16]] },
};

/** Returns Uint8Array(w*h) where 1 = black dot. */
export function halftone(gray, w, h, algorithm = "atkinson") {
  const out = new Uint8Array(w * h);
  if (algorithm === "threshold") {
    for (let i = 0; i < out.length; i++) out[i] = gray[i] < 0.5 ? 1 : 0;
    return out;
  }
  const { serpentine, k } = KERNELS[algorithm];
  const buf = Float32Array.from(gray);
  for (let y = 0; y < h; y++) {
    const rev = serpentine && y % 2 === 1;
    for (let i = 0; i < w; i++) {
      const x = rev ? w - 1 - i : i;
      const old = buf[y * w + x];
      const nw = old >= 0.5 ? 1 : 0;
      out[y * w + x] = nw ? 0 : 1;
      const err = old - nw;
      for (const [dy, dx, wt] of k) {
        const nx = x + (rev ? -dx : dx), ny = y + dy;
        if (nx >= 0 && nx < w && ny < h) buf[ny * w + nx] += err * wt;
      }
    }
  }
  return out;
}

/** 1 byte per dot (1 = black) -> packed raster rows, MSB first (P2 format). */
export function packRaster(bits, w, h) {
  const out = new Uint8Array((w / 8) * h);
  for (let y = 0; y < h; y++)
    for (let x = 0; x < w; x++) if (bits[y * w + x]) out[y * (w / 8) + (x >> 3)] |= 0x80 >> (x & 7);
  return out;
}
