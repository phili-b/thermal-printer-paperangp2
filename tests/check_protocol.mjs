// Checks the JS protocol/image code against bytes produced by the verified Python implementation.
// Usage: node tests/check_protocol.mjs <python-reference.json>
import { readFileSync } from "node:fs";
import {
  Op, STD_CRC_KEY, KEY_SEED, activeKey, crc32, halftone, makePacket, packRaster, parsePackets, u32le, toGray,
} from "../docs/paperang.mjs";

const hex = (u8) => Buffer.from(u8).toString("hex");
const ref = JSON.parse(readFileSync(process.argv[2], "utf8"));
let failed = 0;
const check = (name, got, want) => {
  const ok = got === want;
  if (!ok) failed++;
  console.log(`${ok ? "PASS" : "FAIL"}  ${name}${ok ? "" : `\n  got  ${got}\n  want ${want}`}`);
};

// 1. Handshake packet (captured from the real printer session; it accepted this frame)
check("SET_CRC_KEY frame == bytes accepted by real printer",
  hex(makePacket(Op.SET_CRC_KEY, u32le(KEY_SEED), STD_CRC_KEY, 0)), "021800040011111111508dec2103");

// 2. Frames signed with the derived key, vs Python make_packet
check("active key", activeKey().toString(16), ref.active_key);
check("GET_MODEL frame", hex(makePacket(6, new Uint8Array([1]), activeKey(), 3)), ref.get_model);
const payload = Uint8Array.from({ length: 864 }, (_, i) => (i * 37 + 11) & 0xff);
check("864 B PRINT_DATA frame", hex(makePacket(0, payload, activeKey(), 7)), ref.print_864);
check("crc32 with custom init", crc32(payload, 0x24678430).toString(16), ref.crc);

// 3. Parser round-trip, including junk and two back-to-back frames
const f1 = makePacket(17, new Uint8Array([0x44]), activeKey(), 1);
const f2 = makePacket(7, new TextEncoder().encode("Paperang_P2"), activeKey(), 2);
const parsed = parsePackets(Uint8Array.from([0xff, 0x00, ...f1, ...f2]));
check("parser finds both frames", JSON.stringify(parsed.map((p) => [p.op, p.idx, hex(p.payload)])),
  JSON.stringify([[17, 1, "44"], [7, 2, hex(new TextEncoder().encode("Paperang_P2"))]]));

// 4. Raster packing: known pattern must match Python np.packbits (MSB first, 1 = black)
const w = 576, h = 3;
const bits = new Uint8Array(w * h);
for (let y = 0; y < h; y++) for (let x = 0; x < w; x++) bits[y * w + x] = (x * 7 + y * 13) % 5 < 2 ? 1 : 0;
check("packRaster == numpy.packbits", hex(packRaster(bits, w, h)), ref.packbits);

// 5. Dither sanity: a mid-gray field should come out ~50% black for both error-diffusion kernels
for (const algo of ["atkinson", "floyd"]) {
  const gray = new Float32Array(w * 64).fill(0.5);
  const out = halftone(gray, w, 64, algo);
  const frac = out.reduce((a, b) => a + b, 0) / out.length;
  // Atkinson intentionally discards 25% of the error, so it is allowed to drift
  const ok = algo === "floyd" ? Math.abs(frac - 0.5) < 0.03 : frac > 0.3 && frac < 0.7;
  if (!ok) failed++;
  console.log(`${ok ? "PASS" : "FAIL"}  ${algo} mid-gray black fraction = ${frac.toFixed(3)}`);
}
const white = halftone(new Float32Array(w * 8).fill(1), w, 8, "atkinson");
check("all-white stays white", String(white.reduce((a, b) => a + b, 0)), "0");

// 6. Tone pipeline keeps the range
const px = new Uint8ClampedArray(4 * 4).fill(255);
const g = toGray(px, 2, 2, {});
check("white pixel stays white after tone curve", String(g[0]), "1");

console.log(failed ? `\n${failed} check(s) FAILED` : "\nAll checks passed");
process.exit(failed ? 1 : 0);
