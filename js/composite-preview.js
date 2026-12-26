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
    tolerance.hidden = mode.value !== "green";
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
      const result = ctx.getImageData(0, 0, canvas.width, canvas.height);
      const pixels = sourcePixels.data;
      const threshold = 205 - Number(strength.value);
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
  controls.append(mode, tolerance, save, close);
  dialog.append(el("h3", null, "Composite frame · " + cutTimecode(time)), replacement, controls, note, canvas);
  document.body.append(dialog);
  dialog.showModal();
  draw();
  const ref = shot.referenceImages?.find(ref => ref.url);
  if (ref) loadPlate(ref.url, false);
  else note.textContent = "Choose a replacement image or video.";
}
