import {
  BLE, BYTES_PER_ROW, KEY_SEED, Op, ROWS_PER_PACKET, STD_CRC_KEY, WIDTH_PX,
  activeKey, halftone, makePacket, packRaster, parsePackets, simulateThermalRgba,
  toGray, u16le, u32le,
} from "./paperang.mjs?v=5";

const APP_VERSION = "v5";
const $ = (id) => document.getElementById(id);
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const log = (msg) => {
  const el = $("log");
  if (el) el.textContent = `${new Date().toLocaleTimeString()}  ${msg}\n` + el.textContent;
};

window.addEventListener("error", (e) => log(`ERR: ${e.message}`));
window.addEventListener("unhandledrejection", (e) => log(`ERR: ${e.reason?.message || e.reason}`));

const STORAGE_KEY = "paperang_p2_settings_v1";

const PRESETS = {
  portrait: {
    algorithm: "dot_gain_ed", localTone: 0.30, shadows: 0.18, sharpness: 0.45,
    gamma: 1.24, brightness: 1.0, contrast: 1.12, hysteresis: 0.20, autoLevels: true, invert: false,
  },
  landscape: {
    algorithm: "floyd", localTone: 0.42, shadows: 0.14, sharpness: 0.65,
    gamma: 1.18, brightness: 1.0, contrast: 1.20, hysteresis: 0.18, autoLevels: true, invert: false,
  },
  lineart: {
    algorithm: "threshold", localTone: 0.0, shadows: 0.0, sharpness: 0.85,
    gamma: 1.0, brightness: 1.0, contrast: 1.45, hysteresis: 0.0, autoLevels: true, invert: false,
  },
  highcontrast: {
    algorithm: "atkinson", localTone: 0.35, shadows: 0.10, sharpness: 0.70,
    gamma: 1.15, brightness: 1.02, contrast: 1.38, hysteresis: 0.16, autoLevels: true, invert: false,
  },
};

// --- Web Bluetooth Printer --------------------------------------------------

class Printer {
  constructor() {
    this.device = null;
    this.chars = {};
    this.credits = 0;
    this.chunk = 100;
    this.idx = 0;
    this.waiters = [];
    this.key = activeKey();
    this.errors = [];
    this.model = "";
    this.battery = null;
  }

  get connected() { return !!this.device?.gatt?.connected; }

  async connect() {
    this.device = await navigator.bluetooth.requestDevice({
      filters: [{ namePrefix: "Paperang" }],
      optionalServices: [BLE.service],
    });
    this.device.addEventListener("gattserverdisconnected", () => {
      log("Disconnected");
      updateUi();
    });
    const server = await this.device.gatt.connect();
    const svc = await server.getPrimaryService(BLE.service);
    for (const k of ["notify", "write", "flow"]) this.chars[k] = await svc.getCharacteristic(BLE[k]);

    this.credits = 0;
    this.chars.flow.addEventListener("characteristicvaluechanged", (e) => this.onFlow(new Uint8Array(e.target.value.buffer)));
    this.chars.notify.addEventListener("characteristicvaluechanged", (e) => this.onReply(new Uint8Array(e.target.value.buffer)));
    await this.chars.flow.startNotifications();
    await this.chars.notify.startNotifications();
    await sleep(300);
    if (this.credits === 0) this.credits = 4;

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
        if (this.chunk > 20) {
          log(`Write of ${part.length} B failed (${e.message}); falling back to 20 B chunks`);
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
      const w = {
        op: expectOp,
        resolve: (p) => { clearTimeout(timer); this.waiters = this.waiters.filter((x) => x !== w); resolve(p); },
      };
      const timer = setTimeout(() => { this.waiters = this.waiters.filter((x) => x !== w); resolve(null); }, timeoutMs);
      this.waiters.push(w);
      await this.write(packet);
    });
  }

  async info() {
    const bat = await this.request(makePacket(Op.GET_BATTERY, new Uint8Array([1]), this.key, this.idx++), Op.SENT_BATTERY);
    const model = await this.request(makePacket(Op.GET_MODEL, new Uint8Array([1]), this.key, this.idx++), Op.SENT_MODEL);
    this.battery = bat?.payload[0] ?? null;
    this.model = model ? new TextDecoder().decode(model.payload) : "Paperang P2";
    return { battery: this.battery, model: this.model };
  }

  async feed(lines = 120) {
    await this.request(makePacket(Op.FEED_LINE, u16le(lines), this.key, this.idx++), Op.FEED_LINE, 4000);
  }

  async print(raster, { density, feed }, onProgress) {
    this.errors = [];
    if (density != null) {
      await this.request(makePacket(Op.SET_DENSITY, new Uint8Array([density]), this.key, this.idx++), Op.SET_DENSITY, 1500);
    }
    const step = ROWS_PER_PACKET * BYTES_PER_ROW;
    for (let off = 0; off < raster.length; off += step) {
      await this.write(makePacket(Op.PRINT_DATA, raster.slice(off, off + step), this.key, this.idx++));
      onProgress?.(Math.min(1, (off + step) / raster.length));
      await sleep(10);
    }
    if (feed > 0) await this.feed(feed);
    await sleep(300);
    if (this.errors.length) throw new Error(`Printer rejected ${this.errors.length} packet(s) (code ${this.errors[0]})`);
  }

  disconnect() { if (this.connected) this.device.gatt.disconnect(); }
}

const printer = new Printer();

// --- App State --------------------------------------------------------------

let activeTab = "photo";
let viewMode = "sim"; // sim | bw | split
let splitPos = 0.5;
let rotation = 0; // 0, 90, 180, 270
let sourceBitmap = null;
let current = null; // { bits, preRgba, bwRgba, simRgba, w, h }

// --- Persistence (localStorage) ---------------------------------------------

const PERSIST_IDS = [
  "algorithm", "localTone", "shadows", "sharpness", "gamma", "brightness", "contrast",
  "hysteresis", "autolevels", "invert", "polaroid", "caption", "density", "feed",
  "txt-banner", "txt-size", "txt-align", "txt-bold", "txt-border",
];

function saveSettings() {
  try {
    const data = { viewMode, activeTab };
    for (const id of PERSIST_IDS) {
      const el = $(id);
      data[id] = el.type === "checkbox" ? el.checked : el.value;
    }
    localStorage.setItem(STORAGE_KEY, JSON.stringify(data));
  } catch { /* ignore storage quota/privacy errors */ }
}

function loadSettings() {
  try {
    const raw = localStorage.getItem(STORAGE_KEY);
    if (!raw) return;
    const data = JSON.parse(raw);
    for (const id of PERSIST_IDS) {
      if (!(id in data)) continue;
      const el = $(id);
      if (el.type === "checkbox") el.checked = !!data[id];
      else el.value = data[id];
    }
    if (["sim", "bw", "split"].includes(data.viewMode)) viewMode = data.viewMode;
    if (["photo", "text"].includes(data.activeTab)) activeTab = data.activeTab;
  } catch { /* ignore malformed saved settings */ }
}

// --- Rendering (Photo + Polaroid + Quick Text + Split Preview) --------------

function renderPhoto() {
  if (!sourceBitmap) return;
  const polaroid = $("polaroid").checked;
  const padSide = polaroid ? 24 : 0;
  const padTop = polaroid ? 24 : 0;
  const padBottom = polaroid ? 96 : 0;
  const innerW = WIDTH_PX - padSide * 2;

  const swapped = rotation === 90 || rotation === 270;
  const srcW = swapped ? sourceBitmap.height : sourceBitmap.width;
  const srcH = swapped ? sourceBitmap.width : sourceBitmap.height;
  const innerH = Math.max(1, Math.round(srcH * (innerW / srcW)));

  // Draw rotated source onto inner canvas
  const c = document.createElement("canvas");
  c.width = innerW;
  c.height = innerH;
  const ctx = c.getContext("2d", { willReadFrequently: true });
  ctx.fillStyle = "#fff";
  ctx.fillRect(0, 0, innerW, innerH);
  ctx.imageSmoothingQuality = "high";
  ctx.save();
  ctx.translate(innerW / 2, innerH / 2);
  ctx.rotate((rotation * Math.PI) / 180);
  if (swapped) ctx.drawImage(sourceBitmap, -innerH / 2, -innerW / 2, innerH, innerW);
  else ctx.drawImage(sourceBitmap, -innerW / 2, -innerH / 2, innerW, innerH);
  ctx.restore();

  const rgba = ctx.getImageData(0, 0, innerW, innerH).data;
  const gray = toGray(rgba, innerW, innerH, {
    brightness: +$("brightness").value,
    contrast: +$("contrast").value,
    gamma: +$("gamma").value,
    localTone: +$("localTone").value,
    shadows: +$("shadows").value,
    sharpness: +$("sharpness").value,
    hysteresis: +$("hysteresis").value,
    autoLevels: $("autolevels").checked,
    invert: $("invert").checked,
  });
  const innerBits = halftone(gray, innerW, innerH, $("algorithm").value);

  const totalW = WIDTH_PX;
  const totalH = padTop + innerH + padBottom;
  const bits = new Uint8Array(totalW * totalH);
  const preRgba = new Uint8ClampedArray(totalW * totalH * 4);
  preRgba.fill(255);

  // Copy inner photo into final frame
  for (let y = 0; y < innerH; y++) {
    const dy = y + padTop;
    for (let x = 0; x < innerW; x++) {
      const dx = x + padSide;
      bits[dy * totalW + dx] = innerBits[y * innerW + x];
      const v = Math.min(255, Math.max(0, (gray[y * innerW + x] * 255) | 0));
      const p = (dy * totalW + dx) * 4;
      preRgba[p] = v; preRgba[p + 1] = v; preRgba[p + 2] = v; preRgba[p + 3] = 255;
    }
  }

  // Draw Polaroid border & caption onto crisp 1-bit layer
  if (polaroid) {
    const fc = document.createElement("canvas");
    fc.width = totalW;
    fc.height = totalH;
    const fctx = fc.getContext("2d", { willReadFrequently: true });
    fctx.fillStyle = "#fff";
    fctx.fillRect(0, 0, totalW, totalH);
    fctx.strokeStyle = "#000";
    fctx.lineWidth = 3;
    fctx.strokeRect(2, 2, totalW - 4, totalH - 4);
    fctx.lineWidth = 2;
    fctx.strokeRect(padSide - 2, padTop - 2, innerW + 4, innerH + 4);

    const caption = $("caption").value.trim();
    if (caption) {
      fctx.fillStyle = "#000";
      fctx.font = "600 30px Georgia, serif";
      fctx.textAlign = "center";
      fctx.textBaseline = "middle";
      fctx.fillText(caption, totalW / 2, padTop + innerH + padBottom / 2, totalW - 48);
    }
    const fdata = fctx.getImageData(0, 0, totalW, totalH).data;
    for (let y = 0; y < totalH; y++) {
      for (let x = 0; x < totalW; x++) {
        const insidePhoto = x >= padSide && x < padSide + innerW && y >= padTop && y < padTop + innerH;
        if (!insidePhoto && fdata[(y * totalW + x) * 4] < 128) {
          bits[y * totalW + x] = 1;
          const p = (y * totalW + x) * 4;
          preRgba[p] = 0; preRgba[p + 1] = 0; preRgba[p + 2] = 0; preRgba[p + 3] = 255;
        }
      }
    }
  }

  finishRender(bits, preRgba, totalW, totalH);
}

function renderText() {
  const banner = $("txt-banner").value.trim();
  const body = $("txt-body").value || " ";
  const size = +$("txt-size").value;
  const bold = $("txt-bold").checked;
  const border = $("txt-border").checked;
  const align = $("txt-align").value;

  const pad = border ? 24 : 12;
  const maxW = WIDTH_PX - pad * 2;
  const font = `${bold ? "700" : "400"} ${size}px ui-monospace, monospace`;

  const tmp = document.createElement("canvas").getContext("2d");
  tmp.font = font;

  // Word-wrap each paragraph to fit 576px width
  const lines = [];
  for (const para of body.split("\n")) {
    if (!para) { lines.push(""); continue; }
    let line = "";
    for (const word of para.split(" ")) {
      const test = line ? `${line} ${word}` : word;
      if (tmp.measureText(test).width <= maxW) line = test;
      else { if (line) lines.push(line); line = word; }
    }
    if (line) lines.push(line);
  }

  const bannerH = banner ? 72 : 0;
  const lineH = Math.round(size * 1.38);
  const h = Math.max(90, bannerH + pad * 2 + lines.length * lineH);

  const c = document.createElement("canvas");
  c.width = WIDTH_PX;
  c.height = h;
  const ctx = c.getContext("2d", { willReadFrequently: true });
  ctx.fillStyle = "#fff";
  ctx.fillRect(0, 0, WIDTH_PX, h);

  if (border) {
    ctx.strokeStyle = "#000";
    ctx.lineWidth = 4;
    ctx.strokeRect(6, 6, WIDTH_PX - 12, h - 12);
  }

  let y = pad;
  if (banner) {
    ctx.fillStyle = "#000";
    ctx.fillRect(6, 6, WIDTH_PX - 12, bannerH);
    ctx.fillStyle = "#fff";
    ctx.font = `700 ${Math.min(44, size + 8)}px system-ui, sans-serif`;
    ctx.textAlign = "center";
    ctx.textBaseline = "middle";
    ctx.fillText(banner, WIDTH_PX / 2, 6 + bannerH / 2, WIDTH_PX - 36);
    y = 6 + bannerH + 16;
  }

  ctx.fillStyle = "#000";
  ctx.font = font;
  ctx.textBaseline = "top";
  ctx.textAlign = align;
  const tx = align === "center" ? WIDTH_PX / 2 : align === "right" ? WIDTH_PX - pad : pad;
  for (const line of lines) {
    ctx.fillText(line, tx, y, maxW);
    y += lineH;
  }

  const data = ctx.getImageData(0, 0, WIDTH_PX, h).data;
  const bits = new Uint8Array(WIDTH_PX * h);
  for (let i = 0; i < bits.length; i++) bits[i] = data[i * 4] < 160 ? 1 : 0;
  finishRender(bits, new Uint8ClampedArray(data), WIDTH_PX, h);
}

function finishRender(bits, preRgba, w, h) {
  const bwRgba = new Uint8ClampedArray(w * h * 4);
  for (let i = 0; i < bits.length; i++) {
    const v = bits[i] ? 18 : 250;
    const p = i * 4;
    bwRgba[p] = v; bwRgba[p + 1] = v; bwRgba[p + 2] = v; bwRgba[p + 3] = 255;
  }
  const simRgba = simulateThermalRgba(bits, w, h, { dotGain: 0.22, density: +$("density").value });
  current = { bits, preRgba, bwRgba, simRgba, w, h };
  drawPreview();
  const estSec = Math.max(2, Math.round(h / 45));
  $("meta").textContent =
    `${w} × ${h} px · ${(w / 300 * 25.4).toFixed(1)} × ${(h / 300 * 25.4).toFixed(1)} mm · ~${estSec}s print`;
  updateUi();
}

function drawPreview() {
  if (!current) return;
  const { w, h, preRgba, bwRgba, simRgba } = current;
  const canvas = $("preview");
  canvas.width = w;
  canvas.height = h;
  const ctx = canvas.getContext("2d");

  if (viewMode === "bw") {
    ctx.putImageData(new ImageData(bwRgba, w, h), 0, 0);
    return;
  }
  if (viewMode === "sim") {
    ctx.putImageData(new ImageData(simRgba, w, h), 0, 0);
    return;
  }

  // Split Compare: left = preprocessed grayscale, right = simulated thermal print
  const splitX = Math.round(w * splitPos);
  ctx.putImageData(new ImageData(simRgba, w, h), 0, 0);
  if (splitX > 0) {
    ctx.putImageData(new ImageData(preRgba, w, h), 0, 0, 0, 0, splitX, h);
  }
  ctx.strokeStyle = "#3b82f6";
  ctx.lineWidth = 4;
  ctx.beginPath();
  ctx.moveTo(splitX, 0);
  ctx.lineTo(splitX, h);
  ctx.stroke();

  // Corner labels
  ctx.font = "700 20px system-ui, sans-serif";
  ctx.fillStyle = "rgba(0,0,0,0.65)";
  ctx.fillRect(10, 10, 96, 30);
  ctx.fillRect(w - 110, 10, 100, 30);
  ctx.fillStyle = "#fff";
  ctx.textBaseline = "middle";
  ctx.textAlign = "left";
  ctx.fillText("Preproc", 18, 25);
  ctx.fillText("Thermal", w - 102, 25);
}

let renderTimer;
function scheduleRender() {
  saveSettings();
  updateLabels();
  clearTimeout(renderTimer);
  renderTimer = setTimeout(() => {
    if (activeTab === "photo") renderPhoto();
    else renderText();
  }, 60);
}

function updateLabels() {
  for (const id of ["localTone", "shadows", "sharpness", "gamma", "brightness", "contrast", "hysteresis"]) {
    $(`${id}-v`).textContent = (+$(id).value).toFixed(2);
  }
  $("density-v").textContent = `${$("density").value}%`;
  $("feed-v").textContent = `${$("feed").value}`;
  $("txt-size-v").textContent = `${$("txt-size").value}px`;
  $("caption").classList.toggle("hidden", !$("polaroid").checked);
  $("rotate-btn").textContent = rotation ? `↻ ${rotation}°` : "↻ 90°";
}

function updateUi() {
  updateLabels();
  $("connect").textContent = printer.connected ? "Disconnect" : "Connect";
  $("connect").classList.toggle("accent", !printer.connected);
  $("connect").classList.toggle("ghost", printer.connected);
  $("feed-btn").disabled = !printer.connected;
  $("print").disabled = !(printer.connected && current);
  $("empty-state").classList.toggle("hidden", activeTab === "text" || !!sourceBitmap);
  if (printer.connected) {
    const bat = printer.battery != null ? ` · ${printer.battery}%` : "";
    $("status").textContent = `● ${printer.model || "Paperang P2"}${bat}`;
    $("status").className = "ok";
  } else {
    $("status").textContent = "○ Not connected";
    $("status").className = "";
  }
}

function setTab(tab) {
  activeTab = tab;
  $("panel-photo").classList.toggle("hidden", tab !== "photo");
  $("drawer-tune").classList.toggle("hidden", tab !== "photo");
  $("panel-text").classList.toggle("hidden", tab !== "text");
  for (const b of $("tab-bar").querySelectorAll("button")) {
    b.classList.toggle("active", b.dataset.tab === tab);
  }
  saveSettings();
  if (tab === "text") renderText();
  else if (sourceBitmap) renderPhoto();
  updateUi();
}

function setView(mode) {
  viewMode = mode;
  for (const b of $("view-bar").querySelectorAll("button")) {
    b.classList.toggle("active", b.dataset.view === mode);
  }
  saveSettings();
  drawPreview();
}

function applyPreset(name) {
  const p = PRESETS[name];
  if (!p) return;
  $("algorithm").value = p.algorithm;
  $("localTone").value = p.localTone;
  $("shadows").value = p.shadows;
  $("sharpness").value = p.sharpness;
  $("gamma").value = p.gamma;
  $("brightness").value = p.brightness;
  $("contrast").value = p.contrast;
  $("hysteresis").value = p.hysteresis;
  $("autolevels").checked = p.autoLevels;
  $("invert").checked = p.invert;
  for (const b of $("presets").querySelectorAll("button")) {
    b.classList.toggle("active", b.dataset.preset === name);
  }
  scheduleRender();
}

async function decodeImage(blob) {
  if (typeof createImageBitmap === "function") {
    try {
      return await createImageBitmap(blob);
    } catch { /* fall back to <img> element */ }
  }
  const url = URL.createObjectURL(blob);
  try {
    return await new Promise((resolve, reject) => {
      const img = new Image();
      img.onload = () => resolve(img);
      img.onerror = () => reject(new Error("Unsupported image format"));
      img.src = url;
    });
  } finally {
    URL.revokeObjectURL(url);
  }
}

async function loadImageBlob(blob, label = "photo") {
  try {
    $("meta").textContent = `Loading ${label}...`;
    sourceBitmap = await decodeImage(blob);
    rotation = 0;
    setTab("photo");
    renderPhoto();
    log(`Loaded ${label} (${sourceBitmap.width}×${sourceBitmap.height})`);
  } catch (e) {
    $("meta").textContent = `Could not load image: ${e.message}`;
    log(`Image load failed: ${e.message}`);
  }
}

// --- Split Compare Pointer Drag (Touch + Mouse) -----------------------------

let draggingSplit = false;
function updateSplitFromPointer(e) {
  const rect = $("preview").getBoundingClientRect();
  if (rect.width <= 0) return;
  splitPos = Math.min(0.96, Math.max(0.04, (e.clientX - rect.left) / rect.width));
  drawPreview();
}
$("canvas-wrap").addEventListener("pointerdown", (e) => {
  if (viewMode !== "split" || !current) return;
  draggingSplit = true;
  $("canvas-wrap").setPointerCapture(e.pointerId);
  updateSplitFromPointer(e);
});
$("canvas-wrap").addEventListener("pointermove", (e) => {
  if (draggingSplit) updateSplitFromPointer(e);
});
$("canvas-wrap").addEventListener("pointerup", () => { draggingSplit = false; });
$("canvas-wrap").addEventListener("pointercancel", () => { draggingSplit = false; });

// --- Event Wiring -----------------------------------------------------------

$("tab-bar").addEventListener("click", (e) => {
  if (e.target.dataset.tab) setTab(e.target.dataset.tab);
});

$("view-bar").addEventListener("click", (e) => {
  if (e.target.dataset.view) setView(e.target.dataset.view);
});

$("presets").addEventListener("click", (e) => {
  if (e.target.dataset.preset) applyPreset(e.target.dataset.preset);
});

$("file").addEventListener("change", async (e) => {
  const f = e.target.files?.[0];
  if (f) await loadImageBlob(f, f.name);
  e.target.value = "";
});

$("rotate-btn").onclick = () => {
  rotation = (rotation + 90) % 360;
  updateLabels();
  if (sourceBitmap) renderPhoto();
};

for (const id of [
  "algorithm", "localTone", "shadows", "sharpness", "gamma", "brightness", "contrast",
  "hysteresis", "autolevels", "invert", "polaroid", "caption", "density",
  "txt-banner", "txt-body", "txt-size", "txt-align", "txt-bold", "txt-border",
]) {
  $(id).addEventListener("input", scheduleRender);
}
$("feed").addEventListener("input", () => { saveSettings(); updateLabels(); });

$("connect").onclick = async () => {
  try {
    if (printer.connected) { printer.disconnect(); return; }
    $("connect").disabled = true;
    await printer.connect();
    const info = await printer.info();
    log(`Connected: ${info.model}, battery ${info.battery}%`);
  } catch (e) {
    log(`Connect failed: ${e.message}`);
  } finally {
    $("connect").disabled = false;
    updateUi();
  }
};

$("feed-btn").onclick = async () => {
  if (!printer.connected) return;
  $("feed-btn").disabled = true;
  try {
    await printer.feed(120);
    log("Fed 120 lines");
  } catch (e) {
    log(`Feed failed: ${e.message}`);
  } finally {
    updateUi();
  }
};

$("print").onclick = async () => {
  if (!current || !printer.connected) return;
  $("print").disabled = true;
  $("print").textContent = "Printing...";
  $("progress").classList.remove("idle");
  try {
    const raster = packRaster(current.bits, current.w, current.h);
    await printer.print(
      raster,
      { density: +$("density").value, feed: +$("feed").value },
      (p) => { $("progress").value = p; },
    );
    log(`Printed ${current.w}×${current.h}`);
  } catch (e) {
    log(`Print failed: ${e.message}`);
    $("drawer-printer").open = true;
  } finally {
    $("progress").value = 0;
    $("progress").classList.add("idle");
    $("print").textContent = "Print";
    updateUi();
  }
};

// --- PWA Service Worker & Android Share Target Intake -----------------------

async function handleSharedContent() {
  const params = new URLSearchParams(location.search);
  const shared = params.get("shared");
  if (!shared || !("caches" in window)) return;
  history.replaceState({}, "", "./");
  try {
    const cache = await caches.open("paperang-share-v1");
    if (shared === "image") {
      const res = await cache.match("./_shared_image");
      if (res) {
        const blob = await res.blob();
        await cache.delete("./_shared_image");
        await loadImageBlob(blob, "shared photo");
      }
    } else if (shared === "text") {
      const res = await cache.match("./_shared_text");
      if (res) {
        const txt = await res.text();
        await cache.delete("./_shared_text");
        $("txt-body").value = txt;
        setTab("text");
        log("Loaded shared text");
      }
    }
  } catch (e) {
    log(`Share load failed: ${e.message}`);
  }
}

if ("serviceWorker" in navigator) {
  navigator.serviceWorker.register("./sw.js").catch((e) => log(`SW: ${e.message}`));
}

if (!navigator.bluetooth) {
  log("Web Bluetooth unavailable — open in Chrome on Android (or Bluefy on iOS).");
  $("connect").disabled = true;
}

// Init
loadSettings();
setView(viewMode);
setTab(activeTab);
updateUi();
handleSharedContent();
log(`Ready (${APP_VERSION})`);
