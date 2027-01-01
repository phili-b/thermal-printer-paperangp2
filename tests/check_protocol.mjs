// Checks the JS protocol & thermal image processing code against the Python reference.
// Usage: node tests/check_protocol.mjs <python-reference.json>
import { readFileSync } from "node:fs";
import {
  Op, STD_CRC_KEY, KEY_SEED, activeKey, crc32, halftone, makePacket,
  packRaster, parsePackets, simulateThermalRgba, toGray, u32le,
} from "../docs/paperang.mjs";

const hex = (u8) => Buffer.from(u8).toString("hex");
const ref = JSON.parse(readFileSync(process.argv[2], "utf8"));
let failed = 0;
const check = (name, got, want) => {
  const ok = got === want;
  if (!ok) failed++;
  console.log(`${ok ? "PASS" : "FAIL"}  ${name}${ok ? "" : `\n  got  ${got}\n  want ${want}`}`);
};

// 1. Handshake packet (captured from real printer session)
check("SET_CRC_KEY frame == bytes accepted by real printer",
  hex(makePacket(Op.SET_CRC_KEY, u32le(KEY_SEED), STD_CRC_KEY, 0)), "021800040011111111508dec2103");

// 2. Frames signed with derived key vs Python make_packet
check("active key", activeKey().toString(16), ref.active_key);
check("GET_MODEL frame", hex(makePacket(6, new Uint8Array([1]), activeKey(), 3)), ref.get_model);
const payload = Uint8Array.from({ length: 864 }, (_, i) => (i * 37 + 11) & 0xff);
check("864 B PRINT_DATA frame", hex(makePacket(0, payload, activeKey(), 7)), ref.print_864);
check("crc32 with custom init", crc32(payload, 0x24678430).toString(16), ref.crc);

// 3. Parser round-trip with leading junk and two frames
const f1 = makePacket(17, new Uint8Array([0x44]), activeKey(), 1);
const f2 = makePacket(7, new TextEncoder().encode("Paperang_P2"), activeKey(), 2);
const parsed = parsePackets(Uint8Array.from([0xff, 0x00, ...f1, ...f2]));
check("parser finds both frames", JSON.stringify(parsed.map((p) => [p.op, p.idx, hex(p.payload)])),
  JSON.stringify([[17, 1, "44"], [7, 2, hex(new TextEncoder().encode("Paperang_P2"))]]));

// 4. Raster packing vs numpy.packbits
const w = 576, h = 3;
const bits = new Uint8Array(w * h);
for (let y = 0; y < h; y++) for (let x = 0; x < w; x++) bits[y * w + x] = (x * 7 + y * 13) % 5 < 2 ? 1 : 0;
check("packRaster == numpy.packbits", hex(packRaster(bits, w, h)), ref.packbits);

// 5. Halftoning sanity (including dot_gain_ed)
for (const algo of ["dot_gain_ed", "atkinson", "floyd"]) {
  const gray = new Float32Array(w * 64).fill(0.5);
  const out = halftone(gray, w, 64, algo);
  const frac = out.reduce((a, b) => a + b, 0) / out.length;
  const ok = algo === "floyd" ? Math.abs(frac - 0.5) < 0.03 : frac > 0.25 && frac < 0.7;
  if (!ok) failed++;
  console.log(`${ok ? "PASS" : "FAIL"}  ${algo} mid-gray black fraction = ${frac.toFixed(3)}`);
}
const white = halftone(new Float32Array(w * 8).fill(1), w, 8, "dot_gain_ed");
check("all-white stays white", String(white.reduce((a, b) => a + b, 0)), "0");

// 6. Local tone mapping + unsharp + hysteresis stays finite and in [0, 1]
const grad = new Uint8ClampedArray(64 * 64 * 4);
for (let i = 0; i < 64 * 64; i++) {
  const v = (i % 64) * 4;
  grad[i * 4] = v; grad[i * 4 + 1] = v; grad[i * 4 + 2] = v; grad[i * 4 + 3] = 255;
}
const mapped = toGray(grad, 64, 64, { localTone: 0.35, shadows: 0.2, sharpness: 0.6, hysteresis: 0.2 });
const inRange = mapped.every((v) => Number.isFinite(v) && v >= 0 && v <= 1);
check("toGray local tone + unsharp + hysteresis in [0,1]", String(inRange), "true");

// 7. Thermal simulator returns valid warm-paper RGBA
const sim = simulateThermalRgba(bits, w, h, { dotGain: 0.22, density: 95 });
check("simulateThermalRgba length", String(sim.length), String(w * h * 4));
check("simulateThermalRgba opaque alpha", String(sim[3]), "255");

console.log(failed ? `\n${failed} check(s) FAILED` : "\nAll checks passed");
process.exit(failed ? 1 : 0);
