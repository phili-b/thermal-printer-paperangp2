import {
  BLE, BYTES_PER_ROW, KEY_SEED, Op, ROWS_PER_PACKET, STD_CRC_KEY, WIDTH_PX,
  activeKey, halftone, makePacket, packRaster, parsePackets, toGray, u16le, u32le,
} from "./paperang.mjs";

const $ = (id) => document.getElementById(id);
const log = (msg) => { $("log").textContent = `${new Date().toLocaleTimeString()}  ${msg}\n` + $("log").textContent; };

// --- Printer (Web Bluetooth) -------------------------------------------------

class Printer {
  constructor() { this.device = null; this.chars = {}; this.credits = 0; this.chunk = 100; this.idx = 0; this.waiters = []; this.key = activeKey(); this.errors = []; }

  get connected() { return !!this.device?.gatt?.connected; }

  async connect() {
    this.device = await navigator.bluetooth.requestDevice({
      filters: [{ namePrefix: "Paperang" }],
      optionalServices: [BLE.service], // ff00 is not advertised, so it must be requested explicitly
    });
    this.device.addEventListener("gattserverdisconnected", () => { log("Disconnected"); updateUi(); });
    const server = await this.device.gatt.connect();
    const svc = await server.getPrimaryService(BLE.service);
    for (const k of ["notify", "write", "flow"]) this.chars[k] = await svc.getCharacteristic(BLE[k]);

    this.credits = 0;
    this.chars.flow.addEventListener("characteristicvaluechanged", (e) => this.onFlow(new Uint8Array(e.target.value.buffer)));
    this.chars.notify.addEventListener("characteristicvaluechanged", (e) => this.onReply(new Uint8Array(e.target.value.buffer)));
    await this.chars.flow.startNotifications();
    await this.chars.notify.startNotifications();
    await sleep(300);
    if (this.credits === 0) this.credits = 4; // printer normally grants 4 credits on subscribe

    this.idx = 0;
    const r = await this.request(makePacket(Op.SET_CRC_KEY, u32le(KEY_SEED), STD_CRC_KEY, this.idx++), Op.SET_CRC_KEY);
    if (!r || r.payload[0] !== 0) throw new Error("CRC key handshake failed");
  }

  onFlow(b) {
    if (b[0] === 1) this.credits += b[1];
    else if (b[0] === 2) this.chunk = b[1] | (b[2] << 8);
  }

  onReply(b) {
    for (const p of parsePackets(b)) {
      // PRINT_DATA replies carry an error code when the printer rejects a packet
      if (p.op === Op.PRINT_DATA && p.payload[0]) this.errors.push(p.payload[0]);
      this.waiters.slice().forEach((w) => w.op === p.op && w.resolve(p));
    }
  }

  async write(bytes) {
    let off = 0;
    while (off < bytes.length) {
      const t0 = performance.now();
      while (this.credits <= 0) {
        if (performance.now() - t0 > 10000) throw new Error("Timed out waiting for printer flow-control credit");
        await sleep(15);
      }
      const part = bytes.slice(off, off + this.chunk);
      try {
        await this.chars.write.writeValueWithoutResponse(part);
      } catch (e) {
        // The negotiated MTU may be smaller than the printer's advertised 100 B chunk.
        if (this.chunk > 20) {
          log(`Write of ${part.length} B failed (${e.message}); retrying with 20 B chunks`);
          this.chunk = 20;
          continue;
        }
        throw e;
      }
      this.credits--;
      off += part.length;
    }
  }

  request(packet, expectOp, timeoutMs = 2500) {
    return new Promise(async (resolve) => {
      const w = { op: expectOp, resolve: (p) => { clearTimeout(timer); this.waiters = this.waiters.filter((x) => x !== w); resolve(p); } };
      const timer = setTimeout(() => { this.waiters = this.waiters.filter((x) => x !== w); resolve(null); }, timeoutMs);
      this.waiters.push(w);
      await this.write(packet);
    });
  }

  async info() {
    const bat = await this.request(makePacket(Op.GET_BATTERY, new Uint8Array([1]), this.key, this.idx++), Op.SENT_BATTERY);
    const model = await this.request(makePacket(Op.GET_MODEL, new Uint8Array([1]), this.key, this.idx++), Op.SENT_MODEL);
    return { battery: bat?.payload[0], model: model ? new TextDecoder().decode(model.payload) : "?" };
  }

  async print(raster, { density, feed }, onProgress) {
    this.errors = [];
    if (density != null) await this.request(makePacket(Op.SET_DENSITY, new Uint8Array([density]), this.key, this.idx++), Op.SET_DENSITY, 1500);
    const step = ROWS_PER_PACKET * BYTES_PER_ROW;
    for (let off = 0; off < raster.length; off += step) {
      await this.write(makePacket(Op.PRINT_DATA, raster.slice(off, off + step), this.key, this.idx++));
      onProgress?.(Math.min(1, (off + step) / raster.length));
      await sleep(10);
    }
    if (feed > 0) await this.request(makePacket(Op.FEED_LINE, u16le(feed), this.key, this.idx++), Op.FEED_LINE, 4000);
    await sleep(300);
    if (this.errors.length) throw new Error(`Printer rejected ${this.errors.length} packet(s) (code ${this.errors[0]})`);
  }

  disconnect() { if (this.connected) this.device.gatt.disconnect(); }
}

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const printer = new Printer();

// --- Image pipeline ----------------------------------------------------------

let sourceBitmap = null;
let current = null; // { bits, w, h }

function render() {
  if (!sourceBitmap) return;
  const w = WIDTH_PX;
  const h = Math.max(1, Math.round(sourceBitmap.height * (w / sourceBitmap.width)));
  const c = document.createElement("canvas");
  c.width = w; c.height = h;
  const ctx = c.getContext("2d", { willReadFrequently: true });
  ctx.fillStyle = "#fff"; ctx.fillRect(0, 0, w, h);
  ctx.imageSmoothingQuality = "high";
  ctx.drawImage(sourceBitmap, 0, 0, w, h);
  const gray = toGray(ctx.getImageData(0, 0, w, h).data, w, h, {
    brightness: +$("brightness").value, contrast: +$("contrast").value, gamma: +$("gamma").value,
    autoLevels: $("autolevels").checked, invert: $("invert").checked,
  });
  const bits = halftone(gray, w, h, $("algorithm").value);
  current = { bits, w, h };

  const out = $("preview");
  out.width = w; out.height = h;
  const img = out.getContext("2d").createImageData(w, h);
  for (let i = 0; i < bits.length; i++) {
    const v = bits[i] ? 20 : 248;
    img.data.set([v, v, v, 255], i * 4);
  }
  out.getContext("2d").putImageData(img, 0, 0);
  $("meta").textContent = `${w} × ${h} px · ${(w / 300 * 25.4).toFixed(1)} × ${(h / 300 * 25.4).toFixed(1)} mm`;
  updateUi();
}

let timer;
const scheduleRender = () => { clearTimeout(timer); timer = setTimeout(render, 80); };

function updateUi() {
  $("connect").textContent = printer.connected ? "Disconnect" : "Connect printer";
  $("print").disabled = !(printer.connected && current);
  $("status").textContent = printer.connected ? "● connected" : "○ not connected";
  $("status").className = printer.connected ? "ok" : "";
  for (const id of ["brightness", "contrast", "gamma"]) $(`${id}-v`).textContent = (+$(id).value).toFixed(2);
  $("density-v").textContent = `${$("density").value}%`;
}

// --- Wiring --------------------------------------------------------------------

$("connect").onclick = async () => {
  try {
    if (printer.connected) { printer.disconnect(); return; }
    $("connect").disabled = true;
    await printer.connect();
    const i = await printer.info();
    log(`Connected: ${i.model}, battery ${i.battery}%`);
    $("status").textContent = `● ${i.model} · ${i.battery}%`;
  } catch (e) { log(`Connect failed: ${e.message}`); }
  finally { $("connect").disabled = false; updateUi(); }
};

$("file").onchange = async (e) => {
  const f = e.target.files[0];
  if (!f) return;
  sourceBitmap = await createImageBitmap(f);
  render();
};

$("print").onclick = async () => {
  if (!current || !printer.connected) return;
  $("print").disabled = true;
  try {
    const raster = packRaster(current.bits, current.w, current.h);
    await printer.print(raster, { density: +$("density").value, feed: +$("feed").value }, (p) => { $("progress").value = p; });
    log(`Printed ${current.w}×${current.h}`);
  } catch (e) { log(`Print failed: ${e.message}`); }
  finally { $("progress").value = 0; updateUi(); }
};

for (const id of ["algorithm", "brightness", "contrast", "gamma", "autolevels", "invert"]) $(id).oninput = scheduleRender;
for (const id of ["density", "feed"]) $(id).oninput = updateUi;

if (!navigator.bluetooth) {
  log("Web Bluetooth is not available. Open this page in Chrome on Android (HTTPS).");
  $("connect").disabled = true;
}
updateUi();
