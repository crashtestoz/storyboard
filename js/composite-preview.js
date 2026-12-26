"use strict";

// Assembly uses a 24 fps timeline. The last pair is frames, zero-based.
// Browsers cut times to microseconds and files store lengths in milliseconds, so
// a time up to 0.05 of a frame (2 ms) short of a frame counts as that frame.
function cutFrame(seconds) {
  return Math.max(0, Math.floor(seconds * 24 + 0.05));
}

function cutTimecode(seconds) {
  if (!Number.isFinite(seconds)) return "—";
  const frames = cutFrame(seconds);
  return [Math.floor(frames / 86400), Math.floor(frames / 1440) % 60,
    Math.floor(frames / 24) % 60, frames % 24].map(n => String(n).padStart(2, "0")).join(":");
}

// The same key as server/green_key.py, which the final cut uses. Change them together.
const GREEN_TOLERANCE = 125, GREEN_TOLERANCE_MAX = 189;
function greenToleranceInput(value) {
  const label = el("label", null, "Green tolerance ");
  const input = el("input"), shown = el("output");
  input.type = "range";
  input.min = "0"; input.max = String(GREEN_TOLERANCE_MAX);
  input.value = String(value ?? GREEN_TOLERANCE);
  shown.textContent = input.value;
  input.addEventListener("input", () => { shown.textContent = input.value; });
  label.append(input, shown);
  return {label, input};
}

// Floating picture-in-picture box: the same settings and rules as
// server/floating_pip.py, which the final cut uses. Change them together.
const PIP_OPTIONS = {       // name: [default, lowest, highest, label]
  size: [36, 10, 80, "Size "], corners: [8, 0, 50, "Rounded corners "], gap: [5, 0, 20, "Gap to edges "],
  border: [4, 0, 20, "Border "], shadow: [80, 0, 100, "Shadow "],
};
function floatingBoxInputs(saved) {
  const label = el("label", null), on = el("input");
  on.type = "checkbox";
  on.checked = !!saved;
  label.append(on, " Floating picture-in-picture box");
  const sliders = el("div", "pip-settings"), inputs = {};
  for (const [name, [start, low, high, text]] of Object.entries(PIP_OPTIONS)) {
    const row = el("label", null, text), input = el("input"), shown = el("output");
    input.type = "range";
    input.min = String(low); input.max = String(high);
    input.value = String(saved?.[name] ?? start);
    shown.textContent = input.value;
    input.addEventListener("input", () => { shown.textContent = input.value; });
    row.append(input, shown);
    sliders.append(row);
    inputs[name] = input;
  }
  const value = () => on.checked
    ? Object.fromEntries(Object.entries(inputs).map(([name, input]) => [name, Number(input.value)])) : null;
  return {label, sliders, on, inputs, value};
}

function pipBox(pixels, width, height, threshold) {
  const rows = new Array(height).fill(0), cols = new Array(width).fill(0);
  const kept = new Uint8Array(width * height);
  let total = 0;
  for (let i = 0, p = 0; p < kept.length; i += 4, p++) {
    const excess = pixels[i+1] - Math.max(pixels[i], pixels[i+2]);
    if ((threshold - excess) / 16 < 0.5) continue;
    kept[p] = 1; total++;
    rows[Math.floor(p / width)]++; cols[p % width]++;
  }
  const span = counts => {
    const half = counts.reduce((a, b) => Math.max(a, b), 0) / 2;
    return [counts.findIndex(n => n >= half), counts.findLastIndex(n => n >= half) + 1];
  };
  if (!total) return null;
  let [left, right] = span(cols), [top, bottom] = span(rows);
  const area = (right - left) * (bottom - top), frame = width * height;
  if ((right - left) * 10 < width || (bottom - top) * 10 < height || area > 0.8 * frame) return null;
  let inside = 0;
  for (let y = top; y < bottom; y++) for (let x = left; x < right; x++) inside += kept[y * width + x];
  if (inside < 0.97 * area || total - inside > 0.03 * (frame - area)) return null;
  // Drop the blurred line where the box meets the green.
  const trim = Math.max(1, Math.round(height * 0.004));
  if (left > 1) left += trim;
  if (top > 1) top += trim;
  if (right < width - 1) right -= trim;
  if (bottom < height - 1) bottom -= trim;
  return {x: left, y: top, w: right - left, h: bottom - top};
}

function drawFloatingBox(ctx, source, box, pip, width, height) {
  const even = n => Math.max(2, 2 * Math.round(n / 2));
  const gap = height * pip.gap / 100;
  const zoom = Math.min(width * pip.size / 100 / box.w, (width - 2 * gap) / box.w, (height - 2 * gap) / box.h);
  const w = even(box.w * zoom), h = even(box.h * zoom);
  const x = 2 * Math.round((box.x + box.w / 2 > width / 2 ? width - w - gap : gap) / 2);
  const y = 2 * Math.round((box.y + box.h / 2 > height / 2 ? height - h - gap : gap) / 2);
  const radius = Math.min(w, h) * pip.corners / 100, border = height * pip.border / 1080;
  const shape = (grow, r) => {
    ctx.beginPath();
    ctx.roundRect(x - grow, y - grow, w + 2 * grow, h + 2 * grow, r);
  };
  ctx.save();
  ctx.shadowColor = `rgba(0,0,0,${pip.shadow / 100})`;
  ctx.shadowBlur = height * 0.045;
  ctx.shadowOffsetY = height * 0.015;
  ctx.fillStyle = "#c9d3e6";
  shape(border, radius ? radius + border : 0);
  ctx.fill();
  ctx.restore();
  ctx.save();
  shape(0, radius);
  ctx.clip();
  ctx.drawImage(source, box.x, box.y, box.w, box.h, x, y, w, h);
  ctx.restore();
}

// The same fit as server/overlay_fit.py: the whole overlay, centred, on black.
const OVERLAY_SNAP = 0.02;
function drawFitted(ctx, plate, width, height) {
  const w = plate.videoWidth || plate.naturalWidth, h = plate.videoHeight || plate.naturalHeight;
  const near = Math.abs(w * height / (h * width) - 1) < OVERLAY_SNAP;
  const zoom = Math[near ? "max" : "min"](width / w, height / h);
  ctx.fillStyle = "black";
  ctx.fillRect(0, 0, width, height);
  ctx.drawImage(plate, (width - w * zoom) / 2, (height - h * zoom) / 2, w * zoom, h * zoom);
}

const playerClocks = new WeakMap();
function playbackTimecode(video, label) {
  if (playerClocks.has(video)) return playerClocks.get(video);
  const clock = el("div", "final-meta playback-timecode");
  const paint = () => {
    const text = label + "   " + cutTimecode(video.currentTime) + " / " + cutTimecode(video.duration) + "   ·   24 fps";
    if (clock.textContent !== text) clock.textContent = text;
  };
  let tick;
  const refresh = () => {
    cancelAnimationFrame(tick);
    paint();
    if (!video.paused && !video.ended && video.isConnected) tick = requestAnimationFrame(refresh);
  };
  for (const event of ["playing", "pause", "seeked", "timeupdate", "loadedmetadata", "durationchange"]) {
    video.addEventListener(event, refresh);
  }
  paint();
  playerClocks.set(video, clock);
  return clock;
}

function cutTimingSheet(slug) {
  const details = el("details", "cut-timing");
  const body = el("div");
  details.append(el("summary", null, "Current cut timing sheet"), body);
  details.ontoggle = async () => {
    if (!details.open) return;
    body.textContent = "Reading saved cut…";
    try {
      const data = await req("GET", "/api/boards/" + encodeURIComponent(slug) + "/cut-timing");
      const table = el("table");
      const header = table.insertRow();
      for (const text of ["Scene", "Start", "End", "Duration"]) header.appendChild(el("th", null, text));
      for (const scene of data.scenes) {
        const row = table.insertRow();
        row.insertCell().textContent = scene.label;
        if (scene.start == null) {
          const missing = row.insertCell();
          missing.colSpan = 3;
          missing.textContent = "Unrendered · omitted from cut";
        } else {
          for (const key of ["start", "end", "duration"]) row.insertCell().textContent = cutTimecode(scene[key]);
        }
      }
      body.replaceChildren(table, el("div", "final-meta", "Total " + cutTimecode(data.duration) + " · 24 fps · end times exclusive"));
    } catch (err) { body.textContent = err.message; }
  };
  return details;
}

function previewCompositeFrame(player, shot) {
  if (player.readyState < 2) return toast("Wait for the clip to load.", "warn");
  player.pause();
  const time = player.currentTime;
  const source = document.createElement("canvas");
  source.width = player.videoWidth;
  source.height = player.videoHeight;
  source.getContext("2d").drawImage(player, 0, 0);
  const dialog = el("dialog", "composite-preview");
  const mode = el("select");
  mode.add(new Option("Replace green pixels", "green"));
  mode.add(new Option("Keep a rectangular inset", "inset"));
  const file = el("input");
  file.type = "file";
  file.accept = "image/*,video/*";
  const {label: tolerance, input: strength} =
    greenToleranceInput(state.board?.assembly?.globalOverlay?.tolerance);
  const floating = floatingBoxInputs(state.board?.assembly?.globalOverlay?.pip);
  const note = el("p", "field-note");
  const canvas = el("canvas");
  canvas.width = source.width; canvas.height = source.height;
  const ctx = canvas.getContext("2d");
  let inset, anchor, plate, objectUrl, generation = 0;
  const save = el("button", "btn btn-sm", "Save preview PNG");
  const close = el("button", "btn btn-sm", "Close");
  close.onclick = () => dialog.close();
  dialog.onclose = () => {
    generation++;
    if (objectUrl) URL.revokeObjectURL(objectUrl);
    dialog.remove();
  };
  const sourcePixels = source.getContext("2d").getImageData(0, 0, source.width, source.height);
  function draw() {
    tolerance.hidden = floating.label.hidden = mode.value !== "green";
    floating.sliders.hidden = mode.value !== "green" || !floating.on.checked;
    save.disabled = !plate || (mode.value === "inset" && !inset);
    ctx.drawImage(source, 0, 0);
    if (!plate) return;
    note.textContent = mode.value === "green" ? "Adjust tolerance to replace green pixels." :
      "Drag across the original frame to select the inset to keep.";
    if (mode.value === "inset" && !inset) return;
    drawFitted(ctx, plate, canvas.width, canvas.height);
    if (mode.value === "inset") {
      const {x,y,w,h} = inset;
      ctx.drawImage(source, x,y,w,h, x,y,w,h);
    } else {
      const pixels = sourcePixels.data;
      const threshold = 205 - Number(strength.value);
      const pip = floating.value();
      const box = pip && pipBox(pixels, canvas.width, canvas.height, threshold);
      if (box) return drawFloatingBox(ctx, source, box, pip, canvas.width, canvas.height);
      if (pip) note.textContent = "No box on green found in this frame, so only the green is replaced.";
      const result = ctx.getImageData(0, 0, canvas.width, canvas.height);
      for (let i = 0; i < pixels.length; i += 4) {
        const excess = pixels[i+1] - Math.max(pixels[i], pixels[i+2]);
        const opacity = Math.min(1, Math.max(0, (threshold - excess) / 16));
        for (let c = 0; c < 3; c++) result.data[i+c] += (pixels[i+c] - result.data[i+c]) * opacity;
      }
      ctx.putImageData(result, 0, 0);
    }
  }
  function point(e) {
    const r = canvas.getBoundingClientRect();
    return [Math.round(Math.max(0, Math.min(1, (e.clientX-r.left)/r.width))*canvas.width),
      Math.round(Math.max(0, Math.min(1, (e.clientY-r.top)/r.height))*canvas.height)];
  }
  canvas.onpointerdown = e => {
    if (mode.value !== "inset" || !plate) return;
    anchor = point(e);
    canvas.setPointerCapture(e.pointerId);
    ctx.drawImage(source, 0, 0);
  };
  canvas.onpointerup = e => {
    if (!anchor) return;
    const [x,y] = point(e);
    const w = Math.abs(x-anchor[0]), h = Math.abs(y-anchor[1]);
    if (w && h) inset = {x:Math.min(x,anchor[0]), y:Math.min(y,anchor[1]), w,h};
    anchor = null;
    draw();
  };
  canvas.onpointercancel = () => { anchor = null; draw(); };
  canvas.onpointermove = e => {
    if (!anchor) return;
    const [x,y] = point(e);
    ctx.drawImage(source, 0, 0);
    ctx.strokeStyle = "white"; ctx.lineWidth = 2;
    ctx.strokeRect(anchor[0],anchor[1],x-anchor[0],y-anchor[1]);
  };
  async function loadPlate(url, isVideo) {
    const current = ++generation;
    plate = null;
    draw();
    note.textContent = "Loading replacement frame…";
    const media = document.createElement(isVideo ? "video" : "img");
    try {
      if (isVideo) {
        media.muted = true;
        await new Promise((resolve,reject) => {
          media.onloadeddata = resolve; media.onerror = reject; media.src = url;
        });
        // Whole frames, like server/composite_preview.py. Seek to the middle of the
        // frame, so rounding in the browser cannot land on the one before.
        const length = Math.max(1, Math.round(media.duration * 24));
        const ahead = Math.max(0, cutFrame(time) - Math.round((Number(shot.trimIn) || 0) * 24)) % length;
        const offset = (ahead + 0.5) / 24;
        if (ahead > 0) await new Promise((resolve,reject) => {
          media.onseeked = resolve; media.onerror = reject; media.currentTime = offset;
        });
      } else {
        media.src = url;
        await media.decode();
      }
      if (current !== generation) return;
      plate = media;
      draw();
    } catch {
      if (current === generation) note.textContent = "Could not read the replacement. Choose another image or video.";
    }
  }
  file.onchange = () => {
    const selected = file.files[0];
    if (!selected) return;
    if (objectUrl) URL.revokeObjectURL(objectUrl);
    objectUrl = URL.createObjectURL(selected);
    loadPlate(objectUrl, selected.type.startsWith("video/"));
  };
  mode.onchange = draw;
  strength.oninput = draw;
  floating.on.onchange = draw;
  for (const input of Object.values(floating.inputs)) input.oninput = draw;
  save.onclick = () => canvas.toBlob(blob => {
    if (!blob) return;
    const link = document.createElement("a");
    link.href = URL.createObjectURL(blob);
    link.download = shot.id + "-frame-" + cutTimecode(time).replaceAll(":", "-") + ".png";
    link.click();
    setTimeout(() => URL.revokeObjectURL(link.href), 30000);
  });
  const replacement = el("label", null, "Replacement image or video ");
  replacement.append(file);
  mode.setAttribute("aria-label", "Composite mode");
  const controls = el("div", "preview-actions");
  controls.append(mode, tolerance, floating.label, save, close);
  dialog.append(el("h3", null, "Composite frame · " + cutTimecode(time)), replacement, controls, floating.sliders, note, canvas);
  document.body.append(dialog);
  dialog.showModal();
  draw();
  const ref = shot.referenceImages?.find(ref => ref.url);
  if (ref) loadPlate(ref.url, false);
  else note.textContent = "Choose a replacement image or video.";
}
