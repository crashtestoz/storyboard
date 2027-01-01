/* ==========================================================================
   Storyboard — front end.
   --------------------------------------------------------------------------
   Talks to the server in server/. Board edits are saved back with a short
   debounce; while a render is running the queue is polled once a second and
   the server's view of a shot wins over the local one, since it is the thing
   actually watching the process.

   Frame-count rules and available model capabilities come from /api/info.
   Automatic H3 routing uses ordered references by default. Native h3.c
   frames and text-only shots use FL2VA.
   ========================================================================== */

"use strict";

const state = {
  alphabeticalBoards: false,
  slug: null,
  board: null,
  boards: [],
  info: null,
  models: [],
  tts: [],
  selectedId: null,
  status: null,       // last /api/status payload
  // The server's account of which renders no longer match the board:
  // {shots: {id: why}, final: why}. Kept beside the board rather than in it,
  // because the board object is round-tripped straight back on the next save
  // and anything added here would be persisted as if the user had written it.
  stale: { shots: {}, final: "" },
  poll: null,
  tab: "prompt",          // which editor tab is open; survives a re-render
  // The last speech run per shot, by shot id. Held for the session so the
  // log window fills the instant a take finishes, before anything is re-read
  // from disk.
  speechLog: {},
  saveTimer: null,
  pendingSaves: new Set(),
  finishedSeen: new Set(),  // renders whose result the page has taken over
  finishedLooks: new Map(), // how often it has looked for each of them
  deletingBoard: false,
  // Set when we start a batch, cleared when its end has been reported. A
  // whole-board run with nothing to render still has work to do — it
  // assembles the cut — and can finish between two polls, so "was busy last
  // tick" is not enough to notice it ended.
  awaitingBatch: false,
  dirty: false,
  toast: null,
  // While a batch render is in flight, the Output panel follows whichever
  // shot the orchestrator is actually rendering — this is what makes the big
  // preview (and its stage tiles/log) advance scene to scene on its own
  // instead of sitting on whatever was selected when "Render all" was
  // clicked. Cleared the moment someone clicks a different shot themselves,
  // so inspecting an earlier shot mid-batch does not get yanked away.
  followRender: true,
  // Set when the selection moves by itself (page load, or following a render):
  // the next strip paint scrolls the timeline to the selected card. Never set
  // by a click, and never on an ordinary repaint, so hand-scrolling the strip
  // is left alone.
  scrollStripToSelected: false,
  // A render may be preceded by several sequential speech-engine calls.
  dialoguePreparing: false,
  // Browser-session conversations, separated by board. Proposed edits remain
  // attached to a turn until the user explicitly applies them.
  chats: {},
  chatBusy: false,
  bladeOpen: false,
};

/* Mirrors RERUNNABLE in server/orchestrator.py: the statuses a whole-board
   run picks up. Kept here only to say in advance what that run will do — the
   server decides, and a shot whose inputs have changed is picked up too. */
const RERUNNABLE = ["draft", "failed", "blocked", "review", "interrupted"];

const STATUS_LABELS = {
  draft: "Draft",
  queued: "Queued",
  running: "Running",
  done: "Done",
  failed: "Failed",
  blocked: "Blocked",
  review: "Needs review",
  interrupted: "Interrupted",
};

/* --- helpers ------------------------------------------------------------- */

const $ = (s) => document.querySelector(s);
const el = (tag, cls, text) => {
  const n = document.createElement(tag);
  if (cls) n.className = cls;
  if (text != null) n.textContent = text;
  return n;
};
// Render outputs carry a `?t=<mtime>` cache-buster after render (see
// orchestrator._as_url) so a fresh clip is never mistaken for the take it
// overwrote. Match the extension before that query string, not the end of
// the whole URL.
const hasExt = (url, exts) => new RegExp(`\\.(${exts})(\\?|$)`, "i").test(url);
const shots = () => (state.board && state.board.shots) || [];
const shotById = (id) => shots().find((s) => s.id === id);
const shotIndex = (id) => shots().findIndex((s) => s.id === id);
const selectedShot = () => shotById(state.selectedId);
// A chained Start frame names its source shot by id, and may skip shots
// (shot 3 picking up from shot 1 across a cutaway). The "shot N" wording is
// worked out from where the source sits now; a stored label goes stale the
// moment shots are reordered.
const chainRef = (from) => ({ kind: "chain", from, label: `last frame of shot ${shotIndex(from) + 1}` });
const chainLabel = (ref) => {
  const n = shotIndex(ref.from);
  return n < 0 ? "source shot was deleted" : `last frame of shot ${n + 1}`;
};
// Why a shot's chain cannot render where it sits (the server refuses missing
// and forward links outright), or null when it is fine.
function chainProblem(shot, i, list = shots()) {
  const ref = shot && shot.startRef;
  if (!ref || ref.kind !== "chain") return null;
  const src = list.findIndex((s) => s.id === ref.from);
  if (src < 0) return "Its chain source was deleted — pick another source or clear the chain.";
  if (src >= i) return `It chains from shot ${src + 1}, which now comes after it — move it back or pick another source.`;
  return null;
}
const modelCap = (id) => state.models.find((m) => m.id === id) || null;
// Logical H3 model. h3.c selects its actual transformer from the inputs.
const STORYBOARD_MODEL = "ref2va";
// Mirrors server/backends/vpipe_backend.py's _effective_video_model: an
// explicitly chosen engine (per-shot, else the project's "Video engine"
// setting) short-circuits automatic H3 routing. krea2-still, wan-i2v and
// ltx-2.5 are such engines — none has a reference-list mode to fall back to
// the way Ref2VA is H3's fallback, so none is ever inferred automatically,
// only requested.
function effectiveShotModel(raw) {
  const defaults = state.board && state.board.defaults;
  const requested = (raw && raw.model) || (defaults && defaults.model) || STORYBOARD_MODEL;
  if (requested === "krea2-still" || requested === "wan-i2v" || requested === "ltx-2.5") return requested;
  return STORYBOARD_MODEL;
}

/* Steps the next render of this scene uses: LTX-2.5 distilled always runs 8
   (store.effective_steps on the server). */
function sceneSteps(raw) {
  return effectiveShotModel(raw) === "ltx-2.5" ? 8 : raw.steps;
}

/* True when this shot's dialogue is spoken directly in the render, in the
   speaking character's own cloned voice (Ref2VA, with that character's own
   voice clip sent in as a reference — see server/backends/vpipe_backend.py's
   _clones_voice). Mirrors that same rule so the UI and the render agree on
   which shots need a separate TTS dub and which don't. */
function shotClonesVoice(raw) {
  if (effectiveShotModel(raw) !== STORYBOARD_MODEL) return false;
  if (raw.dialogueSource === "recording") return false;
  const cast = (state.board.characters || []).filter((c) =>
    (raw.characterIds || []).includes(c.id)
  );
  const inferred = cast.find((c) => c.voice && c.voice.path) || cast[0] || null;
  const speaker = cast.find((c) => c.id === raw.speakerId) || inferred;
  return !!(speaker && speaker.voice && speaker.voice.path);
}

/* A written line has two possible render paths. Keep this explanation in one
   place so the Dialogue panel, render buttons and failed-shot diagnostic all
   describe the same prerequisite instead of making the user discover it by
   spending a render attempt. */
function dialogueReadiness(raw) {
  if (!raw || !(raw.dialogue || "").trim()) return null;

  const source = raw.dialogueSource || "auto";
  const cast = (state.board.characters || []).filter((c) =>
    (raw.characterIds || []).includes(c.id)
  );
  const inferred = cast.find((c) => c.voice && c.voice.path) || cast[0] || null;
  const speaker = cast.find((c) => c.id === raw.speakerId) || inferred;
  const hasVoice = !!(speaker && speaker.voice && speaker.voice.path);
  const engine = state.tts.find((e) => e.id === (state.board.defaults.tts || "none"));

  if (source === "recording") {
    if (raw.dialogueAudioUrl &&
        ((raw.dialogueSpokenText || "").trim() !== raw.dialogue.trim() ||
         (raw.dialogueSpokenStyle || "").trim() !== (raw.dialogueStyle || "").trim())) {
      return {
        code: "dialogue-recording-stale",
        title: "Dialogue recording is out of date",
        body: "This shot uses a separate dialogue recording, but the line or voice direction changed after the take was generated.",
        action: "Rendering will create a fresh take automatically; use Generate in the Dialogue panel only if you want to preview it first.",
      };
    }
    if (!raw.dialogueAudioUrl) {
      const engineLine = !engine || engine.id === "none"
        ? "No speech engine is selected."
        : !engine.healthy
        ? `${engine.label} is unavailable${engine.message ? `: ${engine.message}` : "."}`
        : `${engine.label} is selected and ready.`;
      return {
        code: "dialogue-recording-missing",
        title: "Dialogue recording required before rendering",
        body: `“Use Dialogue-window recording” is selected, but this line has no generated audio take. ${engineLine}`,
        action: engine && engine.healthy
          ? "Rendering will create the take automatically; use Generate in the Dialogue panel if you want to preview it first."
          : "Choose a healthy Speech engine in Settings, then press Generate in the Dialogue panel.",
      };
    }
    return null;
  }

  if (source === "native") {
    if (effectiveShotModel(raw) !== "ref2va") {
      return {
        code: "native-dialogue-no-audio-engine",
        title: "This video engine cannot speak dialogue",
        body: "The project's video engine generates silent video only — MiniMax H3 Ref2VA is required for native H3 speech.",
        action: "Switch Dialogue source to a separate recording, or change the project's video engine to Automatic (MiniMax H3) in Settings.",
        blocking: true,
      };
    }
    if (!speaker) {
      return {
        code: "native-dialogue-no-speaker",
        title: "No cast speaker assigned",
        body: "This line has no assigned character, so MiniMax H3 will choose a voice that fits the scene rather than cloning a specific one.",
        action: "Add a character in Cast and assign them to this shot if you want a specific cloned voice.",
        blocking: false,
      };
    }
    if (!hasVoice) {
      return {
        code: "native-dialogue-no-voice",
        title: `${speaker.name || "The assigned character"} has no reference voice`,
        body: "MiniMax H3 will still speak the line aloud, in a voice that fits the character and scene, rather than cloning one.",
        action: "Attach a reference voice to the cast member if you want a specific cloned voice.",
        blocking: false,
      };
    }
    return null;
  }

  // “auto” is kept for older boards. It can only produce speech reliably when
  // one of the two explicit paths is already prepared; otherwise H3 is told to
  // keep the soundtrack ambient and the written line will not be spoken.
  if (!hasVoice && !raw.dialogueAudioUrl) {
    return {
      code: "dialogue-source-ambiguous",
      title: "Choose how this dialogue should be generated",
      body: "This legacy dialogue setting has neither a prepared recording nor a cast voice reference for H3 native speech.",
      action: "Select Dialogue-window recording and generate a take, or select H3 native speech and add a cast reference voice.",
    };
  }
  return null;
}

/* Words in a shot prompt that describe how someone speaks. Delivery belongs
   in the Dialogue tab's voice direction (it is what H3 is told decides it);
   these in the action text compete with it, and once outvoted it. */
const PROMPT_VOICE_WORDS = /\b(?:whisper(?:s|ed|ing)?|murmur(?:s|ed|ing)?|mutter(?:s|ed|ing)?|mumbl(?:es|ed|ing)|shout(?:s|ed|ing)?|scream(?:s|ed|ing)?|yell(?:s|ed|ing)?|shriek(?:s|ed|ing)?|sob(?:s|bed|bing)?|stammer(?:s|ed|ing)?|growl(?:s|ed|ing)?|bark(?:s|ed|ing)? (?:out|at)|cries out|cried out|(?:speaks|says|asks|answers|replies|calls|talks|pleads|begs)\s+\w+ly)\b/gi;

// The words found, with a speech verb's adverb reported as the phrase
// ("speaks urgently"), so the note quotes what is actually in the prompt.
function promptVoiceWords(raw) {
  const found = ((raw && raw.prompt) || "").match(PROMPT_VOICE_WORDS) || [];
  return [...new Set(found.map((w) => w.toLowerCase().replace(/\s+/g, " ")))];
}

function dialogueGuide(host, raw) {
  if (!host) return;
  dialogueReadinessNote(host, raw);
  const voiceWords = (raw.dialogue || "").trim() ? promptVoiceWords(raw) : [];
  if (voiceWords.length) {
    const note = el("div", "field-note dialogue-voice-words");
    note.append(
      el("strong", null, `Voice words in the shot prompt: ${voiceWords.map((w) => `“${w}”`).join(", ")}. `),
      el("span", null, "How the line sounds is set by the Voice direction here. The prompt's words " +
        "still shape the action (face and mouth), so keep them in agreement with it or take them out.")
    );
    host.appendChild(note);
  }
}

function dialogueReadinessNote(host, raw) {
  host.innerHTML = "";
  host.className = "dialogue-guide";
  const issue = dialogueReadiness(raw);
  if (!issue) {
    if ((raw.dialogue || "").trim()) {
      const source = raw.dialogueSource || "auto";
      host.className = "dialogue-guide field-note";
      host.textContent = source === "native"
        ? (shotClonesVoice(raw)
          ? "✓ H3 native speech is ready; the cast reference voice will be sent to Ref2VA."
          : "✓ H3 native speech is ready; H3 will choose a voice that fits the character and scene.")
        : raw.dialogueAudioUrl
        ? "✓ Dialogue take is ready; the generated voice will be mixed after video generation."
        : "";
    }
    return;
  }
  host.className = issue.blocking === false ? "dialogue-guide field-note" : "dialogue-guide inline-warn";
  host.appendChild(el("strong", null, `${issue.blocking === false ? "ℹ " : ""}${issue.title}. `));
  host.appendChild(el("span", null, `${issue.body} ${issue.action}`));
}

function renderDialogueBlockers() {
  return shots()
    .map((raw) => ({ raw, issue: dialogueReadiness(raw) }))
    .filter((entry) => entry.issue && entry.issue.blocking !== false);
}

function canAutoPrepareDialogue(raw) {
  if (!raw || (raw.dialogueSource || "auto") !== "recording") return false;
  const engine = state.tts.find((e) => e.id === (state.board.defaults.tts || "none"));
  return !!(engine && engine.id !== "none" && engine.healthy);
}

function applyDialogueTake(raw, result, text, style) {
  raw.dialogueAudioUrl = result.audioUrl;
  if (result.speechFingerprint) raw.speechFingerprint = result.speechFingerprint;
  if (result.speechEngineFingerprint) raw.speechEngineFingerprint = result.speechEngineFingerprint;
  raw.dialogueSpokenText = (text || "").trim();
  raw.dialogueSpokenStyle = (style || "").trim();
  if (result.dubUrl) raw.dubUrl = result.dubUrl;
  if (result.speechLogUrl) raw.speechLogUrl = result.speechLogUrl;
  if (result.log && result.log.length) state.speechLog[raw.id] = result.log;
}

/* Generate missing or stale recording takes one at a time. Each /dub request
   loads and saves the board, so parallel requests could make one completed
   take disappear when another request saves its copy. Native H3 shots never
   enter this list and therefore never receive a second voice track. */
async function prepareDialogueRecordings(entries) {
  if (!entries.length) return;
  state.dialoguePreparing = true;
  try {
    await saveNow();
    for (let i = 0; i < entries.length; i += 1) {
      const entry = entries[i];
      const raw = shotById(entry.raw.id);
      if (!raw) throw new Error(`Shot ${entry.raw.id} no longer exists.`);
      const text = (raw.dialogue || "").trim();
      const style = raw.dialogueStyle || "";
      toast(`Generating dialogue ${i + 1} of ${entries.length}: ${raw.title || `Shot ${i + 1}`}…`);
      try {
        const result = await API.dub(state.slug, raw.id, text, style, raw.dubMode);
        if (!result || !result.audioUrl) throw new Error("the speech engine returned no audio");
        applyDialogueTake(raw, result, text, style);
        if (result.note) toast(result.note, "warn");
        else if (result.warning) toast(result.warning, "warn");
      } catch (err) {
        if (err.payload && err.payload.log && err.payload.log.length) {
          state.speechLog[raw.id] = err.payload.log;
        }
        throw new Error(`Could not generate dialogue for ${raw.title || raw.id}: ${err.message}`);
      }
    }
  } finally {
    state.dialoguePreparing = false;
  }
}

/* The mechanical half of "speak this line": synthesise, then fold the take
   into the shot. Shared by the per-shot Generate button and Storyboard AD's
   dub_shot action so both go through the exact same call — the caller
   builds whatever toast/message fits its own UI from the result. */
async function runDubShot(shotId) {
  const raw = shotById(shotId);
  if (!raw) throw new Error("That shot no longer exists.");
  const r = await API.dub(state.slug, shotId, raw.dialogue, raw.dialogueStyle, raw.dubMode);
  applyDialogueTake(raw, r, raw.dialogue, raw.dialogueStyle);
  return r;
}

function showRenderDialogueBlocker(blockers) {
  const first = blockers[0];
  if (!first) return;
  state.selectedId = first.raw.id;
  state.tab = "dialogue";
  render();
  toast(
    `${blockers.length} shot${blockers.length === 1 ? "" : "s"} need dialogue setup. ${first.issue.title}: ${first.issue.action}`,
    "error"
  );
}
/* Why this shot's clip is not a render of what the board says now; "" when it
   is current, or when there is nothing rendered to be out of date. */
const staleWhy = (id) => (state.stale && state.stale.shots && state.stale.shots[id]) || "";
const finalWhy = () => (state.stale && state.stale.final) || "";
/* A shot whose spoken line never made it onto its clip; "" when it did, or
   when the shot has no dialogue. */
const dialogueWhy = (id) =>
  (state.stale && state.stale.dialogue && state.stale.dialogue[id]) || "";

function downloadName(...parts) {
  return parts
    .filter(Boolean)
    .join("-")
    .toLowerCase()
    .replace(/[^a-z0-9]+/g, "-")
    .replace(/^-+|-+$/g, "")
    .slice(0, 80) || "download";
}

function downloadFileName(base, ext) {
  const clean = (base || "download")
    .replace(/[<>:"/\\|?*\x00-\x1f]+/g, " ")
    .replace(/\s+/g, " ")
    .trim()
    .slice(0, 120) || "download";
  return `${clean}.${ext || "mp4"}`;
}

function extensionFromUrl(url, fallback = "mp4") {
  const file = decodeURIComponent(
    (url || "").split("#")[0].split("?")[0].split("/").pop() || ""
  );
  const match = file.match(/\.([a-z0-9]+)$/i);
  return match ? match[1].toLowerCase() : fallback;
}

function sceneClipDownloadName(raw, url) {
  const n = shotIndex(raw.id);
  const scene = n >= 0 ? n + 1 : "";
  const model = raw.renderedWith?.model || raw.renderedOptions?.model;
  return downloadFileName(
    `${state.board.name || state.slug || "Project"} - scene ${scene}${model ? " - " + model : ""}`,
    extensionFromUrl(url)
  );
}

function outputMuted() {
  return !!(state.board && state.board.outputMuted);
}

function paintOutputMute(button) {
  const muted = outputMuted();
  button.replaceChildren(
    stageIconSvg(muted ? "sound-muted" : "sound"),
    el("span", null, muted ? "Muted" : "Sound")
  );
  button.dataset.muted = String(muted);
  button.title = muted
    ? "Unmute project output previews"
    : "Mute project output previews";
  button.setAttribute("aria-pressed", String(muted));
}

function applyOutputMute(muted) {
  state.board.outputMuted = !!muted;
  document.querySelectorAll("#preview video").forEach((video) => {
    video.muted = state.board.outputMuted;
  });
  document.querySelectorAll("#preview .output-mute").forEach(paintOutputMute);
  markDirty();
}

function setSpeakAudioBusy(row, busy) {
  const au = row.querySelector && row.querySelector(".speak-player");
  const dl = row.querySelector && row.querySelector(".speak-download");
  if (au) {
    if (busy) {
      au.pause();
      au.controls = false;
      au.classList.add("busy");
      au.setAttribute("aria-disabled", "true");
    } else {
      au.controls = true;
      au.classList.remove("busy");
      au.removeAttribute("aria-disabled");
    }
  }
  if (dl) {
    dl.classList.toggle("disabled", !!busy);
    dl.setAttribute("aria-disabled", busy ? "true" : "false");
    dl.tabIndex = busy ? -1 : 0;
  }
}
const takeStale = (payload) => {
  if (payload && payload.stale) state.stale = payload.stale;
};

/* Rebuilding a subtree blows away the caret of anything focused inside it.
   The poll used to do exactly that once a second, so typing in one shot's
   fields while another rendered lost a keystroke per tick. Full rebuilds are
   now rare (see refreshStatus), but they still happen mid-typing — a shot
   finishing while you write — so they carry the caret across. */
const LOG_WINDOW = 200;

function focusSnapshot() {
  const a = document.activeElement;
  if (!a || a === document.body) return null;
  const sel =
    a.id ? "#" + a.id : a.dataset.fkey ? `[data-fkey="${a.dataset.fkey}"]` : null;
  if (!sel) return null;
  const snap = { sel };
  try {
    snap.start = a.selectionStart;
    snap.end = a.selectionEnd;
  } catch {
    /* selectionStart throws on inputs that have no text selection */
  }
  return snap;
}

function focusRestore(snap) {
  if (!snap) return;
  const n = document.querySelector(snap.sel);
  if (!n || n === document.activeElement) return;
  n.focus({ preventScroll: true });
  if (snap.start != null) {
    try {
      n.setSelectionRange(snap.start, snap.end);
    } catch {
      /* not a text control any more */
    }
  }
}

function chip(status) {
  const c = el("span", "chip", STATUS_LABELS[status] || status);
  c.dataset.status = status;
  return c;
}

function dur(seconds) {
  if (seconds == null) return "—";
  seconds = Math.round(seconds);
  if (seconds < 60) return `${seconds}s`;
  const m = Math.floor(seconds / 60);
  const s = seconds % 60;
  if (m < 60) return `${m}m ${String(s).padStart(2, "0")}s`;
  return `${Math.floor(m / 60)}h ${String(m % 60).padStart(2, "0")}m`;
}

/* The upscale mark beside a scene card's status: "↑ 42%" while that scene is
   being upscaled for the cut, "↑ 2K" once it is. The assembly takes scenes in
   order and skips those already upscaled, so every scene before the current
   one is done. Returns null when there is nothing to show. */
function upscaleMark(raw, i) {
  if (!upscaleAI() && !upscaleSeedVR2()) return null;
  const size = { 1080: "1080p", 1440: "2K", 2160: "4K" }[upscaleChoice().target] || "";
  const finished = { text: `↑ ${size}`, state: "done", title: `Upscaled to ${size}` };
  const s = state.status;
  const live = s && s.busy && s.slug === state.slug && s.assembly;
  if (live && live.state === "running") {
    const m = /^AI upscaling scene (\d+) \((\d+) of (\d+)\)(?:: frame (\d+) of (\d+))?/.exec(live.message || "");
    if (m && i + 1 === +m[1]) {
      const pct = +m[5] ? Math.min(100, Math.round((100 * m[4]) / m[5])) : 0;
      return { text: `↑ ${pct}%`, state: "running", title: `Upscaling to ${size} (${m[2]} of ${m[3]})` };
    }
    if (m && i + 1 < +m[1]) return finished;
    if (/^(mixing|joining)/.test(live.message || "")) return finished;
  }
  // Only this board's method: another one's file is not what the cut will use.
  const file = String((raw.upscaled && raw.upscaled.file) || "");
  const mine = upscaleSeedVR2() ? /-seedvr2-\d+\.mp4$/.test(file) : /-x\d+\.mp4$/.test(file);
  return mine ? finished : null;
}

function paintUpscaleMark(node, raw, i) {
  const mark = upscaleMark(raw, i);
  node.hidden = !mark;
  if (!mark) return;
  node.textContent = mark.text;
  node.dataset.state = mark.state;
  node.title = mark.title;
}

/** Appended next to a running shot's percent once there's enough denoise
 * progress to extrapolate from (see _denoise_eta_seconds on the backend). */
function etaSuffix(shot) {
  return shot.etaSeconds != null ? ` · ~${dur(shot.etaSeconds)} left` : "";
}

/** The running text in a scene card's footer. The card is too narrow for
 * "left" beside the status chip, so that word is in the tooltip instead. */
function paintCardProgress(node, shot) {
  const pct = `${Math.round(shot.progress || 0)}%`;
  node.textContent = shot.etaSeconds != null ? `${pct} · ~${dur(shot.etaSeconds)}` : pct;
  node.title = `${pct}${etaSuffix(shot)}`;
}

function toast(msg, kind = "info") {
  state.toast = { msg, kind, at: Date.now() };
  const box = $("#toast");
  box.textContent = msg;
  box.dataset.kind = kind;
  box.hidden = false;
  clearTimeout(toast._t);
  toast._t = setTimeout(() => {
    box.hidden = true;
  }, kind === "error" ? 8000 : 3500);
}

/* --- dialogs: close on the backdrop only when the click starts there ------ */

/* Every dialog (.modal) closes when its dark backdrop is clicked. A text
   selection dragged out of a box, or a press that starts inside the card and
   is let go outside it, also ends in a click on the backdrop, which closed
   Settings mid-edit. Captured ahead of each dialog's own handler, such a
   click is dropped unless the press also began on that same backdrop. */
let pressedOn = null;
document.addEventListener("mousedown", (e) => { pressedOn = e.target; }, true);
document.addEventListener("click", (e) => {
  const t = e.target;
  if (t instanceof Element && t.classList.contains("modal") && pressedOn !== t) {
    e.stopImmediatePropagation();
  }
}, true);

/* --- ask: the app's own confirm / prompt / alert ------------------------- */

/* Shows a question in a dialog styled like Open, and resolves with the answer:
     ask({ title, message, okLabel, danger })            -> true / false
     ask({ title, message, input: "default" })           -> the text, or null
     ask({ title, message, alert: true })                -> undefined (OK only)
   `message` may hold blank lines between paragraphs. Enter answers OK, and
   Escape, Close or a click outside answers Cancel. A second question waits
   for the first to be answered. */
let askQueue = Promise.resolve();

function ask(opts) {
  const run = askQueue.then(() => askNow(opts));
  askQueue = run.catch(() => {});
  return run;
}

function askNow({ title = "Storyboard", message = "", okLabel, cancelLabel = "Cancel",
                  danger = false, input = undefined, placeholder = "", alert = false } = {}) {
  return new Promise((resolve) => {
    const modal = $("#askDialog");
    const body = $("#askBody");
    const ok = $("#askOk");
    const cancel = $("#askCancel");
    $("#askTitle").textContent = title;
    body.replaceChildren();
    for (const para of String(message).split(/\n\s*\n/)) {
      if (para.trim()) body.appendChild(el("p", null, para.trim()));
    }
    let field = null;
    if (input !== undefined) {
      field = el("input", "input");
      field.type = "text";
      field.value = input ?? "";
      field.placeholder = placeholder;
      field.autocomplete = "off";
      field.spellcheck = false;
      body.appendChild(field);
    }
    ok.textContent = okLabel || "OK";
    ok.className = `btn btn-sm ${danger ? "btn-danger" : "btn-primary"}`;
    cancel.textContent = cancelLabel;
    cancel.hidden = alert;
    const before = document.activeElement;
    modal.hidden = false;
    (field || ok).focus();
    if (field) field.select();

    let pressedBackdrop = false;
    const finish = (yes) => {
      modal.hidden = true;
      window.removeEventListener("keydown", onKey, true);
      modal.removeEventListener("mousedown", onDown);
      modal.removeEventListener("click", onBackdrop);
      ok.onclick = cancel.onclick = $("#askClose").onclick = null;
      if (before && typeof before.focus === "function") before.focus();
      if (alert) resolve(undefined);
      else if (field) resolve(yes ? field.value : null);
      else resolve(yes);
    };
    // Captured on window, ahead of the other dialogs' Escape handlers, so
    // Escape here doesn't also close the Settings dialog underneath.
    const onKey = (e) => {
      if (e.key === "Escape") { e.preventDefault(); e.stopImmediatePropagation(); finish(false); }
      else if (e.key === "Enter" && !e.isComposing) {
        // Enter on a focused Cancel or Close button presses that button instead.
        if (e.target === cancel || e.target === $("#askClose")) return;
        e.preventDefault(); e.stopImmediatePropagation(); finish(true);
      }
    };
    const onDown = (e) => { pressedBackdrop = e.target === modal; };
    const onBackdrop = (e) => { if (e.target === modal && pressedBackdrop) finish(false); };
    window.addEventListener("keydown", onKey, true);
    modal.addEventListener("mousedown", onDown);
    modal.addEventListener("click", onBackdrop);
    ok.onclick = () => finish(true);
    cancel.onclick = () => finish(false);
    $("#askClose").onclick = () => finish(false);
  });
}

/* --- persistence --------------------------------------------------------- */

function markDirty() {
  state.dirty = true;
  $("#saveState").textContent = "unsaved";
  clearTimeout(state.saveTimer);
  state.saveTimer = setTimeout(saveNow, 700);
}

// Settings can be open with no project loaded (close the Open dialog at
// startup). Machine-wide settings — services, engines, data folder — still
// save then; only a project's own defaults need a board. These skip that part
// instead of throwing on state.board being null.
function setBoardDefault(key, value) {
  if (!state.board) return false;
  state.board.defaults[key] = value;
  markDirty();
  return true;
}

function needBoard({ quiet = false } = {}) {
  if (state.board) return true;
  if (!quiet) toast("Open or create a project to change its settings.", "warn");
  return false;
}

/** Copy the server's board-wide overlay onto the open board. True if it changed. */
function takeGlobalOverlay(overlay) {
  if (JSON.stringify(state.board.assembly?.globalOverlay) === JSON.stringify(overlay)) return false;
  state.board.assembly ||= {};
  if (overlay) state.board.assembly.globalOverlay = overlay;
  else delete state.board.assembly.globalOverlay;
  return true;
}

async function saveNow() {
  if (!state.slug || !state.board || state.deletingBoard) return;
  clearTimeout(state.saveTimer);
  let request;
  try {
    $("#saveState").textContent = "saving…";
    const sent = state.board;
    request = API.saveBoard(state.slug, state.board);
    state.pendingSaves.add(request);
    const res = await request;
    const board = res.board;
    // Every save re-answers "does the render still match?", so the badges
    // follow the words rather than waiting for the next render.
    const before = JSON.stringify(state.stale);
    takeStale(res);
    if (JSON.stringify(state.stale) !== before) paintStale();

    // Deliberately NOT `state.board = board`. The response is only the board
    // we just sent, migrated and re-stamped — but assigning it replaces every
    // shot object, orphaning the references the editor's handlers hold, so the
    // next keystroke would be written into a detached object and silently
    // dropped while the indicator still read "saved". It also discarded
    // anything typed while the request was in flight. Keep our own object and
    // take only what the server actually decided.
    if (state.board === sent) {
      state.board.updatedAt = board.updatedAt;
      // The overlay is the server's: it may have been set through MCP.
      if (takeGlobalOverlay(board.assembly?.globalOverlay)) renderPreview();
      state.dirty = false;
      $("#saveState").textContent = "saved";
      const back = takeSwitched(res.switched);
      if (back.length) {
        render();
        toast(switchedNote(back), "info");
      }
    } else {
      // The board was swapped out under us (opened another one, renamed).
      // That save landed; this one is no longer ours to report on.
      $("#saveState").textContent = state.dirty ? "unsaved" : "saved";
    }
  } catch (err) {
    $("#saveState").textContent = "save failed";
    toast(`Could not save: ${err.message}`, "error");
  } finally {
    state.pendingSaves.delete(request);
  }
}

/* --- run state merge ----------------------------------------------------- */

function runFor(shotId) {
  const runs = state.status && state.status.runs;
  return (runs && runs[shotId]) || null;
}

/** The live view of a shot: server run state wins while a batch is active. */
function view(shot) {
  const run = runFor(shot.id);
  if (!run) return shot;
  return {
    ...shot,
    status: run.status || shot.status,
    progress: run.progress != null ? run.progress : shot.progress,
    etaSeconds: run.etaSeconds != null ? run.etaSeconds : null,
    runtimeSeconds:
      run.runtimeSeconds != null ? run.runtimeSeconds : shot.runtimeSeconds,
    validation: run.validation || shot.validation,
    reason: run.reason || "",
    phase: run.phase || "",
    outputs: run.outputs && run.outputs.length ? run.outputs : shot.outputs,
    log: run.log || null,
    summary: run.summary || "",
    heartbeat: {
      lastOutputAt: run.lastOutputAt, serverTime: run.serverTime,
      phaseStartedAt: run.phaseStartedAt, phaseReportedAt: run.phaseReportedAt,
      phasePercent: run.phasePercent,
    },
  };
}

/* What a finished batch actually produced.

   "Render batch finished." was true and useless. The run that prompted this
   rendered one shot of three — the other two were marked done, so they were
   skipped even though their prompts had been rewritten — and built no video
   at all, while reporting success. A summary has to say what came out. */
function batchOutcome(status) {
  if (status.operation === "seeds") {
    const runs = Object.values(status.runs || {});
    const ok = runs.filter((r) => r.status === "done" || r.status === "review").length;
    const bad = runs.length - ok;
    return {
      msg: status.cancelRequested
        ? `Seed comparison stopped — ${ok} take(s) finished.`
        : `Seed comparison finished — ${ok} of ${runs.length} takes rendered${bad ? `, ${bad} did not` : ""}.`,
      kind: bad && !status.cancelRequested ? "warn" : "info",
    };
  }
  if (status.operation === "refine" && status.refine) {
    const r = status.refine;
    return {msg: r.summary || "Auto-refine finished.",
            kind: ["error", "render-failed"].includes(r.stopReason) ? "error" : "info"};
  }
  if (status.operation === "dialogue") {
    return {msg: status.error ? `Dialogue preparation failed: ${status.error}` : status.cancelRequested ? "Dialogue preparation stopped." : "Dialogue takes are ready to preview. Video clips were not regenerated.", kind: status.error ? "error" : "info"};
  }
  if (status.operation === "assemble") {
    const a = status.assembly || {};
    return a.state === "done" || a.state === "partial"
      ? { msg: `Final video assembled — ${a.message}.`, kind: a.state === "done" ? "info" : "warn" }
      : { msg: `Final video NOT assembled — ${a.message || status.error || "stopped"}.`, kind: "error" };
  }
  const runs = Object.values((status && status.runs) || {});
  const n = (st) => runs.filter((r) => r.status === st).length;
  // A whole-board run with nothing stale still has work to do — it assembles
  // the cut — so "0 shots" is a real and unhelpful thing to announce.
  const bits = runs.length ? [`${runs.length} shot(s)`] : ["nothing needed re-rendering"];
  if (n("failed")) bits.push(`${n("failed")} failed`);
  if (n("blocked")) bits.push(`${n("blocked")} blocked`);
  if (n("review")) bits.push(`${n("review")} need review`);
  if (n("interrupted")) bits.push(`${n("interrupted")} interrupted`);

  const a = status && status.assembly;
  let kind = n("failed") || n("blocked") ? "error" : "info";
  if (!a) {
    return { msg: `Render finished — ${bits.join(", ")}.`, kind };
  }
  if (a.state === "done") {
    bits.push(`final video assembled (${a.message})`);
  } else if (a.state === "partial") {
    bits.push(`final video assembled but incomplete — ${a.message}`);
    kind = "warn";
  } else {
    bits.push(`final video NOT assembled — ${a.message}`);
    kind = "error";
  }
  return { msg: `Render finished — ${bits.join(", ")}.`, kind };
}

function projectBatchOutcome(status) {
  const pb = status && status.projectBatch;
  const total = (pb && pb.total) || [];
  const errors = (pb && pb.errors) || {};
  const failedCount = Object.keys(errors).length;
  const bits = [`${total.length} project(s)`];
  if (failedCount) bits.push(`${failedCount} could not render — ${Object.keys(errors).join(", ")}`);
  return {
    msg: `Batch render finished — ${bits.join(", ")}.`,
    kind: failedCount ? "error" : "info",
  };
}

/* ==========================================================================
   Storyboard AD blade
   ========================================================================== */

// Kept per browser, not on the board itself: this is a scratchpad for
// talking to Storyboard AD, not authored storyboard content, so it has no
// business in the JSON an MCP client or a collaborator reads. Persisting it
// is purely so a page refresh (or an accidental tab close) doesn't throw an
// in-progress conversation away.
const CHAT_STORAGE_PREFIX = "storyboardToVideo.chat.";
const CHAT_HISTORY_LIMIT = 60;
const AD_THINKING_STORAGE_KEY = "storyboardToVideo.adThinking";

function chatStorageKey(slug) {
  return CHAT_STORAGE_PREFIX + slug;
}

function loadPersistedChat(slug) {
  try {
    const parsed = JSON.parse(localStorage.getItem(chatStorageKey(slug)) || "[]");
    return Array.isArray(parsed) ? parsed : [];
  } catch {
    return [];
  }
}

function persistChat(slug) {
  if (!slug) return;
  try {
    // A "thinking…" bubble mid-request is not worth restoring as itself;
    // the reply (or the "Chat failed" turn) that replaces it is what matters.
    const turns = (state.chats[slug] || []).filter((t) => !t.pending && !t.refineLive).slice(-CHAT_HISTORY_LIMIT);
    if (turns.length) localStorage.setItem(chatStorageKey(slug), JSON.stringify(turns));
    else localStorage.removeItem(chatStorageKey(slug));
  } catch {
    // Private browsing, storage disabled, or quota exceeded — the
    // conversation just won't survive a refresh this time.
  }
}

function clearPersistedChat(slug) {
  if (!slug) return;
  try { localStorage.removeItem(chatStorageKey(slug)); } catch { /* optional storage */ }
}

function chatTurns() {
  if (!state.slug) return [];
  if (!state.chats[state.slug]) state.chats[state.slug] = loadPersistedChat(state.slug);
  return state.chats[state.slug];
}

const tabletLayout = window.matchMedia("(pointer: coarse) and (min-width: 501px) and (max-width: 1400px)");

function positionAssistantBlade() {
  const strip = document.querySelector(".strip-wrap");
  if (!strip) return;
  const style = document.documentElement.style;
  const stripBottom = strip.getBoundingClientRect().bottom;
  if (tabletLayout.matches) {
    // Safari can pan the visual viewport as well as shrink it for the keyboard.
    // Keep the composer inside it even when the strip would leave too little room.
    const viewport = window.visualViewport;
    const top = viewport?.offsetTop ?? 0;
    const height = viewport?.height ?? window.innerHeight;
    const inset = Math.max(0, Math.min(stripBottom - top, height - 560));
    style.setProperty("--blade-top", `${top + inset}px`);
    style.setProperty("--blade-height", `${height - inset}px`);
    return;
  }
  const bottom = Math.max(0, Math.min(window.innerHeight - 180, stripBottom));
  style.setProperty("--blade-top", `${Math.round(bottom)}px`);
}

function setBladeOpen(open) {
  state.bladeOpen = !!open;
  const blade = $("#assistantBlade");
  blade.classList.toggle("open", state.bladeOpen);
  blade.style.transform = "";
  $("#bladeHandle").setAttribute("aria-expanded", String(state.bladeOpen));
  $("#bladeHandle").title = state.bladeOpen
    ? "Close Storyboard AD" : "Open Storyboard AD";
  if (state.bladeOpen) {
    positionAssistantBlade();
    renderAssistantChat();
    // Let tablet users read the chat before summoning the keyboard.
    if (!tabletLayout.matches) setTimeout(() => {
      if (state.bladeOpen) $("#bladeInput").focus();
    }, 190);
  }
}

function paintDirectorNotes(raw) {
  const scope = $("#adNotesScope"), text = $("#adNotesText");
  if (!scope || !text) return;
  const choices = [["board", "Project", state.board]];
  if (raw) choices.push(["shot:" + raw.id, "Scene · " + (raw.title || "Untitled"), raw]);
  for (const c of state.board.characters || []) choices.push(["cast:" + c.id, "Cast · " + c.name, c]);
  const current = scope.dataset.slug === state.slug ? scope.value : "board";
  scope.dataset.slug = state.slug;
  scope.replaceChildren(...choices.map(([id, label, item]) =>
    new Option(label + (item.adNotes ? " •" : ""), id)));
  scope.value = choices.some(([id]) => id === current) ? current
    : current.startsWith("shot:") && raw ? "shot:" + raw.id : "board";
  function showNote() {
    const id = scope.value;
    const item = choices.find(([key]) => key === id)[2];
    if (text.value !== (item.adNotes || "")) text.value = item.adNotes || "";
    text.readOnly = id.startsWith("shot:") && !!item.locked;
    text.oninput = () => {
      if (text.readOnly || state.slug !== scope.dataset.slug) return;
      const target = id === "board" ? state.board : id.startsWith("shot:") ? shotById(id.slice(5))
        : state.board.characters.find(c => c.id === id.slice(5));
      if (!target || (id.startsWith("shot:") && target.locked)) return;
      if (text.value.trim()) target.adNotes = text.value;
      else delete target.adNotes;
      markDirty();
    };
  }
  scope.onchange = showNote;
  showNote();
}

function paintBladeContext() {
  const box = $("#bladeContext");
  if (!box || !state.board) return;
  const raw = selectedShot();
  paintDirectorNotes(raw);
  box.textContent = `${state.board.name} · ${shots().length} shot${shots().length === 1 ? "" : "s"}` +
    (raw ? ` · focused on ${raw.title || "selected shot"}` : " · whole board");
  const svc = currentLLM();
  $("#bladeModel").textContent = svc
    ? `${svc.label}${svc.model ? ` · ${svc.model}` : ""}`
    : "No prompt rewriting model configured";
}

/* The fields an action would overwrite, as {label, before, after} pairs, so
   the proposal box can show what the AD's fix actually says before it lands
   — proposalSummary alone only names *which* shot/character/field changes,
   not the text itself. Returns null for actions with nothing to preview
   (an operation like start_render has no text, only a target). */
function proposalDetailFields(action) {
  if (action.tool === "write_file") {
    return [{label: action.path, before: undefined, after: action.content}];
  }
  if (action.tool === "import_video_scenes") {
    return [{label:"Reference video", before:undefined, after:action.referencePath},
      ...(action.templateShotId ? [{label:"Template scene", before:undefined, after:shotById(action.templateShotId)?.title || action.templateShotId}] : [])];
  }
  if (action.tool === "update_shot") {
    const s = shotById(action.shotId);
    return Object.entries(action.fields || {}).map(([k, v]) => ({
      label: k, before: s ? s[k] : undefined, after: v,
    }));
  }
  if (action.tool === "update_character") {
    const c = (state.board.characters || []).find((x) => x.id === action.characterId);
    return Object.entries(action.fields || {}).map(([k, v]) => ({
      label: k, before: c ? c[k] : undefined, after: v,
    }));
  }
  if (action.tool === "add_shot") {
    return Object.entries(action.shot || {}).map(([k, v]) => ({ label: k, before: undefined, after: v }));
  }
  if (action.tool === "add_character") {
    return Object.entries(action.character || {}).map(([k, v]) => ({ label: k, before: undefined, after: v }));
  }
  if (action.tool === "set_board_fields") {
    return Object.entries(action.fields || {}).map(([k, v]) => ({ label: k, before: state.board[k], after: v }));
  }
  if (action.tool === "update_settings") {
    const paths = Object.keys(action.set || {});
    return Object.entries(action.settings || {}).map(([k, v], i) => ({
      label: k, before: getBoardPath(paths[i]), after: v,
    }));
  }
  if (action.tool === "create_board") {
    return [
      ...Object.entries(action.fields || {}).map(([k, v]) => ({ label: k, before: undefined, after: v })),
      ...(action.characters || []).map((c) => ({ label: "new cast", before: undefined, after: `${c.name}: ${c.description || ""}` })),
      ...(action.shots || []).map((sh, i) => ({
        label: `shot ${i + 1}`, before: undefined,
        after: [sh.title, sh.prompt, sh.dialogue && `Dialogue: ${sh.dialogue}`].filter(Boolean).join("\n"),
      })),
    ];
  }
  return null;
}

function proposalSummary(action) {
  if (ARRANGE_TOOLS.has(action.tool)) return action.summary;
  if (action.tool === "swap_shots") {
    const name = (id) => {
      const s = shotById(id);
      return s ? `scene ${shotIndex(id) + 1} “${s.title || "Untitled"}”` : "a scene";
    };
    return `Swap ${name(action.shotId)} with ${name(action.withShotId)} — their clips move with them`;
  }
  if (action.tool === "make_folder") return `Create the folder ${action.path}/ in this project`;
  if (action.tool === "write_file") {
    const what = action.summary ? ` — ${action.summary}` : "";
    return `${action.overwrite ? "Replace" : "Write"} ${action.path} in this project${what}`;
  }
  if (action.tool === "import_video_scenes") return "Open video scene import for review";
  if (action.tool === "set_board_fields") return action.fields.adNotes !== undefined
    ? "Update project director’s notes" : "Update project scene, render style or sound";
  if (action.tool === "update_settings") {
    const what = Object.entries(action.settings || {}).map(([k, v]) =>
      `${k} ${typeof v === "boolean" ? (v ? "on" : "off") : typeof v === "string" && v.length > 40 ? "(new text)" : v}`);
    const n = (action.outdates || []).length;
    return `Change settings: ${what.join(", ")}` +
      (n ? ` — ${n} rendered scene${n === 1 ? "" : "s"} will need rendering again` : "");
  }
  if (action.tool === "add_character") return `Add cast member “${action.character.name}”`;
  if (action.tool === "update_character") {
    const c = (state.board.characters || []).find((x) => x.id === action.characterId);
    return `Update cast member “${c ? c.name : action.characterId}”`;
  }
  if (action.tool === "add_shot") {
    const title = `“${action.shot.title || "Untitled shot"}”`;
    if (!action.beforeShotId) return `Add shot ${title} at the end`;
    const at = shotIndex(action.beforeShotId);
    if (at < 0) return `Insert shot ${title}`;
    return at === 0 ? `Insert shot ${title} at the start`
      : `Insert shot ${title} between scene ${at} “${shots()[at - 1].title || "Untitled"}” ` +
        `and scene ${at + 1} “${shots()[at].title || "Untitled"}”`;
  }
  if (action.tool === "update_shot") {
    const s = shotById(action.shotId);
    return `Update shot “${s ? s.title : action.shotId}”`;
  }
  if (action.tool === "start_render") {
    if (action.shotIds && action.shotIds.length) {
      const names = action.shotIds.map((id) => {
        const s = shotById(id);
        return s ? s.title || id : id;
      });
      return `Start rendering ${names.join(", ")}`;
    }
    return "Start rendering every shot that needs it";
  }
  if (action.tool === "refine_shot") {
    const s = shotById(action.shotId);
    return `Auto-refine “${s ? s.title || action.shotId : action.shotId}”: ` +
      `${action.draft === false ? "full-quality" : "draft"} render → review → adjust`;
  }
  if (action.tool === "dub_shot") {
    const s = shotById(action.shotId);
    return `Generate dialogue for “${s ? s.title : action.shotId}”`;
  }
  if (action.tool === "stop_render") return "Stop the current render";
  if (action.tool === "assemble") return "Assemble the final cut";
  const carried = (action.carryOver || []).length
    ? ` with ${action.carryOver.join(", ")} from “${boardName(action.from || action.slug || state.slug)}”` : "";
  if (action.tool === "create_board") {
    const n = (action.shots || []).length;
    return `Create storyboard “${action.name}”${carried}${n ? `, ${n} opening shot${n === 1 ? "" : "s"}` : ""}`;
  }
  if (action.tool === "copy_from_board") return `Copy ${action.carryOver.join(", ")} from “${boardName(action.slug)}” into this board`;
  if (action.tool === "open_board") return `Open storyboard “${boardName(action.slug)}”`;
  if (action.tool === "rename_board") return `Rename this storyboard to “${action.name}”`;
  if (action.tool === "delete_board") return `Delete storyboard “${boardName(action.slug)}”`;
  return action.tool;
}

function renderAssistantChat() {
  const host = $("#bladeMessages");
  if (!host) return;
  host.innerHTML = "";
  const turns = chatTurns();
  if (!turns.length) {
    const empty = el("div", "chat-empty");
    empty.append(
      el("strong", null, "Your board is already in context."),
      el("span", null, "Select a scene and type /continuity to check the incoming cut. Ask me to remember a production detail or edit Director’s notes above. Review proposed changes before applying them.")
    );
    host.appendChild(empty);
  }
  turns.forEach((turn) => {
    const cls = `chat-message ${turn.role}${turn.pending ? " pending" : ""}${turn.error ? " error" : ""}`;
    if (turn.pending) {
      // The thinking line's own "…" becomes three dots that pulse in turn
      // while the AD is working.
      const msg = el("div", cls, (turn.content || "").replace(/(…|\.{3})\s*$/, ""));
      const dots = el("span", "thinking-dots");
      dots.setAttribute("aria-hidden", "true");
      for (let i = 0; i < 3; i++) dots.appendChild(el("span", null, "."));
      msg.appendChild(dots);
      msg.appendChild(el("div", "chat-progress", chatProgressText()));
      host.appendChild(msg);
    } else {
      if (turn.content) host.appendChild(el("div", cls, turn.content));
      if (turn.refine) host.appendChild(renderRefineBlock(turn.refine, turn));
    }
    if (turn.actions && turn.actions.length && !turn.dismissed) {
      const proposal = el("div", `chat-proposal${turn.applied ? " applied" : ""}`);
      proposal.appendChild(el("div", "chat-proposal-head",
        turn.applied ? `${turn.actions.length} change${turn.actions.length === 1 ? "" : "s"} applied`
          : `${turn.actions.length} proposed change${turn.actions.length === 1 ? "" : "s"}`));
      const list = el("div", "chat-proposal-list");
      turn.actions.forEach((action) => {
        if (action.tool === "refine_shot" && !turn.applied) {
          list.appendChild(el("div", "chat-proposal-item", `• ${proposalSummary(action)}`));
          list.appendChild(renderRefineEditor(action));
          return;
        }
        const row = el("div", "chat-proposal-item");
        row.appendChild(el("span", null, `• ${proposalSummary(action)}`));
        const fields = proposalDetailFields(action);
        if (fields && fields.length) {
          const detail = el("div", "chat-proposal-detail");
          detail.style.display = "none";
          fields.forEach(({ label, before, after }) => {
            const field = el("div", "chat-proposal-field");
            field.appendChild(el("div", "chat-proposal-field-label", label));
            const afterText = after === undefined || after === null || after === "" ? "(empty)" : String(after);
            if (before !== undefined && before !== after) {
              const beforeText = before === undefined || before === null || before === "" ? "(empty)" : String(before);
              field.appendChild(el("div", "chat-proposal-before", beforeText));
            }
            field.appendChild(el("div", "chat-proposal-after", afterText));
            detail.appendChild(field);
          });
          const view = el("button", "btn btn-sm btn-ghost", "View");
          view.addEventListener("click", () => {
            const showing = detail.style.display !== "none";
            detail.style.display = showing ? "none" : "block";
            view.textContent = showing ? "View" : "Hide";
          });
          row.appendChild(view);
          list.append(row, detail);
        } else {
          list.appendChild(row);
        }
      });
      proposal.appendChild(list);
      if (!turn.applied) {
        const buttons = el("div", "chat-proposal-actions");
        // A refine card starts a run, it doesn't edit the board, so say so.
        const startsRun = turn.actions.every((a) => a.tool === "refine_shot");
        const apply = el("button", "btn btn-sm btn-primary", startsRun ? "Start refine" : "Apply changes");
        apply.addEventListener("click", async () => {
          apply.disabled = true;
          const slugBefore = state.slug;
          try {
            const { messages, movedTo } = await applyAssistantActions(turn.actions);
            turn.applied = true;
            // The turn belongs to the board it was proposed on, which a
            // rename has since moved to the new slug.
            persistChat(state.chats[slugBefore] ? slugBefore : state.slug);
            if (movedTo) {
              // A new board picks up the conversation that created it, so
              // the AD can keep building there without being re-briefed.
              state.chats[movedTo] = JSON.parse(JSON.stringify(state.chats[slugBefore] || []));
              persistChat(movedTo);
            }
            render();
            renderAssistantChat();
            if (messages.length) messages.forEach((m) => toast(m));
            else toast("Storyboard changes applied.");
          } catch (err) {
            apply.disabled = false;
            toast(`Could not apply changes: ${err.message}`, "error");
          }
        });
        const discard = el("button", "btn btn-sm btn-ghost", "Discard");
        discard.addEventListener("click", () => {
          turn.dismissed = true;
          persistChat(state.slug);
          renderAssistantChat();
        });
        buttons.append(apply, discard);
        proposal.appendChild(buttons);
      }
      host.appendChild(proposal);
    }
  });
  host.scrollTop = host.scrollHeight;
  paintBladeContext();
}

function assistantId(prefix) {
  const tail = globalThis.crypto && crypto.randomUUID
    ? crypto.randomUUID().replaceAll("-", "").slice(0, 8)
    : Math.random().toString(16).slice(2, 10);
  return prefix + tail;
}

function assistantShot(fields, defaults) {
  const d = defaults || state.board.defaults || {};
  return Object.assign({
    id: assistantId("s"), title: "New shot", prompt: "", soundNote: "",
    characterIds: [], dialogue: "", dialogueSource: "recording", dialogueStyle: "",
    dialogueVoice: "", speakerId: "", dialogueAudioUrl: null, dubUrl: null,
    dubMode: "mix", startRef: null, endRef: null,
    referenceImages: [], referenceVideos: [], model: STORYBOARD_MODEL,
    resolution: d.resolution || "960x544", frames: d.frames || 124,
    steps: d.steps || 8, seed: 0, status: "draft", reason: "", progress: 0,
    runtimeSeconds: null, outputs: [], validation: null, thumb: null, logUrl: null,
    renderedAs: null, renderFingerprint: null, dialogueSpokenText: "",
    dialogueSpokenStyle: "",
  }, fields || {});
}

/* A board setting the AD changed (server/ad_settings.py), at the place on the
   board the Settings control itself writes: "defaults.draft",
   "assembly.textOverlay.text". Groups are created the way their panels
   create them, so a panel opened afterwards finds every key it expects. */
function getBoardPath(path) {
  return path.split(".").reduce((node, key) => (node && typeof node === "object" ? node[key] : undefined), state.board);
}

function applyBoardSettings(paths) {
  const groups = {
    "assembly.textOverlay": () => ({ enabled: false, text: "", highlight: "", position: "bottom" }),
    "assembly.upscale": () => ({ target: "off", method: defaultUpscaleMethod() }),
  };
  for (const [path, value] of Object.entries(paths || {})) {
    if (path.startsWith("soundtrack.")) soundtrackOpts();
    const keys = path.split(".");
    let node = state.board;
    keys.slice(0, -1).forEach((key, i) => {
      const at = keys.slice(0, i + 1).join(".");
      if (!node[key] || typeof node[key] !== "object") node[key] = groups[at] ? groups[at]() : {};
      node = node[key];
    });
    node[keys[keys.length - 1]] = value;
  }
  // The same follow-ons as the Settings controls: a new video engine brings
  // its own step count unless one was given, and a soundtrack switched on
  // gets a seed so its music can be made again.
  if ("defaults.model" in paths && !("defaults.steps" in paths)) {
    const cap = modelCap(paths["defaults.model"] || STORYBOARD_MODEL);
    if (cap) state.board.defaults.steps = cap.defaultSteps;
  }
  const s = state.board.soundtrack;
  if (s && s.enabled && !s.seed) s.seed = 1 + Math.floor(Math.random() * 2147483646);
}

function applyBoardEditActions(actions) {
  let lastAdded = null;
  actions.forEach((action) => {
    if (action.tool === "set_board_fields") Object.assign(state.board, action.fields);
    if (action.tool === "update_settings") applyBoardSettings(action.set);
    if (action.tool === "add_character") {
      state.board.characters.push(Object.assign({
        id: assistantId("c"), name: "", description: "", image: null,
        voice: null, voiceText: "",
      }, action.character));
    }
    if (action.tool === "update_character") {
      const target = (state.board.characters || []).find((c) => c.id === action.characterId);
      if (target) Object.assign(target, action.fields);
    }
    if (action.tool === "add_shot") {
      lastAdded = assistantShot(action.shot);
      state.board.shots.push(lastAdded);
    }
    if (action.tool === "update_shot") {
      const target = shotById(action.shotId);
      if (target) Object.assign(target, action.fields);
    }
  });
  if (!state.selectedId && lastAdded) state.selectedId = lastAdded.id;
  if (actions.length) markDirty();
}

// Actions with a real, side-effecting operation behind them, as opposed to a
// board-field edit. Kept as one set so applyAssistantActions can split a
// proposal into "apply these fields" and "then run these" without the two
// kinds of action needing to know about each other.
const OPERATION_TOOLS = new Set(["start_render", "refine_shot", "dub_shot", "stop_render", "assemble", "import_video_scenes",
  "make_folder", "write_file", "swap_shots"]);

/* Runs one operation action and returns a human sentence describing what
   happened, for the toast(s) shown after a proposal is applied. Shares the
   exact same runStartRender/runDubShot/runStopRender/runAssembleNow calls
   the UI's own buttons use — Storyboard AD triggering a render looks, to the
   server, identical to a click. */
async function runAssistantOperation(action) {
  // Files the AD writes into this board's project folder (server/project_files.py).
  if (action.tool === "make_folder") {
    const r = await API.makeProjectFolder(state.slug, action.path);
    return r.created ? `Created the folder ${r.path}` : `The folder ${r.path} was already there.`;
  }
  if (action.tool === "write_file") {
    const r = await API.writeProjectFile(state.slug, action.path, action.content, action.overwrite);
    if (r.unchanged) return `${r.path} already had exactly this content.`;
    return `${r.created ? "Wrote" : "Replaced"} ${r.path}` +
      (r.backup ? ` (the old version is in ${r.backup}).` : ".");
  }
  // Two scenes change places on the server, where their clip folders move
  // with them; the board it sends back replaces this tab's copy.
  if (action.tool === "swap_shots") {
    const selected = state.selectedId;
    const r = await API.swapShots(state.slug, action.shotId, action.withShotId);
    setBoard(r.slug, r.board, r.stale);
    if (selected && shotById(selected)) { state.selectedId = selected; render(); }
    return r.summary;
  }
  if (action.tool === "import_video_scenes") {
    if (action.templateShotId) state.selectedId = action.templateShotId;
    await importScenesFromVideo({path:action.referencePath, url:`/media/${action.referencePath}`, label:action.referencePath.split("/").pop()});
    return "Opened video import — preview the split and choose Create scenes when ready.";
  }
  if (action.tool === "start_render") {
    await runStartRender(action.shotIds);
    return action.shotIds && action.shotIds.length
      ? "Started rendering the requested shot(s)."
      : "Started rendering every shot that needs it.";
  }
  if (action.tool === "refine_shot") {
    await runRefine(action);
    return "Auto-refine started — its progress shows here in the chat.";
  }
  if (action.tool === "dub_shot") {
    const r = await runDubShot(action.shotId);
    if (r.warning) return r.warning;
    if (r.note) return r.note;
    return `Spoke the line (${r.seconds}s)${r.muxed ? " and mixed it onto the clip." : "."}`;
  }
  if (action.tool === "stop_render") {
    await runStopRender();
    return "Stopping — waiting for the current shot to wind down.";
  }
  if (action.tool === "assemble") {
    const res = await runAssembleNow();
    if (res.started) return "Assembly started. Follow progress under Final video.";
    const f = res.finalVideo;
    return f.partial
      ? `Assembled ${f.parts.length} clip(s), but ${f.missing.length} shot(s) are not rendered.`
      : `Assembled ${f.parts.length} clip(s) — ${f.seconds}s.`;
  }
  return "";
}

// Deleting and reordering scenes: the server does it, since clips are filed by
// scene number (server/scene_arrange.py).
const ARRANGE_TOOLS = new Set(["delete_shots", "move_shots"]);

// Storyboard AD's whole-board actions. The server always proposes one alone
// (see BOARD_TOOLS in server/storyboard_chat.py), since each switches,
// renames or removes the board any other action would have landed on.
const BOARD_TOOLS = new Set([
  "create_board", "open_board", "rename_board", "delete_board", "copy_from_board",
]);

// Board settings that make two boards look and sound like one show, by the
// carryOver group that copies them. Keep the group names in step with
// CARRY_OVER in server/storyboard_chat.py.
const CARRY_STYLE_FIELDS = ["sceneDescription", "renderStyle", "soundscape", "styleRefs"];
const CARRY_SETTINGS_FIELDS = ["soundscapeInShots"];

/* Copies the chosen continuity groups from `source` onto `target`, in place.
   Cast keep their ids, so shots written against the source's cast work on
   the target unchanged; a portrait or style reference that still points
   into the source's folder is copied into the target's own folder the next
   time the server loads it (Store._rehome_media). */
function carryOverBoard(source, target, carry) {
  const clone = (v) => JSON.parse(JSON.stringify(v));
  if (carry.includes("cast")) {
    target.characters = target.characters || [];
    (source.characters || []).forEach((c) => {
      const i = target.characters.findIndex((x) => x.id === c.id);
      if (i >= 0) target.characters[i] = clone(c);
      else target.characters.push(clone(c));
    });
  }
  if (carry.includes("style")) {
    CARRY_STYLE_FIELDS.forEach((k) => { if (k in source) target[k] = clone(source[k]); });
  }
  if (carry.includes("settings")) {
    target.defaults = Object.assign(target.defaults || {}, clone(source.defaults || {}));
    CARRY_SETTINGS_FIELDS.forEach((k) => { if (k in source) target[k] = clone(source[k]); });
  }
}

async function refreshBoardList() {
  state.boards = (await API.listBoards()).boards;
  renderBoardPicker();
}

function boardName(slug) {
  if (slug === state.slug && state.board) return state.board.name;
  const b = (state.boards || []).find((x) => x.slug === slug);
  return b ? b.name : slug;
}

/* Runs one whole-board action. Returns {message, movedTo}: movedTo is the
   slug of a board this created, so the caller can carry the conversation
   over to it. Unsaved edits on the open board are saved first, since every
   one of these either leaves the board or reloads it. */
async function runBoardAction(action) {
  if (action.tool === "create_board") {
    await saveNow();
    const source = !action.from || action.from === state.slug
      ? state.board : (await API.getBoard(action.from)).board;
    const { slug, board } = await API.createBoard(action.name);
    carryOverBoard(source, board, action.carryOver || []);
    Object.assign(board, action.fields || {});
    (action.characters || []).forEach((c) => board.characters.push(Object.assign({
      id: assistantId("c"), name: "", description: "", image: null, voice: null, voiceText: "",
    }, c)));
    board.shots = (action.shots || []).map((s) => assistantShot(s, board.defaults));
    await API.saveBoard(slug, board);
    await refreshBoardList();
    await openBoard(slug);
    return { message: `Created and opened “${action.name}”.`, movedTo: slug };
  }
  if (action.tool === "copy_from_board") {
    const { board: source } = await API.getBoard(action.slug);
    carryOverBoard(source, state.board, action.carryOver);
    markDirty();
    await saveNow();
    // Reload, so a copied portrait or style reference comes back already
    // rehomed into this board's own folder.
    await openBoard(state.slug);
    return { message: `Copied ${action.carryOver.join(", ")} from “${source.name}”.` };
  }
  if (action.tool === "open_board") {
    await saveNow();
    await openBoard(action.slug);
    renderBoardPicker();
    return { message: `Opened “${state.board.name}”.` };
  }
  if (action.tool === "rename_board") {
    await renameCurrentBoard(action.name);
    return { message: `Renamed to “${state.board.name}”.` };
  }
  if (action.tool === "delete_board") {
    const name = boardName(action.slug);
    if (!(await ask({ title: "Delete storyboard", danger: true, okLabel: "Delete",
                      message: `Storyboard AD wants to delete storyboard “${name}”.\n\nThis cannot be undone in the app. Videos and reference files will remain on disk.` }))) {
      throw new Error("deletion cancelled");
    }
    if (action.slug === state.slug) {
      await deleteCurrentBoard(name);   // reloads the page
      return { message: "" };
    }
    await API.deleteBoard(action.slug, name);
    clearPersistedChat(action.slug);
    await refreshBoardList();
    return { message: `Deleted “${name}”.` };
  }
  return { message: "" };
}

/* Field edits apply first (in memory) so a render or dub proposed in the
   same turn picks up whatever was just changed — e.g. "update the dialogue
   for shot 2 and render it" should render the new line, not the old one. */
async function applyAssistantActions(actions) {
  const boardAction = actions.find((a) => BOARD_TOOLS.has(a.tool));
  if (boardAction) {
    const { message, movedTo } = await runBoardAction(boardAction);
    return { messages: message ? [message] : [], movedTo };
  }
  const messages = [];
  // Deletes and moves come before everything else, in one step, as the
  // proposal was checked (validate_actions). If it is refused, nothing has
  // been applied. `done` keeps a second Apply, after a later step failed,
  // from asking for scenes that are already gone.
  const arranging = actions.filter((a) => ARRANGE_TOOLS.has(a.tool) && !a.done);
  if (arranging.length) {
    await saveNow();
    if (state.dirty) throw new Error("the board could not be saved first, so no scene was deleted or moved");
    const selected = state.selectedId;
    const r = await API.changeShots(state.slug, arranging.map((a) => a.tool === "delete_shots"
      ? { delete: a.shotIds }
      : { move: a.shotIds, after: a.afterShotId, before: a.beforeShotId }));
    arranging.forEach((a) => { a.done = true; });
    setBoard(r.slug, r.board, r.stale);
    if (selected && shotById(selected)) { state.selectedId = selected; render(); }
    messages.push(r.summary);
  }
  // A scene going in mid-board moves the clips of every scene after it, so
  // the server does it, all at once, before the edits: if it is refused (a
  // render is running), none of those have been applied yet.
  const isInsert = (a) => a.tool === "add_shot" && a.beforeShotId;
  const inserts = actions.filter(isInsert);
  if (inserts.length) {
    await saveNow();
    if (state.dirty) throw new Error("the board could not be saved first, so no scene was inserted");
    const selected = state.selectedId;
    const r = await API.insertShots(state.slug, inserts.map((a) => ({
      shot: assistantShot(a.shot), beforeShotId: a.beforeShotId,
    })));
    setBoard(r.slug, r.board, r.stale);
    if (selected && shotById(selected)) { state.selectedId = selected; render(); }
    messages.push(r.summary);
  }
  const editActions = actions.filter((a) => !OPERATION_TOOLS.has(a.tool) && !ARRANGE_TOOLS.has(a.tool) && !isInsert(a));
  const opActions = actions.filter((a) => OPERATION_TOOLS.has(a.tool));
  applyBoardEditActions(editActions);
  if (editActions.length) await saveNow();
  if (editActions.some((a) => a.tool === "update_settings" &&
      Object.keys(a.set || {}).some((p) => p.startsWith("soundtrack.") || p === "assembly.backgroundVolume"))) {
    refreshSoundtrackStatus();
  }
  for (const action of opActions) {
    messages.push(await runAssistantOperation(action));
  }
  return { messages: messages.filter(Boolean) };
}

const AD_THINKING_LINES = [
  "Flipping through the storyboard…",
  "Consulting the shot list…",
  "Reviewing the dailies…",
  "Checking continuity…",
  "Blocking the next shot…",
  "Calling action…",
  "Scouting the board…",
  "Marking up the script…",
  "Framing this up…",
  "Storyboarding some thoughts…",
  "Taking direction…",
  "Rolling camera…",
  "Slating this take…",
  "Panning for ideas…",
];

function randomADThinkingLine() {
  return AD_THINKING_LINES[Math.floor(Math.random() * AD_THINKING_LINES.length)];
}

/* The live line under the AD's pending bubble: what phase the turn is in and
   how much the model has produced, streamed from the server. Kept out of the
   turn itself so it is never saved with the transcript. */
let chatLive = null; // {startedAt, progress} while a turn is in flight

function chatProgressText() {
  if (!chatLive) return "";
  const secs = Math.max(0, Math.floor((Date.now() - chatLive.startedAt) / 1000));
  const clock = `${Math.floor(secs / 60)}:${String(secs % 60).padStart(2, "0")}`;
  const p = chatLive.progress;
  if (!p) return `Connecting · ${clock}`;
  const total = p.thinking + p.reply;
  if (!total) return `${p.phase} · ${clock}`;
  const fmt = (n) => (n >= 1000 ? `${(n / 1000).toFixed(1)}k` : String(n));
  const parts = [p.phase, p.reply > 0 ? "writing reply" : "thinking",
    `~${fmt(total)} tokens` + (p.thinking && p.reply ? ` (~${fmt(p.thinking)} thinking)` : "")];
  if (p.tps) parts.push(`${p.tps} tok/s`);
  parts.push(clock);
  return parts.join(" · ");
}

function paintChatProgress() {
  const node = $("#bladeMessages .chat-message.pending .chat-progress");
  if (node) node.textContent = chatProgressText();
}

async function sendAssistantMessage() {
  if (state.chatBusy || !state.board) return;
  const input = $("#bladeInput");
  const content = input.value.trim();
  if (!content) return;
  const svc = currentLLM();
  if (!svc || svc.id === "none" || !svc.healthy) {
    toast(svc && svc.message ? svc.message : "Choose a healthy Prompt rewriting model in Settings.", "error");
    return;
  }
  const turns = chatTurns();
  const history = turns.filter((t) => !t.pending && !t.error)
    .map((t) => ({role: t.role, content: t.content}));
  const asked = {role: "user", content};
  turns.push(asked);
  const pending = {role: "assistant", content: randomADThinkingLine(), pending: true};
  turns.push(pending);
  persistChat(state.slug);
  input.value = "";
  state.chatBusy = true;
  $("#bladeSend").disabled = true;
  // Stop abandons the request: the server sees the browser leave and stops the
  // model generating. The turn is then dropped and the message handed back to
  // the box, as if it had not been sent.
  const abort = new AbortController();
  const stop = $("#bladeStop");
  stop.hidden = false;
  stop.onclick = () => abort.abort();
  chatLive = {startedAt: Date.now(), progress: null};
  const clock = setInterval(paintChatProgress, 1000);
  renderAssistantChat();
  try {
    await saveNow();
    const live = chatLive;
    const result = await API.chat(state.slug, content, history, state.selectedId, svc.id,
      (progress) => { live.progress = progress; paintChatProgress(); }, abort.signal,
      $("#bladeThinking").value);
    Object.assign(pending, {content: result.message, actions: result.actions || [], pending: false});
  } catch (err) {
    if (abort.signal.aborted) {
      // (not found if the chat was cleared while this was running)
      const from = turns.indexOf(asked), to = turns.indexOf(pending);
      if (from >= 0 && to >= from) turns.splice(from, to - from + 1);
      if (!input.value.trim()) input.value = content;
      toast("Stopped. Your message is back in the box.");
    } else {
      Object.assign(pending, {content: `Chat failed: ${err.message}`, pending: false, error: true});
    }
  } finally {
    clearInterval(clock);
    chatLive = null;
    stop.hidden = true;
    stop.onclick = null;
    state.chatBusy = false;
    $("#bladeSend").disabled = false;
    persistChat(state.slug);
    renderAssistantChat();
    input.focus();
  }
}

function wireAssistantBlade() {
  const blade = $("#assistantBlade");
  const handle = $("#bladeHandle");
  let drag = null;
  let suppressClick = false;

  handle.addEventListener("pointerdown", (event) => {
    if (event.button !== 0) return;
    const width = blade.getBoundingClientRect().width;
    drag = {startX: event.clientX, startOffset: state.bladeOpen ? 0 : width, width, moved: false};
    blade.classList.add("dragging");
    handle.setPointerCapture(event.pointerId);
  });
  handle.addEventListener("pointermove", (event) => {
    if (!drag) return;
    const offset = Math.max(0, Math.min(drag.width, drag.startOffset + event.clientX - drag.startX));
    drag.offset = offset;
    drag.moved ||= Math.abs(event.clientX - drag.startX) > 4;
    blade.style.transform = `translateX(${offset}px)`;
  });
  handle.addEventListener("pointerup", (event) => {
    if (!drag) return;
    handle.releasePointerCapture(event.pointerId);
    suppressClick = true;
    const open = drag.moved ? (drag.offset == null ? drag.startOffset : drag.offset) < drag.width / 2 : !state.bladeOpen;
    drag = null;
    blade.classList.remove("dragging");
    setBladeOpen(open);
  });
  handle.addEventListener("click", (event) => {
    if (suppressClick && event.detail) {
      suppressClick = false;
      event.preventDefault();
      return;
    }
    setBladeOpen(!state.bladeOpen);
  });
  $("#bladeClose").addEventListener("click", () => setBladeOpen(false));
  $("#bladeNewChat").addEventListener("click", () => {
    if (state.slug) {
      state.chats[state.slug] = [];
      clearPersistedChat(state.slug);
    }
    renderAssistantChat();
  });
  $("#bladeComposer").addEventListener("submit", (event) => {
    event.preventDefault();
    sendAssistantMessage();
  });
  $("#bladeInput").addEventListener("keydown", (event) => {
    if (event.key === "Enter" && !event.shiftKey) {
      event.preventDefault();
      sendAssistantMessage();
    }
  });
  tabletLayout.addEventListener("change", positionAssistantBlade);
  const syncTabletBlade = () => {
    if (tabletLayout.matches) positionAssistantBlade();
  };
  window.visualViewport?.addEventListener("resize", syncTabletBlade);
  window.visualViewport?.addEventListener("scroll", syncTabletBlade);
  window.addEventListener("resize", positionAssistantBlade);
  window.addEventListener("scroll", positionAssistantBlade, {passive: true});
  document.addEventListener("keydown", (event) => {
    if (event.key === "Escape" && state.bladeOpen) setBladeOpen(false);
  });
  const thinking = $("#bladeThinking");
  // Off unless this browser chose otherwise ("" is the explicit "model default").
  try {
    const saved = localStorage.getItem(AD_THINKING_STORAGE_KEY);
    thinking.value = saved === null ? "none" : saved;
  } catch { /* private browsing, storage disabled */ }
  if (thinking.selectedIndex < 0) thinking.value = "none";
  thinking.addEventListener("change", () => {
    try { localStorage.setItem(AD_THINKING_STORAGE_KEY, thinking.value); }
    catch { /* optional storage */ }
  });
  positionAssistantBlade();
  renderAssistantChat();
}

/* ==========================================================================
   Boot
   ========================================================================== */

async function boot() {
  wireChrome();
  wireAssistantBlade();

  try {
    state.info = await API.info();
    state.models = state.info.models || [];
    state.tts = (state.info.tts && state.info.tts.engines) || [];
  } catch (err) {
    toast(`Cannot reach the server: ${err.message}`, "error");
    return;
  }

  renderBackendBadge();

  try {
    const { boards } = await API.listBoards();
    state.boards = boards;
    if (!boards.length) {
      const { slug, board } = await API.createBoard("My first storyboard");
      state.boards = [{ slug, name: board.name, shots: 0 }];
      setBoard(slug, board);
      return;
    }
    const remembered = lastOpenedSlug();
    if (remembered && boards.some((b) => b.slug === remembered)) {
      await openBoard(remembered);
    } else {
      // Nothing remembered (first visit, cleared storage, or the last
      // project is gone) — ask rather than guess which one to show.
      renderBoardPicker();
      await openDialog();
    }
  } catch (err) {
    toast(`Could not load storyboards: ${err.message}`, "error");
  }
}

function renderBackendBadge() {
  const b = state.info.backend;
  const box = $("#backendBadge");
  box.textContent = `${b.label}${b.healthy ? "" : " — unavailable"}`;
  box.dataset.healthy = String(b.healthy);
  box.title = b.healthy ? state.info.workspace : b.message;
  if (!b.healthy) toast(b.message, "error");

  // Ref2VA is used automatically, so its absence always matters. FL2VA is
  // dormant (never auto-selected) so a workspace without that checkpoint
  // should not be warned about a model nothing will ever request. Krea is
  // optional and reports its own problem when Create Stills is used. Wan
  // only matters when it is the selected video engine — a board that has
  // never opted into it should not be warned about a model it will never
  // render with.
  const requiredModels = [STORYBOARD_MODEL];
  const engineDefault = state.board && state.board.defaults && state.board.defaults.model;
  if (engineDefault === "wan-i2v" || engineDefault === "ltx-2.5") {
    requiredModels.push(engineDefault);
  }
  const unavailable = state.models.filter(
    (m) => requiredModels.includes(m.id) && !m.available
  );
  if (unavailable.length) {
    toast(
      `${unavailable.length} model(s) not ready: ` +
        unavailable.map((m) => m.id).join(", "),
      "warn"
    );
  }
}

async function openBoard(slug) {
  const res = await API.getBoard(slug);
  setBoard(slug, res.board, res.stale);
}

// Remembered per browser, not per project: which storyboard to reopen next
// time this page loads. Deliberately not sent to the server — "last opened"
// is a fact about this browser tab, not about the project.
const LAST_OPENED_KEY = "storyboardToVideo.lastOpenedSlug";

function rememberLastOpened(slug) {
  try {
    localStorage.setItem(LAST_OPENED_KEY, slug);
  } catch {
    // Private browsing or storage disabled — reopening the same project
    // next time is a convenience, not something worth failing over.
  }
}

function lastOpenedSlug() {
  try {
    return localStorage.getItem(LAST_OPENED_KEY) || null;
  } catch {
    return null;
  }
}

function setBoard(slug, board, stale) {
  state.slug = slug;
  state.board = board;
  rememberLastOpened(slug);
  // Belongs to the board being installed, so switching boards cannot leave
  // the previous one's "changed since render" marks on screen.
  state.stale = stale || { shots: {}, final: "" };
  state.selectedId = board.shots.length ? board.shots[0].id : null;
  state.scrollOnLoad = true;        // the first status poll may find a render to go to
  state.followRender = true;
  state.dirty = false;
  $("#saveState").textContent = "saved";
  render();
  if (state.bladeOpen) renderAssistantChat();
  refreshStatus();
}

/* ==========================================================================
   Chrome (header + rail controls)
   ========================================================================== */

/* The mechanical half of starting a render: check/auto-prepare dialogue,
   save, and queue it. Shared by the header Render button, a single shot's
   "Render this shot" button, and Storyboard AD's start_render action, so a
   render proposed in chat goes through exactly the same checks as one
   clicked in the UI. Throws (rather than failing silently) when a blocker
   needs manual attention, so a caller that cannot show its own dialog —
   the chat path — still surfaces that the render did not start. */
async function runStartRender(shotIds) {
  const targets = shotIds && shotIds.length
    ? shotIds.map((id) => shotById(id)).filter(Boolean)
    : shots();
  const blockers = targets
    .map((raw) => ({ raw, issue: dialogueReadiness(raw) }))
    .filter((entry) => entry.issue && entry.issue.blocking !== false);
  const manualBlockers = blockers.filter((entry) => !canAutoPrepareDialogue(entry.raw));
  if (manualBlockers.length) {
    showRenderDialogueBlocker(manualBlockers);
    throw new Error("Some shots need dialogue prepared manually before rendering.");
  }
  if (blockers.length) await prepareDialogueRecordings(blockers);
  snapshotRenderedPrompts(targets);
  await saveNow();
  state.status = await API.render(state.slug, shotIds && shotIds.length ? shotIds : undefined, state.board);
  state.awaitingBatch = true;
  state.followRender = true;
  startPolling();
  render();
}

/* Auto-refine, started from Storyboard AD's refine_shot card. The loop runs on
   the server and only ever renders beside the shot; refreshStatus feeds its
   progress into the chat (syncRefineTurn). */
async function runRefine(action) {
  await saveNow();
  state.status = await API.refine(state.slug, action.shotId, {
    requirement: action.requirement,
    maxAttempts: action.maxAttempts,
    checks: action.checks || [],
    draft: action.draft !== false,
    thinking: $("#bladeThinking").value || "none",
    service: (currentLLM() || {}).id,
  }, state.board);
  state.awaitingBatch = true;
  startPolling();
  render();
}

async function runStopRender() {
  state.status = await API.stop();
  render();
}

async function runAssembleNow() {
  // The server assembles from the board on disk and then saves that copy back
  // with the new finalVideo, so a cut setting still waiting on the save timer
  // would be both ignored by this cut and overwritten after it.
  await Promise.allSettled([...state.pendingSaves]);
  if (state.dirty) await saveNow();
  const res = await API.assemble(state.slug);
  if (res.started) {
    // Upscaling: the render queue assembles it, so follow it like a render.
    state.status = res.status;
    state.awaitingBatch = true;
    startPolling();
    render();
    return res;
  }
  takeStale(res);
  state.board.finalVideo = res.finalVideo;
  render();
  return res;
}

function wireChrome() {
  $("#btnRender").addEventListener("click", async () => {
    const btn = $("#btnRender");
    btn.disabled = true;
    let started = false;
    try {
      await runStartRender();
      started = true;
    } catch (err) {
      toast(err.message, "error");
    } finally {
      if (!started) {
        state.dialoguePreparing = false;
        btn.disabled = false;
      }
    }
  });

  $("#btnAssemble").addEventListener("click", async () => {
    const btn = $("#btnAssemble");
    btn.disabled = true;
    const was = btn.textContent;
    btn.textContent = "assembling…";
    try {
      const res = await runAssembleNow();
      if (res.started) {
        toast(upscaleAI() || upscaleSeedVR2() ? "Upscaling any scenes not done yet, then assembling — progress is under Final video."
                          : "Assembling in the background. Follow progress under Final video.");
        return;
      }
      const f = res.finalVideo;
      toast(
        f.partial
          ? `Assembled ${f.parts.length} clip(s), but ${f.missing.length} shot(s) are not rendered.`
          : `Assembled ${f.parts.length} clip(s) — ${f.seconds}s.`,
        f.partial ? "warn" : "info"
      );
    } catch (err) {
      toast(`Could not assemble: ${err.message}`, "error");
    } finally {
      btn.textContent = was;
      btn.disabled = false;
    }
  });

  $("#btnStop").addEventListener("click", async () => {
    try {
      await runStopRender();
      toast("Stopping — waiting for the current shot to wind down.");
    } catch (err) {
      toast(err.message, "error");
    }
  });

  $("#btnNewBoard").addEventListener("click", async () => {
    const name = await ask({ title: "New storyboard", message: "Name for the new storyboard:",
                             input: "Untitled storyboard", okLabel: "Create" });
    if (!name) return;
    const { slug, board } = await API.createBoard(name);
    state.boards.unshift({ slug, name: board.name, shots: 0 });
    setBoard(slug, board);
    renderBoardPicker();
  });

  $("#btnSettings").addEventListener("click", openSettings);
  $("#projName").addEventListener("input", () => {
    const v = $("#projName").value.trim();
    $("#btnRename").disabled = !v || !state.board || v === state.board.name;
    paintProjPath();
  });
  $("#projName").addEventListener("keydown", (e) => {
    if (e.key === "Enter") {
      e.preventDefault();
      renameProject();
    }
  });
  $("#btnRename").addEventListener("click", renameProject);
  $("#btnDeleteBoard").addEventListener("click", deleteProject);
  $("#btnSaveDataDir").addEventListener("click", saveDataDirAndRestart);
  $("#btnSaveArchiveDir").addEventListener("click", saveArchiveDir);
  $("#btnArchiveProject").addEventListener("click", archiveProject);
  $("#backendSelect").addEventListener("change", paintBackendButton);
  $("#btnSaveBackend").addEventListener("click", saveBackendAndRestart);
  // Saved as soon as you leave the field or press Enter — no Save button.
  $("#searchUrlInput").addEventListener("change", saveSearchUrl);

  $("#settingsClose").addEventListener("click", () => {
    $("#settings").hidden = true;
  });
  // Click the backdrop, or press Escape, to close — same as the other dialogs.
  $("#settings").addEventListener("click", (e) => {
    if (e.target === $("#settings")) $("#settings").hidden = true;
  });
  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape" && !$("#settings").hidden) $("#settings").hidden = true;
    if (e.key === "Escape" && !$("#versionsDialog").hidden) closeVersionsDialog();
    if (e.key === "Escape" && !$("#helpDialog").hidden) $("#helpDialog").hidden = true;
    if (e.key === "Escape" && !$("#troubleDialog").hidden && $("#seedDialog").hidden) closeTroubleshooting();
  });

  // The logo doubles as a reference card for shot vocabulary used nowhere
  // else in the UI — there is no other place in the app to look this up.
  $("#btnHelp").addEventListener("click", () => {
    $("#helpDialog").hidden = false;
    $("#helpTabFraming").focus();
  });
  $("#sortBoards").addEventListener("click", () => {
    state.alphabeticalBoards = true;
    renderBoardPicker();
  });
  const helpTabs = [...document.querySelectorAll(".help-tab")];
  function activateHelpTab(tab) {
    helpTabs.forEach((item) => {
      const selected = item === tab;
      item.setAttribute("aria-selected", String(selected));
      item.tabIndex = selected ? 0 : -1;
      document.getElementById(item.getAttribute("aria-controls")).hidden = !selected;
    });
    tab.focus();
  }
  helpTabs.forEach((tab, index) => {
    tab.addEventListener("click", () => activateHelpTab(tab));
    tab.addEventListener("keydown", (event) => {
      let nextIndex;
      if (event.key === "ArrowRight") nextIndex = (index + 1) % helpTabs.length;
      else if (event.key === "ArrowLeft") nextIndex = (index - 1 + helpTabs.length) % helpTabs.length;
      else if (event.key === "Home") nextIndex = 0;
      else if (event.key === "End") nextIndex = helpTabs.length - 1;
      else return;
      event.preventDefault();
      activateHelpTab(helpTabs[nextIndex]);
    });
  });
  document.querySelectorAll(".help-copy").forEach((button) => {
    button.addEventListener("click", async () => {
      const direction = button.closest(".help-example")?.querySelector("code")?.textContent?.trim();
      if (!direction) return;
      try {
        await navigator.clipboard.writeText(direction);
        button.textContent = "Copied";
        window.setTimeout(() => { button.textContent = "Copy direction"; }, 1600);
      } catch {
        button.textContent = "Clipboard unavailable";
        window.setTimeout(() => { button.textContent = "Copy direction"; }, 2000);
      }
    });
  });
  $("#helpClose").addEventListener("click", () => {
    $("#helpDialog").hidden = true;
  });
  $("#helpDialog").addEventListener("click", (e) => {
    if (e.target === $("#helpDialog")) $("#helpDialog").hidden = true;
  });

  // Export: one button, two downloads. Both are a ZIP of the project folder;
  // "All" includes the rendered video, "Setup" leaves it out.
  {
    const menu = $("#exportMenu");
    const btn = $("#btnExport");
    const close = () => {
      menu.hidden = true;
      btn.setAttribute("aria-expanded", "false");
      document.removeEventListener("click", onDoc, true);
      document.removeEventListener("keydown", onKey, true);
    };
    const onDoc = (e) => { if (!$("#exportWrap").contains(e.target)) close(); };
    const onKey = (e) => { if (e.key === "Escape") close(); };
    btn.addEventListener("click", () => {
      if (!menu.hidden) { close(); return; }
      menu.hidden = false;
      btn.setAttribute("aria-expanded", "true");
      document.addEventListener("click", onDoc, true);
      document.addEventListener("keydown", onKey, true);
    });
    const download = (all) => {
      close();
      if (state.slug) window.location.href = API.exportZipUrl(state.slug, all);
    };
    $("#btnExportAll").addEventListener("click", () => download(true));
    $("#btnExportSetup").addEventListener("click", () => download(false));
  }
  $("#troubleClose").addEventListener("click", closeTroubleshooting);
  $("#troubleDialog").addEventListener("click", (e) => {
    if (e.target === $("#troubleDialog")) closeTroubleshooting();
  });
  $("#versionsClose").addEventListener("click", closeVersionsDialog);
  $("#versionsDialog").addEventListener("click", (e) => {
    if (e.target === $("#versionsDialog")) closeVersionsDialog();
  });
  $("#versionsPlayAll").addEventListener("click", () => {
    const vids = [...$("#versionsGrid").querySelectorAll("video")];
    vids.forEach((v) => { v.pause(); v.currentTime = 0; });
    vids.forEach((v) => v.play().catch(() => {}));
  });
  $("#versionsPauseAll").addEventListener("click", () => {
    $("#versionsGrid").querySelectorAll("video").forEach((v) => v.pause());
  });
  $("#seedClose").addEventListener("click", closeSeedDialog);
  $("#seedDialog").addEventListener("click", (e) => {
    if (e.target === $("#seedDialog")) closeSeedDialog();
  });
  $("#seedDelete").addEventListener("click", deleteSeedTakes);
  $("#seedPlayAll").addEventListener("click", () => {
    const vids = [...$("#seedGrid").querySelectorAll("video")];
    vids.forEach((v) => { v.pause(); v.currentTime = 0; });
    vids.forEach((v) => v.play().catch(() => {}));
  });
  $("#seedStop").addEventListener("click", async () => {
    const btn = $("#seedStop");
    btn.disabled = true;
    btn.textContent = "Stopping…";
    try {
      await runStopRender();
      paintSeedDialog(true);
    } catch (err) {
      toast(err.message, "error");
      btn.disabled = false;
      btn.textContent = "■ Stop rendering";
    }
  });
  $("#seedPauseAll").addEventListener("click", () => {
    $("#seedGrid").querySelectorAll("video").forEach((v) => v.pause());
  });


  $("#btnOpen").addEventListener("click", openDialog);
  $("#openClose").addEventListener("click", () => ($("#openDialog").hidden = true));
  $("#openDialog").addEventListener("click", (e) => {
    if (e.target === $("#openDialog")) $("#openDialog").hidden = true;
  });
  $("#openElsewhere").addEventListener("click", () => $("#importFile").click());
  $("#importFile").addEventListener("change", async (e) => {
    const file = e.target.files[0];
    e.target.value = "";
    if (!file) return;
    try {
      const board = JSON.parse(await file.text());
      const { slug, board: saved } = await API.importBoard(board, board.name);
      state.boards = (await API.listBoards()).boards;
      setBoard(slug, saved);
      renderBoardPicker();
      $("#openDialog").hidden = true;
      toast(
        `Copied in “${saved.name}” as a new project. Renders stay with the ` +
          `original — this copy has none.`,
        "warn"
      );
    } catch (err) {
      toast(`Could not read that board file: ${err.message}`, "error");
    }
  });

  $("#btnBatchRender").addEventListener("click", openBatchDialog);
  wireBatchDragDialog();
  $("#batchClose").addEventListener("click", () => ($("#batchDialog").hidden = true));
  $("#batchDialog").addEventListener("click", (e) => {
    if (e.target === $("#batchDialog")) $("#batchDialog").hidden = true;
  });
  $("#batchStart").addEventListener("click", startProjectBatch);

  $("#boardPicker").addEventListener("change", async (e) => {
    await saveNow();
    await openBoard(e.target.value);
    renderBoardPicker();
  });

  setupFieldEditor();

  $("#videoRecreation").addEventListener("change", (e) => {
    state.board.videoRecreation = e.target.checked;
    markDirty();
    render();
  });

  $("#soundscapeInShots").addEventListener("change", (e) => {
    state.board.soundscapeInShots = e.target.checked;
    markDirty();
    render();
  });

  $("#addCharacter").addEventListener("click", () => editCharacter(null));

  $("#projAspect").addEventListener("change", (e) => {
    if (!needBoard()) return;
    // Preserve the quality tier when rotating/changing shape. Comparing the
    // short edge works for both landscape and portrait; comparing width would
    // jump a 544p landscape project to the largest portrait canvas.
    const opts = resolutionsByAspect()[e.target.value] || [];
    if (!opts.length) return;
    const [cw, ch] = projectResolution().split("x").map(Number);
    const currentShort = Math.min(cw, ch);
    const closest = opts.reduce((best, r) =>
      Math.abs(Math.min(...r.split("x").map(Number)) - currentShort) <
      Math.abs(Math.min(...best.split("x").map(Number)) - currentShort)
        ? r
        : best
    );
    state.board.defaults.resolution = closest;
    markDirty();
    render();
  });

  $("#projResolution").addEventListener("change", (e) => {
    if (!needBoard()) return;
    state.board.defaults.resolution = e.target.value;
    markDirty();
    render();
  });

  $("#videoEngine").addEventListener("change", (e) => {
    if (!needBoard()) return;
    const modelId = e.target.value || undefined;
    state.board.defaults.model = modelId;
    // Steps is a single project-wide field, not per-engine, and each
    // engine's useful range is wildly different (H3 is guidance-distilled,
    // 8 steps; Wan is not, wants ~40) -- so switching engines has to move
    // it, or it silently stays at whatever the PREVIOUS engine wanted,
    // which for H3 -> Wan means an unusably-low step count and for
    // Wan -> H3 means a pointlessly slow one.
    const cap = modelCap(modelId || STORYBOARD_MODEL);
    if (cap) state.board.defaults.steps = cap.defaultSteps;
    markDirty();
    render();
  });

  $("#draftToggle").addEventListener("change", (e) => {
    if (!needBoard()) return;
    const d = state.board.defaults;
    d.draft = e.target.checked;
    // A project that never chose a draft quality starts with Rough.
    if (d.draft && d.halfTurbo == null && !d.detailedDraft && state.info?.backend?.id === "h3c") d.halfTurbo = true;
    markDirty();
    render();
  });

  $("#draftQuality").addEventListener("change", (e) => {
    if (!needBoard()) return;
    state.board.defaults.halfTurbo = e.target.value === "rough";
    state.board.defaults.detailedDraft = e.target.value === "detailed";
    markDirty();
    render();
  });

  $("#stillsSize").addEventListener("change", (e) => {
    if (!needBoard()) return;
    state.board.defaults.stillsSize = e.target.value;
    markDirty();
    render();
  });

  $("#stillsStyle").addEventListener("change", (e) => {
    if (!needBoard()) return;
    state.board.defaults.stillsStyle = e.target.value;
    markDirty();
  });

  $("#stillsEngine").addEventListener("change", (e) => {
    if (e.target.value === "") return openStillsEditor("");
    if (!needBoard()) return;
    state.board.defaults.stillsEngine = e.target.value;
    markDirty();
    paintStillsEngineManager();
  });

  // Blank means automatic (steps) / random (seed): stored as 0.
  const stillsNumber = (id, key, parse) => {
    $(id).addEventListener("input", (e) => {
      if (!needBoard({ quiet: true })) return;
      const v = e.target.value.trim();
      state.board.defaults[key] = v === "" ? 0 : parse(v);
      markDirty();
    });
    $(id).addEventListener("change", () => render());
  };
  stillsNumber("#stillsSteps", "stillsSteps", (v) => Math.min(50, Math.max(1, parseInt(v, 10) || 0)));
  stillsNumber("#stillsSeed", "stillsSeed", (v) => Math.max(0, parseInt(v, 10) || 0));
  $("#stillsSeedNote").addEventListener("click", (e) => {
    const seed = e.target.dataset && e.target.dataset.seed;
    if (!seed || !needBoard()) return;
    state.board.defaults.stillsSeed = Number(seed);
    markDirty();
    render();
  });

  // A machine setting, not a board one: saved server-side, never markDirty().
  $("#stillsModel").addEventListener("change", async (e) => {
    const sel = e.target;
    try {
      const r = await API.setMfluxModel(sel.dataset.engine, sel.value);
      if (r.mflux && state.info) state.info.mflux = r.mflux;
    } catch (err) {
      toast(err.message, "error");
    }
    render();
  });

  $("#llmService").addEventListener("change", (e) => {
    if (e.target.value === "") return openLlmEditor("");
    if (!needBoard()) return;
    state.board.defaults.llm = e.target.value;
    markDirty();
    paintLlmServiceManager();
  });
  $("#ttsEngine").addEventListener("change", (e) => {
    if (e.target.value === "") return openTtsEditor("");
    if (!needBoard()) return;
    state.board.defaults.tts = e.target.value;
    markDirty();
    paintTtsServiceManager();
  });

  $("#defSteps").addEventListener("input", (e) => {
    if (!needBoard({ quiet: true })) return;
    state.board.defaults.steps = Number(e.target.value);
    markDirty();
  });
  // The default only seeds new shots; each existing shot keeps its own
  // steps. Once the value settles (spinner clicks fire one change each),
  // offer to apply it to every scene too.
  let stepsPromptTimer = null;
  $("#defSteps").addEventListener("change", (e) => {
    clearTimeout(stepsPromptTimer);
    stepsPromptTimer = setTimeout(async () => {
      const steps = Number(e.target.value);
      // Locked scenes keep the steps they were rendered at.
      const all = shots().filter((s) => !s.locked);
      if (!steps || !all.some((s) => s.steps !== steps)) return;
      const n = all.length;
      if (!(await ask({
        title: "Steps for every scene", okLabel: "Update scenes", cancelLabel: "Keep their own",
        message: `Also set ${steps} steps on all ${n} unlocked scene${n === 1 ? "" : "s"}?\n\n` +
          "Update scenes changes every unlocked scene (locked ones keep theirs). Keep their own " +
          "leaves each scene's steps as they are; the new default applies to scenes you add.",
      }))) return;
      for (const s of all) s.steps = steps;
      markDirty();
      render();
    }, 600);
  });

  window.addEventListener("beforeunload", (e) => {
    if (state.dirty) {
      e.preventDefault();
      e.returnValue = "";
    }
  });
}

function renderBoardPicker() {
  const sel = $("#boardPicker");
  sel.innerHTML = "";
  displayedBoards(state.boards, state.alphabeticalBoards).forEach((b) => {
    const o = el("option", null, `${b.name} (${b.shots})`);
    o.value = b.slug;
    if (b.slug === state.slug) o.selected = true;
    sel.appendChild(o);
  });
}

/* ==========================================================================
   Open
   ========================================================================== */

/* This was "Import", which was the wrong verb and cost a real project: picking
   your own board's storyboard.json made a *second* project from it, carrying
   the shot list but none of the renders, while its references still pointed
   back into the original folder. Opening a board should open it, in place.
   Copying one in from elsewhere is still available, and now says what it does. */
async function openDialog() {
  const host = $("#openList");
  $("#openDialog").hidden = false;
  host.innerHTML = "";
  host.appendChild(el("div", "empty-state", "loading…"));
  try {
    state.boards = (await API.listBoards()).boards;
  } catch (err) {
    host.innerHTML = "";
    host.appendChild(el("div", "empty-state", `Could not list storyboards: ${err.message}`));
    return;
  }
  paintOpenList();
}

function paintOpenList() {
  const host = $("#openList");
  host.innerHTML = "";
  if (!state.boards.length) {
    host.appendChild(el("div", "empty-state", "No storyboards yet — use New."));
    paintOpenArchived(host);
    return;
  }
  // Two projects can carry the same name, so the row has to say what each one
  // actually holds and where it is.
  const names = state.boards.reduce((a, b) => ((a[b.name] = (a[b.name] || 0) + 1), a), {});

  displayedBoards(state.boards, state.alphabeticalBoards).forEach((b) => {
    const row = el("div", "open-row");
    if (b.slug === state.slug) row.classList.add("current");

    const main = el("div", "open-main");
    const title = el("div", "open-name");
    title.appendChild(el("span", null, b.name));
    if (b.slug === state.slug) title.appendChild(el("span", "open-tag", "open now"));
    if (names[b.name] > 1) {
      title.appendChild(
        el("span", b.rendered ? "open-tag" : "open-tag warn",
           b.rendered ? `${b.rendered} rendered` : "no renders")
      );
    }
    main.appendChild(title);
    main.appendChild(
      el("div", "open-meta",
         `${b.shots} shot${b.shots === 1 ? "" : "s"} · ` +
         `${b.rendered} rendered · ${relTime(b.updatedAt)}`)
    );
    main.appendChild(el("div", "open-path", b.configPath || `${b.slug}/storyboard.json`));
    row.appendChild(main);

    const act = el("button", "btn btn-sm", b.slug === state.slug ? "Reload" : "Open");
    act.addEventListener("click", async (e) => {
      e.stopPropagation();
      act.disabled = true;
      act.textContent = "opening…";
      try {
        await saveNow();
        await openBoard(b.slug);
        renderBoardPicker();
        $("#openDialog").hidden = true;
      } catch (err) {
        toast(`Could not open: ${err.message}`, "error");
        act.disabled = false;
        act.textContent = "Open";
      }
    });
    row.appendChild(act);
    row.addEventListener("click", () => act.click());
    host.appendChild(row);
  });
  paintOpenArchived(host);
}

/* ==========================================================================
   Batch Render — several projects, one after another, each with its own
   saved settings. Meant for setting a night's worth of renders going at
   once rather than babysitting "Render all" project by project.
   ========================================================================== */

async function openBatchDialog() {
  const host = $("#batchList");
  $("#batchDialog").hidden = false;
  host.innerHTML = "";
  host.appendChild(el("div", "empty-state", "loading…"));
  try {
    state.boards = (await API.listBoards()).boards;
  } catch (err) {
    host.innerHTML = "";
    host.appendChild(el("div", "empty-state", `Could not list storyboards: ${err.message}`));
    return;
  }
  if (!state.batchSelection) state.batchSelection = new Set();
  if (!state.batchOrder) state.batchOrder = [];
  // Prune any selection/order left over from projects that no longer exist,
  // then append any new ones at the end so a fresh board always shows up.
  const known = new Set(state.boards.map((b) => b.slug));
  [...state.batchSelection].forEach((slug) => {
    if (!known.has(slug)) state.batchSelection.delete(slug);
  });
  state.batchOrder = state.batchOrder.filter((slug) => known.has(slug));
  state.boards.forEach((b) => {
    if (!state.batchOrder.includes(b.slug)) state.batchOrder.push(b.slug);
  });
  paintBatchList();
}

function paintBatchList() {
  const host = $("#batchList");
  host.innerHTML = "";
  if (!state.boards.length) {
    host.appendChild(el("div", "empty-state", "No storyboards yet — use New."));
    return;
  }
  const bySlug = new Map(state.boards.map((b) => [b.slug, b]));
  state.batchOrder.forEach((slug, i) => {
    const b = bySlug.get(slug);
    if (!b) return;
    const row = el("div", "open-row batch-row");
    row.dataset.slug = b.slug;
    row.draggable = true;
    row.appendChild(el("span", "batch-num", String(i + 1)));

    const main = el("div", "open-main");

    const titleRow = el("label", "batch-row-label");
    const cb = el("input");
    cb.type = "checkbox";
    cb.checked = state.batchSelection.has(b.slug);
    cb.addEventListener("change", () => {
      if (cb.checked) state.batchSelection.add(b.slug);
      else state.batchSelection.delete(b.slug);
    });
    titleRow.appendChild(cb);
    const title = el("div", "open-name");
    title.appendChild(el("span", null, b.name));
    if (b.slug === state.slug) title.appendChild(el("span", "open-tag", "open now"));
    titleRow.appendChild(title);
    main.appendChild(titleRow);

    main.appendChild(
      el("div", "open-meta",
         `${b.shots} shot${b.shots === 1 ? "" : "s"} · ` +
         `${b.rendered} rendered · ${relTime(b.updatedAt)}`)
    );
    row.appendChild(main);
    row.addEventListener("click", (e) => {
      // The label ticks the box by itself; doing it here too undid it.
      if (e.target.closest("label")) return;
      cb.checked = !cb.checked;
      cb.dispatchEvent(new Event("change"));
    });
    wireBatchDrag(row);
    host.appendChild(row);
  });
}

/* Dragging a project moves its row as you go, so the list always shows the
   order a drop would give. Handled for the whole dialog rather than per row:
   the gaps between rows, and the space above and below them, count too. */
let batchDragRow = null;

function numberBatchRows() {
  $("#batchList").querySelectorAll(".batch-num").forEach((n, i) => (n.textContent = String(i + 1)));
}

function wireBatchDrag(row) {
  row.addEventListener("dragstart", (e) => {
    batchDragRow = row;
    e.dataTransfer.effectAllowed = "move";
    e.dataTransfer.setData("text/plain", row.dataset.slug);
    // After the browser has taken its picture of the row to drag.
    setTimeout(() => { if (batchDragRow === row) row.classList.add("dragging"); }, 0);
  });
  row.addEventListener("dragend", () => {
    row.classList.remove("dragging");
    // Still set: it was not dropped here (Escape, or let go outside).
    if (batchDragRow) paintBatchList();
    batchDragRow = null;
  });
}

function wireBatchDragDialog() {
  const dialog = $("#batchDialog");
  const list = $("#batchList");
  dialog.addEventListener("dragover", (e) => {
    if (!batchDragRow) return;
    e.preventDefault();
    e.dataTransfer.dropEffect = "move";
    const box = list.getBoundingClientRect();
    if (e.clientY < box.top + 32) list.scrollTop -= 12;
    else if (e.clientY > box.bottom - 32) list.scrollTop += 12;
    const next = [...list.querySelectorAll(".batch-row")]
      .find((row) => row !== batchDragRow && !dropAfter(row, "y", e)) || null;
    if (batchDragRow.nextElementSibling === next) return;
    list.insertBefore(batchDragRow, next);
    numberBatchRows();
  });
  dialog.addEventListener("drop", (e) => {
    if (!batchDragRow) return;
    e.preventDefault();
    batchDragRow = null;
    state.batchOrder = [...list.querySelectorAll(".batch-row")].map((row) => row.dataset.slug);
  });
}

async function startProjectBatch() {
  const order = state.batchOrder || [];
  const slugs = order.filter((slug) => state.batchSelection && state.batchSelection.has(slug));
  if (!slugs.length) {
    toast("Select at least one project first.", "warn");
    return;
  }
  const btn = $("#batchStart");
  btn.disabled = true;
  try {
    await saveNow();
    state.status = await API.renderBatch(slugs);
    $("#batchDialog").hidden = true;
    state.awaitingBatch = true;
    startPolling();
    render();
    toast(`Batch started — ${slugs.length} project(s) queued.`, "info");
  } catch (err) {
    toast(err.message, "error");
  } finally {
    btn.disabled = false;
  }
}

function relTime(ts) {
  if (!ts) return "unknown";
  const secs = Math.max(0, Date.now() / 1000 - ts);
  if (secs < 90) return "just now";
  const mins = Math.round(secs / 60);
  if (mins < 60) return `${mins} min ago`;
  const hrs = Math.round(mins / 60);
  if (hrs < 24) return `${hrs} hour${hrs === 1 ? "" : "s"} ago`;
  const days = Math.round(hrs / 24);
  return `${days} day${days === 1 ? "" : "s"} ago`;
}

/* ==========================================================================
   Project name
   ========================================================================== */

/* The name field is filled when the dialog opens rather than on every render,
   so a repaint mid-render can never overwrite what you are typing. */
function openSettings() {
  // With no project loaded (the Open dialog was dismissed at startup) the
  // Project pane has nothing to rename and the per-project panes have nothing
  // to change, so a typed name or choice would be silently dropped.
  if (!state.board) {
    toast("Open or create a project first — use Open or New.", "warn");
    return;
  }
  $("#projName").value = state.board ? state.board.name : "";
  paintProjPath();
  $("#btnRename").disabled = true;
  $("#btnDeleteBoard").disabled = !state.board || state.deletingBoard;
  paintDataDir();
  paintArchive();
  paintBackend();
  paintSearchUrl();
  initializeSettingsTabs();
  paintLlmServiceManager();
  paintTtsServiceManager();
  paintStillsEngineManager();
  renderSoundtrackSettings();
  refreshSoundtrackStatus();
  renderTitleOverlaySettings();
  renderVideoFilterSettings();
  renderYouTubeExportSettings();
  $("#settings").hidden = false;
  // Downloads finish while the app is open, so re-read what mflux has cached.
  API.info().then((i) => {
    if (state.info) {
      state.info.mflux = i.mflux || [];
      if (i.models) {
        state.models = i.models;
        $("#videoEngine").replaceChildren();
        delete $("#videoEngine").dataset.built;
      }
      render();
    }
  }).catch(() => {});
}

function initializeSettingsTabs() {
  const body = $(".settings-body");
  const panes = Object.fromEntries([...body.querySelectorAll("[data-settings-pane]")]
    .map((p) => [p.dataset.settingsPane, p]));
  body.querySelectorAll("section").forEach((section) => {
    const title = (section.querySelector(".card-heading-title")?.textContent || "").trim();
    let tab = "general";
    if (/Clip settings|Draft mode|Assembly filter/i.test(title)) tab = "video";
    if (/Title overlay|YouTube export/i.test(title)) tab = "publishing";
    if (/Audio settings/i.test(title)) tab = "audio";
    if (/Create Image/i.test(title)) tab = "image";
    if (/^Soundtrack$/i.test(title)) tab = "soundtrack";
    panes[tab].appendChild(section);
  });
  document.querySelectorAll("[data-settings-tab]").forEach((button) => {
    button.onclick = () => {
      const active = button.dataset.settingsTab;
      document.querySelectorAll("[data-settings-tab]").forEach((b) => {
        const selected = b === button;
        b.classList.toggle("active", selected);
        b.setAttribute("aria-selected", String(selected));
      });
      Object.entries(panes).forEach(([name, pane]) => pane.classList.toggle("active", name === active));
    };
  });
  $("#btnStartLlm").onclick = () => startLocalService("llm", $("#llmService").value);
  $("#btnStartTts").onclick = () => startLocalService("tts", $("#ttsEngine").value);
  $("#btnNewLlmService").onclick = () => openLlmEditor("");
  $("#btnEditLlmService").onclick = () => {
    const id = $("#llmService").value;
    // Servers started before service definitions were sent can't be edited
    // from here; saving without them would drop the other services.
    if (!llmConfigs().some((c) => c.id === id)) {
      return toast("Restart the Storyboard server to edit this service.", "warn");
    }
    openLlmEditor(id);
  };
  $("#btnSaveLlmService").onclick = saveLlmServiceFromForm;
  $("#llmCtx").oninput = (e) => {
    e.target.dataset.touched = "1";
    $("#llmCtxValue").textContent = fmtCtx(CTX_STOPS[e.target.value]);
  };
  $("#btnCancelLlmService").onclick = () => paintLlmServiceManager();
  $("#btnDeleteLlmService").onclick = deleteLlmService;
  $("#llmServiceAuth").onchange = (e) => { $("#llmServiceKeyWrap").hidden = !e.target.checked; };
  $("#llmServiceKind").onchange = onLlmKindChange;
  $("#btnNewTtsService").onclick = () => openTtsEditor("");
  $("#btnEditTtsService").onclick = () => {
    const id = $("#ttsEngine").value;
    // Servers started before engine definitions were sent can't be edited
    // from here; saving without them would drop the other engines.
    if (!ttsConfigs().some((c) => c.id === id)) {
      return toast("Restart the Storyboard server to edit this engine.", "warn");
    }
    openTtsEditor(id);
  };
  $("#btnSaveTtsService").onclick = saveTtsServiceFromForm;
  $("#btnCancelTtsService").onclick = () => paintTtsServiceManager();
  $("#btnDeleteTtsService").onclick = deleteTtsService;
  $("#ttsServiceKind").onchange = onTtsKindChange;
  $("#btnNewStillsEngine").onclick = () => openStillsEditor("");
  $("#btnEditStillsEngine").onclick = () => {
    const id = $("#stillsEngine").value;
    if (!mfluxConfigs().some((c) => c.id === id)) {
      return toast("Restart the Storyboard server to edit this engine.", "warn");
    }
    openStillsEditor(id);
  };
  $("#btnSaveStillsEngine").onclick = saveStillsEngineFromForm;
  $("#btnCancelStillsEngine").onclick = () => paintStillsEngineManager();
  $("#btnDeleteStillsEngine").onclick = deleteStillsEngine;
  $("#stillsEngPreset").onchange = onStillsPresetChange;
  $("#stillsEngModel").oninput = paintStillsEngineHelp;
  $("#llmServiceUrl").oninput = paintLlmKindHelp;
}

/* What each service type needs: its usual URL, whether it is a cloud API
   (and so needs a key), and where to find a model name that server accepts.
   Kept in step with KNOWN_KINDS / KIND_DEFAULT_URLS in server/llm.py. */
const LLM_KINDS = {
  "ollama": { url: "http://localhost:11434", model: "llama3.1:8b",
    urlHelp: "Where Ollama listens — http://localhost:11434 on this Mac, or http://&lt;ip&gt;:11434 for another machine.",
    modelHelp: "Run <code>ollama list</code> on the machine running Ollama and copy the NAME column exactly, tag included (e.g. <code>llama3.1:8b</code>). Get new models with <code>ollama pull &lt;name&gt;</code>." },
  "lmstudio": { url: "http://localhost:1234", model: "qwen2.5-7b-instruct",
    urlHelp: "Start the server in LM Studio's Developer tab — it listens on port 1234 by default. /v1 is added automatically.",
    modelHelp: "In LM Studio, load the model and copy its API identifier from the Developer tab (e.g. <code>qwen2.5-7b-instruct</code>). Every name the server accepts is listed at {models}." },
  "openai": { url: "", model: "model id",
    urlHelp: "The server's base address, e.g. http://localhost:8080. /v1 is added automatically.",
    modelHelp: "Must match an <code>id</code> listed at {models}. llama.cpp uses its <code>--alias</code> (or the model file name), vLLM its <code>--served-model-name</code>, mlx_lm.server the model path." },
  "openai-api": { cloud: true, url: "https://api.openai.com/v1", model: "gpt-5-mini",
    keyUrl: "https://platform.openai.com/api-keys",
    modelHelp: "An OpenAI model ID from <a href=\"https://platform.openai.com/docs/models\" target=\"_blank\" rel=\"noopener\">platform.openai.com/docs/models</a>, e.g. <code>gpt-5-mini</code>." },
  "anthropic": { cloud: true, url: "https://api.anthropic.com", model: "claude-opus-5",
    keyUrl: "https://console.anthropic.com/settings/keys",
    modelHelp: "A Claude model ID from <a href=\"https://docs.anthropic.com/en/docs/about-claude/models\" target=\"_blank\" rel=\"noopener\">Anthropic's model list</a>, e.g. <code>claude-opus-5</code> or <code>claude-haiku-4-5</code>. Needs the <code>anthropic</code> Python package on the Storyboard server." },
  "gemini": { cloud: true, url: "https://generativelanguage.googleapis.com/v1beta/openai", model: "gemini-2.5-flash",
    keyUrl: "https://aistudio.google.com/apikey",
    modelHelp: "A Gemini model ID from <a href=\"https://ai.google.dev/gemini-api/docs/models\" target=\"_blank\" rel=\"noopener\">ai.google.dev/gemini-api/docs/models</a>, e.g. <code>gemini-2.5-flash</code>." },
  "openrouter": { cloud: true, url: "https://openrouter.ai/api/v1", model: "meta-llama/llama-3.3-70b-instruct",
    keyUrl: "https://openrouter.ai/keys",
    modelHelp: "The <code>provider/model</code> ID shown on <a href=\"https://openrouter.ai/models\" target=\"_blank\" rel=\"noopener\">openrouter.ai/models</a>, e.g. <code>meta-llama/llama-3.3-70b-instruct</code>." },
  "groq": { cloud: true, url: "https://api.groq.com/openai/v1", model: "llama-3.3-70b-versatile",
    keyUrl: "https://console.groq.com/keys",
    modelHelp: "A model ID from <a href=\"https://console.groq.com/docs/models\" target=\"_blank\" rel=\"noopener\">console.groq.com/docs/models</a>, e.g. <code>llama-3.3-70b-versatile</code>." },
  "mistral": { cloud: true, url: "https://api.mistral.ai/v1", model: "mistral-small-latest",
    keyUrl: "https://console.mistral.ai/api-keys",
    modelHelp: "A model ID from <a href=\"https://docs.mistral.ai/getting-started/models/\" target=\"_blank\" rel=\"noopener\">Mistral's model list</a>, e.g. <code>mistral-small-latest</code>." },
};

function escapeHtml(text) {
  return String(text).replace(/[&<>"']/g, (c) =>
    ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c]);
}

// Refresh the URL / model / key help for the chosen type. {models} becomes a
// link to the server's own model list, built from the URL as typed.
function paintLlmKindHelp() {
  const info = LLM_KINDS[$("#llmServiceKind").value] || LLM_KINDS.openai;
  const url = ($("#llmServiceUrl").value.trim() || info.url).replace(/\/+$/, "");
  $("#llmServiceUrl").placeholder = info.url || "http://localhost:8080";
  $("#llmServiceModel").placeholder = `e.g. ${info.model}`;
  $("#llmServiceUrlNote").innerHTML = info.cloud
    ? "Filled in for you — only change it if you use a proxy or a regional endpoint."
    : info.urlHelp;
  let modelsLink = "the server's <code>/v1/models</code> page";
  if (/^https?:\/\//.test(url)) {
    const list = /\/v\d+[a-z]*(\/openai)?$/.test(url) ? `${url}/models` : `${url}/v1/models`;
    modelsLink = `<a href="${escapeHtml(list)}" target="_blank" rel="noopener">${escapeHtml(list)}</a>`;
  }
  $("#llmServiceModelNote").innerHTML = info.modelHelp.replace("{models}", modelsLink) +
    " The name must match exactly — the tag next to the dropdown turns Online once the server finds it.";
  $("#llmServiceKeyHelp").innerHTML = info.keyUrl
    ? `Get a key at <a href="${info.keyUrl}" target="_blank" rel="noopener">${info.keyUrl.replace(/^https:\/\//, "")}</a>.`
    : "";
}

// Switching type: swap in the new type's usual URL unless you typed your own,
// and switch on the API key for cloud services.
// Off unless the service says otherwise. Claude reads it as an effort level.
function paintLlmThinking(service) {
  $("#llmThinking").value = service?.thinking || "none";
  $("#llmThinkingNote").textContent = $("#llmServiceKind").value === "anthropic"
    ? "Sets Claude's effort. Models before Claude 4.6 don't support it, and newer Claude models always think a little, so None leaves them at their default."
    : "Thinking can improve rewrites and AD replies, but each request takes longer — on a local model, often minutes at High. Models that can't think ignore it.";
}

function onLlmKindChange() {
  const info = LLM_KINDS[$("#llmServiceKind").value] || {};
  const urlInput = $("#llmServiceUrl");
  const defaults = Object.values(LLM_KINDS).map((k) => k.url);
  if (!urlInput.value.trim() || defaults.includes(urlInput.value.trim())) urlInput.value = info.url || "";
  if (info.cloud) {
    $("#llmServiceAuth").checked = true;
    $("#llmServiceKeyWrap").hidden = false;
  }
  paintLlmKindHelp();
  const editing = $("#llmEditor").dataset.editing;
  paintLlmThinking({ thinking: $("#llmThinking").value });
  paintLlmCtxField(llmConfigs().find((c) => c.id === editing));
}

/* LLM services share one dropdown with prompt rewriting: picking a service
   uses it for this project. "Edit" opens the chosen service's definition in
   the editor below; "+ Add" opens the same editor blank. */
function llmConfigs() {
  return (state.info?.llm?.configs || []).filter((s) => s.id !== "none");
}

function llmAddingNew() {
  const editor = $("#llmEditor");
  return !!editor && !editor.hidden && !editor.dataset.editing;
}

// Close the editor, dropping any unsaved "New service…" draft, and repaint
// the dropdown.
function paintLlmServiceManager() {
  const sel = $("#llmService");
  if (!sel) return;
  const editor = $("#llmEditor");
  editor.hidden = true;
  editor.dataset.editing = "";
  sel.querySelector("option[value='']")?.remove();
  render();
}

// The context window belongs to the service (llm-services.json). Evenly spaced
// stops, so the ticks under the full-width slider are too; the small sizes a
// board actually needs would bunch up on a linear scale.
const CTX_STOPS = [4096, 8192, 12288, 16384, 24576, 32768, 49152, 65536, 98304, 131072, 196608, 262144];
const CTX_DEFAULT = 8192;
const CTX_NEW_SERVICE = 32768; // the AD chat's prompt for a big board runs ~24K
const fmtCtx = (n) => `${Math.round(Number(n) / 1024)}K tokens`;
const ctxStopIndex = (n) => CTX_STOPS.reduce(
  (best, v, i) => (Math.abs(v - n) < Math.abs(CTX_STOPS[best] - n) ? i : best), 0);

function paintCtxTicks() {
  const ticks = $("#llmCtxTicks");
  if (ticks.childElementCount) return;
  const last = CTX_STOPS.length - 1;
  CTX_STOPS.forEach((v, i) => {
    const t = el("span", "ctx-tick");
    t.style.setProperty("--f", i / last);
    // Every stop gets a tick; only the round sizes are labelled.
    if (Math.log2(v / 1024) % 1 === 0) { t.classList.add("ctx-tick-major"); t.dataset.l = `${v / 1024}K`; }
    ticks.append(t);
  });
}

// Shown only for Ollama, the one kind that takes the window per request.
function paintLlmCtxField(service) {
  const field = $("#llmCtxField");
  field.hidden = $("#llmServiceKind").value !== "ollama";
  if (field.hidden) return;
  paintCtxTicks();
  const slider = $("#llmCtx");
  const value = service?.numCtx || (service ? CTX_DEFAULT : CTX_NEW_SERVICE);
  slider.value = ctxStopIndex(value);
  // An off-scale value already saved is only replaced if the slider is moved.
  slider.dataset.touched = "";
  $("#llmCtxValue").textContent = fmtCtx(service?.numCtx || value);
}

function openLlmEditor(id) {
  const adding = id === "";
  const service = llmConfigs().find((s) => s.id === id);
  const status = (state.info?.llm?.services || []).find((s) => s.id === id);
  const editor = $("#llmEditor");
  if (!service && !adding) {
    editor.hidden = true;
    editor.dataset.editing = "";
    return;
  }
  editor.hidden = false;
  editor.dataset.editing = service ? service.id : "";
  $("#llmEditorTitle").textContent = service ? `Edit “${service.label}”` : "New service";
  $("#llmServiceLabel").value = service?.label || "";
  $("#llmServiceKind").value = !service ? "ollama"
    : service.kind === "openai-compatible" ? "openai"
    : LLM_KINDS[service.kind] ? service.kind : "openai";
  $("#llmServiceUrl").value = service?.url || "";
  $("#llmServiceModel").value = service?.model || "";
  $("#llmServiceAuth").checked = !!service?.requiresKey;
  $("#llmServiceKeyWrap").hidden = !service?.requiresKey;
  $("#llmServiceKey").value = "";
  $("#btnDeleteLlmService").hidden = !service;
  $("#btnSaveLlmService").textContent = service ? "Save changes" : "Add service";
  if (adding) $("#llmServiceUrl").value = LLM_KINDS.ollama.url;
  paintLlmKindHelp();
  paintLlmThinking(service);
  paintLlmCtxField(service);

  // Where the key comes from — never the key itself.
  const keyInput = $("#llmServiceKey");
  const keyNote = $("#llmServiceKeyNote");
  const envName = status?.keyEnv ? `$${status.keyEnv}` : "";
  keyInput.placeholder = status?.keySource === "settings"
    ? "A key is saved — paste a new one to replace it" : "Paste the API key";
  keyNote.className = "field-note";
  if (status?.keySource === "settings") {
    keyNote.textContent = "Using the key saved on this Mac (server-config.json, readable only by you).";
  } else if (status?.keySource === "env") {
    keyNote.textContent = `Using ${envName} from the environment. A key saved here takes priority.`;
  } else if (status?.keySource === "file") {
    keyNote.textContent = "Using a plain-text apiKey from llm-services.json — saving it here is safer and takes priority.";
    keyNote.className = "field-warn";
  } else {
    keyNote.textContent = envName ? `Paste a key, or set ${envName} before starting Storyboard.` : "";
  }
  if (adding) {
    // Stand-in entry so the dropdown says what is being edited.
    const sel = $("#llmService");
    let draft = sel.querySelector("option[value='']");
    if (!draft) { draft = el("option", null, "New service…"); draft.value = ""; sel.prepend(draft); }
    sel.value = "";
    $("#llmStatus").hidden = true;
    $("#btnStartLlm").hidden = true;
    $("#llmNote").textContent = "Fill in the details, then Add service.";
    $("#llmNote").className = "field-note";
    $("#llmServiceLabel").focus();
  }
}

/* Start buttons beside the Offline chips. The server decides which services
   it can launch (server/services.py: Qwen3-TTS and Ollama on this Mac); after
   starting one, health is re-read until it answers. Qwen3-TTS loads two
   models before it listens, so that can take a minute or more. */
const serviceStarting = new Set();
const startableIds = (group) => ((state.info && state.info.startable) || {})[group] || [];

function paintStartButton(button, group, svc) {
  const starting = !!svc && serviceStarting.has(`${group}:${svc.id}`);
  button.hidden = !svc || svc.id === "none" || (svc.healthy && !starting) ||
    !startableIds(group).includes(svc.id);
  button.disabled = starting;
  button.textContent = starting ? "Starting…" : "Start";
}

async function startLocalService(group, id) {
  const key = `${group}:${id}`;
  if (!id || serviceStarting.has(key)) return;
  const list = () => (group === "tts" ? state.info.tts.engines : state.info.llm.services) || [];
  const label = (list().find((s) => s.id === id) || {}).label || id;
  serviceStarting.add(key);
  render();
  let started;
  try {
    started = await API.startService(group, id);
  } catch (err) {
    serviceStarting.delete(key);
    render();
    return toast(err.message, "error");
  }
  const deadline = Date.now() + 180000;
  let healthy = false;
  while (!healthy && Date.now() < deadline) {
    await new Promise((resolve) => setTimeout(resolve, 3000));
    try {
      const info = await API.info();
      state.info.tts = info.tts;
      state.tts = info.tts.engines;
      state.info.llm = info.llm;
      state.info.startable = info.startable;
      healthy = !!(list().find((s) => s.id === id) || {}).healthy;
    } catch {
      // The server is busy or restarting; try again on the next tick.
    }
  }
  serviceStarting.delete(key);
  render();
  if (healthy) toast(`${label} is running.`, "info");
  else toast(`${label} did not come online within 3 minutes — see ${started.log}`, "error");
}

/* Speech engines use the same pattern as LLM services: the dropdown picks
   this project's engine, "Edit" opens the chosen engine's definition from
   tts-services.json, "+ Add" opens the same fields blank. Kept in step with
   KNOWN_KINDS in server/tts/__init__.py. */
const TTS_KINDS = {
  "qwen3-clone": { url: "http://127.0.0.1:8790",
    help: "Clones each character's voice from their reference clip, and can transcribe clips. Runs as a separate server — see vendor/README.md.",
    urlHelp: "Start it with <code>vendor/start-qwen3-tts.sh</code>; it listens on port 8790. It binds 127.0.0.1, so for another machine start it with <code>--host 0.0.0.0</code> and use <code>http://&lt;that-machine&gt;:8790</code>, or tunnel with <code>ssh -L 8790:127.0.0.1:8790 &lt;host&gt;</code>." },
  "plain-sherpa": { url: "http://127.0.0.1:3000",
    help: "One fixed voice, no cloning — any server that answers <code>POST /api/tts</code> with a WAV, such as a sherpa-onnx VITS voice.",
    urlHelp: "The server's base address; Storyboard calls <code>&lt;url&gt;/api/tts</code>." },
  "vpipe-moss": { url: "",
    help: "Runs MOSS-TTS 8B on this Mac through vpipe and clones each character's voice from their reference clip. No server needed — the model must be prepared in the vpipe workspace (setup/prepare-moss-tts.vpipeline)." },
};

function ttsConfigs() {
  return (state.info?.tts?.configs || []).filter((s) => s.id !== "none");
}

function ttsAddingNew() {
  const editor = $("#ttsEditor");
  return !!editor && !editor.hidden && !editor.dataset.editing;
}

function paintTtsServiceManager() {
  const sel = $("#ttsEngine");
  if (!sel) return;
  const editor = $("#ttsEditor");
  editor.hidden = true;
  editor.dataset.editing = "";
  sel.querySelector("option[value='']")?.remove();
  render();
}

function paintTtsKindHelp() {
  const info = TTS_KINDS[$("#ttsServiceKind").value] || TTS_KINDS["qwen3-clone"];
  $("#ttsServiceKindNote").innerHTML = info.help;
  $("#ttsServiceUrlWrap").hidden = !info.url;
  $("#ttsServiceUrl").placeholder = info.url;
  $("#ttsServiceUrlNote").innerHTML = info.urlHelp || "";
}

// Switching type swaps in its usual URL unless you typed your own.
function onTtsKindChange() {
  const info = TTS_KINDS[$("#ttsServiceKind").value] || {};
  const urlInput = $("#ttsServiceUrl");
  const defaults = Object.values(TTS_KINDS).map((k) => k.url);
  if (!urlInput.value.trim() || defaults.includes(urlInput.value.trim())) urlInput.value = info.url || "";
  paintTtsKindHelp();
}

function openTtsEditor(id) {
  const adding = id === "";
  const service = ttsConfigs().find((s) => s.id === id);
  const editor = $("#ttsEditor");
  if (!service && !adding) {
    editor.hidden = true;
    editor.dataset.editing = "";
    return;
  }
  editor.hidden = false;
  editor.dataset.editing = service ? service.id : "";
  $("#ttsEditorTitle").textContent = service ? `Edit “${service.label}”` : "New speech engine";
  const kind = TTS_KINDS[service?.kind] ? service.kind : "qwen3-clone";
  $("#ttsServiceLabel").value = service?.label || "";
  $("#ttsServiceKind").value = kind;
  $("#ttsServiceUrl").value = service ? service.url || "" : TTS_KINDS[kind].url;
  $("#btnDeleteTtsService").hidden = !service;
  $("#btnSaveTtsService").textContent = service ? "Save changes" : "Add engine";
  paintTtsKindHelp();
  if (adding) {
    const sel = $("#ttsEngine");
    let draft = sel.querySelector("option[value='']");
    if (!draft) { draft = el("option", null, "New speech engine…"); draft.value = ""; sel.prepend(draft); }
    sel.value = "";
    $("#ttsStatus").hidden = true;
    $("#btnStartTts").hidden = true;
    $("#ttsNote").textContent = "Fill in the details, then Add engine.";
    $("#ttsNote").className = "field-note";
    $("#ttsServiceLabel").focus();
  }
}

async function applyTtsServices(entries) {
  const result = await API.setTtsServices(entries);
  state.info.tts.engines = result.engines;
  state.info.tts.configs = result.configs;
  state.tts = result.engines;
  $("#ttsEngine").dataset.built = "";
  return result;
}

async function saveTtsServiceFromForm() {
  const button = $("#btnSaveTtsService");
  const editing = $("#ttsEditor").dataset.editing || "";
  const label = $("#ttsServiceLabel").value.trim();
  const kind = $("#ttsServiceKind").value;
  const url = TTS_KINDS[kind]?.url ? $("#ttsServiceUrl").value.trim() : "";
  if (!label || (TTS_KINDS[kind]?.url && !url)) return toast("Enter a name and server URL.", "warn");
  const others = ttsConfigs().filter((s) => s.id !== editing);
  let id = editing;
  if (!id) {
    const base = label.toLowerCase().replace(/[^a-z0-9]+/g, "-").replace(/^-|-$/g, "") || "engine";
    id = base;
    for (let n = 2; others.some((s) => s.id === id) || id === "none"; n++) id = `${base}-${n}`;
  }
  // An edited engine keeps its place in the list; a new one goes last.
  const entry = { id, label, kind, url };
  const entries = ttsConfigs().map((s) => (s.id === editing ? entry : { ...s }));
  if (!editing) entries.push(entry);
  button.disabled = true;
  try {
    await applyTtsServices(entries);
    setBoardDefault("tts", id);
    paintTtsServiceManager();
    toast(editing ? "Speech engine updated." : "Speech engine added.");
  } catch (err) { toast(err.message, "error"); }
  finally { button.disabled = false; }
}

async function deleteTtsService() {
  const id = $("#ttsEditor").dataset.editing;
  const service = ttsConfigs().find((s) => s.id === id);
  if (!service || !(await ask({ title: "Delete speech engine", danger: true, okLabel: "Delete",
                                message: `Delete the speech engine “${service.label}”?` }))) return;
  try {
    await applyTtsServices(ttsConfigs().filter((s) => s.id !== id).map((s) => ({ ...s })));
    if (state.board && (state.board.defaults.tts || "none") === id) {
      setBoardDefault("tts", "none");
    }
    paintTtsServiceManager();
    toast("Speech engine deleted.");
  } catch (err) { toast(err.message, "error"); }
}

/* mflux still engines, same pattern again: the Engine dropdown picks this
   project's still engine; "Edit" opens an mflux engine's definition from
   mflux-engines.json (built-in vpipe engines have none, so Edit is off for
   them); "+ Add" opens the same fields blank. Model names are mflux's own
   aliases (`mflux-generate --help`); steps are typical values, not mflux
   defaults — the CLI publishes none. */
const MFLUX_PRESETS = {
  "z-image-turbo": { label: "Z-Image Turbo", command: "mflux-generate-z-image-turbo", model: "z-image-turbo", steps: 8,
    note: "Fast, distilled model — good previews in about 8 steps." },
  "krea2": { label: "Krea-2 Turbo", command: "mflux-generate-krea2", model: "krea2", steps: 8,
    note: "Fast, distilled model — good previews in about 8 steps." },
  "flux2-klein-4b": { label: "FLUX.2 klein 4B", command: "mflux-generate-flux2", model: "flux2-klein-4b", steps: 4,
    note: "Small, distilled FLUX.2 — quick in about 4 steps." },
  "schnell": { label: "FLUX.1 schnell", command: "mflux-generate", model: "schnell", steps: 4,
    note: "Distilled FLUX.1 — about 4 steps." },
  "dev": { label: "FLUX.1 dev", command: "mflux-generate", model: "dev", steps: 20,
    note: "Higher quality but slower (about 20 steps). Gated on Hugging Face: accept its licence there and set HF_TOKEN before starting Storyboard." },
  "krea-dev": { label: "FLUX.1 Krea dev", command: "mflux-generate", model: "krea-dev", steps: 20,
    note: "Photographic FLUX.1 variant, about 20 steps. Gated on Hugging Face: accept its licence there and set HF_TOKEN." },
  "qwen-image": { label: "Qwen-Image", command: "mflux-generate-qwen", model: "qwen-image", steps: 20,
    note: "Large 20B model — strong prompt following, needs lots of memory; about 20 steps." },
  "qwen-image-edit": { label: "Qwen-Image Edit (uses references)", command: "mflux-generate-qwen-edit", model: "qwen-image-edit", steps: 20,
    note: "Takes the Start Ref, character portraits and shot references as images, so cast look like their portraits. Large 20B model — slow, needs lots of memory." },
  "custom": { label: "Custom…", note: "Any mflux generator and model — a Hugging Face repo or a local folder. Generators ending in -edit are given reference images; the rest use a Start Ref as a starting image." },
};
// --base-model choices for a checkpoint that isn't one of mflux's aliases.
const MFLUX_FAMILIES = ["z-image-turbo", "z-image", "krea2", "schnell", "dev", "krea-dev",
  "flux2-klein-4b", "flux2-klein-9b", "qwen", "fibo", "ernie-image-turbo", "ernie-image", "ideogram4"];

// What an mflux engine is given, by its reference mode (MfluxEngine.references).
function mfluxReferenceNote(mode) {
  if (mode === "edit") {
    return "Uses the shot's prompt, scene and cast descriptions, plus up to 3 reference " +
      "images: the Start Ref, the selected characters' portraits, then the shot's Reference images.";
  }
  if (mode === "img2img") {
    return "Uses the shot's prompt, scene and cast descriptions. A hand-picked Start Ref " +
      "seeds the image; this model can't take character portraits, so cast are described in words.";
  }
  return "Uses the shot's prompt, scene and cast descriptions only — no reference images.";
}

function mfluxConfigs() {
  return state.info?.mfluxConfigs || [];
}

function stillsAddingNew() {
  const editor = $("#stillsEditor");
  return !!editor && !editor.hidden && !editor.dataset.editing;
}

function paintStillsEngineManager() {
  const sel = $("#stillsEngine");
  if (!sel) return;
  const editor = $("#stillsEditor");
  editor.hidden = true;
  editor.dataset.editing = "";
  sel.querySelector("option[value='']")?.remove();
  render();
}

function presetFor(command, model) {
  return Object.keys(MFLUX_PRESETS).find((k) =>
    MFLUX_PRESETS[k].command === command && MFLUX_PRESETS[k].model === model) || "custom";
}

function paintStillsEngineHelp() {
  const preset = MFLUX_PRESETS[$("#stillsEngPreset").value] || MFLUX_PRESETS.custom;
  $("#stillsEngPresetNote").textContent = preset.note || "";
  const model = $("#stillsEngModel").value.trim();
  const custom = model.includes("/");
  $("#stillsEngBaseWrap").hidden = !custom;
  $("#stillsEngModelNote").innerHTML =
    "The command is one of mflux's generators (installed with <code>uv tool install mflux</code>; " +
    "run <code>ls ~/.local/bin | grep mflux-generate</code> to list them). The model is an mflux name such as " +
    "<code>z-image-turbo</code> or <code>schnell</code>, a Hugging Face repo (<code>org/name</code>), or a local " +
    "folder. mflux downloads it the first time you create stills; downloaded copies then appear in the " +
    "Model list below.";
}

function onStillsPresetChange() {
  const preset = MFLUX_PRESETS[$("#stillsEngPreset").value];
  if (preset && preset.command) {
    $("#stillsEngCommand").value = preset.command;
    $("#stillsEngModel").value = preset.model;
    $("#stillsEngSteps").value = preset.steps;
  }
  // A name filled in from the previous preset follows the new one; a name
  // you typed yourself is left alone.
  const labelInput = $("#stillsEngLabel");
  const current = labelInput.value.trim();
  if (!current || current === labelInput.dataset.auto) {
    labelInput.value = preset && preset.command ? `${preset.label} via mflux` : "";
    labelInput.dataset.auto = labelInput.value;
  }
  paintStillsEngineHelp();
}

function openStillsEditor(id) {
  const adding = id === "";
  const engine = mfluxConfigs().find((e) => e.id === id);
  const editor = $("#stillsEditor");
  if (!engine && !adding) {
    editor.hidden = true;
    editor.dataset.editing = "";
    return;
  }
  const presetSel = $("#stillsEngPreset");
  if (!presetSel.options.length) {
    Object.entries(MFLUX_PRESETS).forEach(([k, p]) => {
      const o = el("option", null, p.label); o.value = k; presetSel.appendChild(o);
    });
    MFLUX_FAMILIES.forEach((f) => {
      const o = el("option", null, f); o.value = f; $("#stillsEngBase").appendChild(o);
    });
  }
  editor.hidden = false;
  editor.dataset.editing = engine ? engine.id : "";
  $("#stillsEditorTitle").textContent = engine ? `Edit “${engine.label}”` : "New mflux engine";
  const start = engine || { ...MFLUX_PRESETS["z-image-turbo"], label: "", quantize: 8 };
  $("#stillsEngLabel").value = engine ? engine.label || "" : "";
  $("#stillsEngLabel").dataset.auto = "";
  $("#stillsEngCommand").value = start.command || "";
  $("#stillsEngModel").value = start.model || "";
  $("#stillsEngSteps").value = start.steps || 8;
  $("#stillsEngQuantize").value = start.quantize ? String(start.quantize) : "";
  $("#stillsEngBase").value = engine?.baseModel || "z-image-turbo";
  presetSel.value = presetFor(start.command, start.model);
  $("#btnDeleteStillsEngine").hidden = !engine;
  $("#btnSaveStillsEngine").textContent = engine ? "Save changes" : "Add engine";
  paintStillsEngineHelp();
  if (adding) {
    const sel = $("#stillsEngine");
    let draft = sel.querySelector("option[value='']");
    if (!draft) { draft = el("option", null, "New mflux engine…"); draft.value = ""; sel.prepend(draft); }
    sel.value = "";
    $("#stillsStatus").hidden = true;
    $("#stillsModelWrap").hidden = true;
    $("#stillsEngineNote").textContent = "Pick a model family (or Custom), then Add engine.";
    $("#stillsEngineNote").className = "field-note";
    $("#stillsEngLabel").focus();
  }
}

async function applyMfluxEngines(entries) {
  const r = await API.setMfluxEngines(entries);
  state.info.models = r.models;
  state.models = r.models;
  state.info.mflux = r.mflux;
  state.info.mfluxConfigs = r.configs;
  $("#stillsEngine").dataset.built = "";
  return r;
}

async function saveStillsEngineFromForm() {
  const button = $("#btnSaveStillsEngine");
  const editing = $("#stillsEditor").dataset.editing || "";
  const label = $("#stillsEngLabel").value.trim();
  const command = $("#stillsEngCommand").value.trim();
  const model = $("#stillsEngModel").value.trim();
  const steps = Number($("#stillsEngSteps").value) || 8;
  const quantize = $("#stillsEngQuantize").value;
  if (!label || !command || !model) return toast("Enter a name, mflux command and model.", "warn");
  const taken = new Set([...state.models.map((m) => m.id), "auto", "none"]);
  let id = editing;
  if (!id) {
    const base = "mflux-" + (label.toLowerCase().replace(/[^a-z0-9]+/g, "-").replace(/^-|-$/g, "")
      .replace(/^mflux-/, "").replace(/-via-mflux$/, "") || "engine");
    id = base;
    for (let n = 2; taken.has(id); n++) id = `${base}-${n}`;
  }
  const entry = { id, label, command, model, steps, quantize: quantize ? Number(quantize) : null,
    baseModel: model.includes("/") ? $("#stillsEngBase").value : "" };
  // An edited engine keeps its place in the list; a new one goes last.
  const entries = mfluxConfigs().map((e) => (e.id === editing ? entry : { ...e }));
  if (!editing) entries.push(entry);
  button.disabled = true;
  try {
    await applyMfluxEngines(entries);
    setBoardDefault("stillsEngine", id);
    paintStillsEngineManager();
    toast(editing ? "Still engine updated." : "Still engine added.");
  } catch (err) { toast(err.message, "error"); }
  finally { button.disabled = false; }
}

async function deleteStillsEngine() {
  const id = $("#stillsEditor").dataset.editing;
  const engine = mfluxConfigs().find((e) => e.id === id);
  if (!engine || !(await ask({ title: "Delete still engine", danger: true, okLabel: "Delete",
                               message: `Delete the still engine “${engine.label}”?` }))) return;
  try {
    await applyMfluxEngines(mfluxConfigs().filter((e) => e.id !== id).map((e) => ({ ...e })));
    if (state.board && state.board.defaults.stillsEngine === id) {
      setBoardDefault("stillsEngine", "auto");
    }
    paintStillsEngineManager();
    toast("Still engine deleted.");
  } catch (err) { toast(err.message, "error"); }
}

async function applyLlmServices(entries) {
  const result = await API.setLlmServices(entries);
  state.info.llm.services = result.llm;
  state.info.llm.configs = result.configs;
  $("#llmService").dataset.built = "";
  return result;
}

async function saveLlmServiceFromForm() {
  const button = $("#btnSaveLlmService");
  const editing = $("#llmEditor").dataset.editing || "";
  const label = $("#llmServiceLabel").value.trim();
  const kind = $("#llmServiceKind").value;
  const url = $("#llmServiceUrl").value.trim();
  const model = $("#llmServiceModel").value.trim();
  const requiresKey = $("#llmServiceAuth").checked;
  const key = $("#llmServiceKey").value.trim();
  if (!label || !url || !model) return toast("Enter a name, server URL and model.", "warn");
  const others = llmConfigs().filter((s) => s.id !== editing);
  let id = editing;
  if (!id) {
    const base = label.toLowerCase().replace(/[^a-z0-9]+/g, "-").replace(/^-|-$/g, "") || "service";
    id = base;
    for (let n = 2; others.some((s) => s.id === id) || id === "none"; n++) id = `${base}-${n}`;
  }
  // An edited service keeps its place in the list; a new one goes last.
  const entry = { id, label, kind, url, model, requiresKey, thinking: $("#llmThinking").value };
  const ctx = $("#llmCtx");
  if (kind === "ollama" && (ctx.dataset.touched || !editing)) {
    entry.numCtx = CTX_STOPS[ctx.value];
  }
  const entries = llmConfigs().map((s) => (s.id === editing ? entry : { ...s }));
  if (!editing) entries.push(entry);
  button.disabled = true;
  try {
    await applyLlmServices(entries);
    // The service is on the server now. If anything below fails, a retry must
    // edit this entry, not add it a second time under a new id.
    $("#llmEditor").dataset.editing = id;
    if (requiresKey && key) {
      const r = await API.setLlmKey(id, key);
      if (r.llm) state.info.llm.services = r.llm;
    } else if (!requiresKey) {
      const r = await API.setLlmKey(id, "");
      if (r.llm) state.info.llm.services = r.llm;
    }
    setBoardDefault("llm", id);
    paintLlmServiceManager();
    toast(editing ? "LLM service updated." : "LLM service added.");
  } catch (err) { toast(err.message, "error"); }
  finally { button.disabled = false; }
}

async function deleteLlmService() {
  const id = $("#llmEditor").dataset.editing;
  const service = llmConfigs().find((s) => s.id === id);
  if (!service || !(await ask({ title: "Delete LLM service", danger: true, okLabel: "Delete",
                                message: `Delete the LLM service “${service.label}”?` }))) return;
  try {
    await applyLlmServices(llmConfigs().filter((s) => s.id !== id).map((s) => ({ ...s })));
    if (state.board && (state.board.defaults.llm || state.info.llm.default) === id) {
      setBoardDefault("llm", "none");
    }
    paintLlmServiceManager();
    toast("LLM service deleted.");
  } catch (err) { toast(err.message, "error"); }
}

function paintDataDir() {
  const info = state.info || {};
  $("#dataDirInput").value = info.dataDir || "";
  const warn = $("#dataDirWarn");
  const overridden = info.dataDirSource === "cli" || info.dataDirSource === "env";
  warn.textContent = overridden
    ? "This server was started with --data-dir or SBV_DATA_DIR set, which " +
      "always wins — saving a new folder here won't take effect until " +
      "that flag/variable is removed from however this server is launched."
    : "";
  warn.classList.toggle("field-warn", overridden);
}

/* Settings -> General -> Archive (server/archive.py). */
function sizeLabel(bytes) {
  const n = Number(bytes) || 0;
  if (n >= 1e9) return `${(n / 1e9).toFixed(1)} GB`;
  if (n >= 1e6) return `${Math.round(n / 1e6)} MB`;
  return `${Math.max(1, Math.round(n / 1e3))} KB`;
}

async function paintArchive() {
  const dir = (state.info && state.info.archiveDir) || "";
  $("#archiveDirInput").value = dir;
  $("#btnArchiveProject").disabled = !dir || !state.board || state.deletingBoard;
  const note = $("#archiveNote");
  note.replaceChildren();
  if (!dir) {
    note.textContent = "Choose an archive folder to turn on archiving.";
    return;
  }
  try {
    await API.archived();
  } catch (err) {
    note.appendChild(err.payload && err.payload.macosBlocked ? archiveAccessHelp(dir, err.payload.app)
      : el("div", "field-warn", `Couldn't read the archive folder: ${err.message}`));
  }
}

/* macOS refused the archive folder. It checks the app Storyboard was started
   from (Terminal, for start.sh), or Python itself when no app started it;
   the server says which (archive.access_app). */
function archiveAccessHelp(dir, app) {
  const name = (app && app.name) || "Terminal";
  const fromApp = !app || app.terminal;
  const box = el("div", "archive-access field-warn");
  box.appendChild(el("div", "", `macOS is blocking Storyboard from ${dir}. ` +
    (fromApp ? `Storyboard was started from ${name}, so ${name} needs access. ` : "") + "To allow it:"));
  const steps = el("ol", "archive-access-steps");
  for (const text of [
    `Click Open the macOS setting. System Settings opens at Full Disk Access, and a Finder window shows ${name}.`,
    `Turn ${name} on in the Full Disk Access list. If it isn't listed, drag it in from that Finder window. ` +
      "macOS asks for your password.",
    fromApp
      ? `Quit ${name} (⌘Q) and open it again; it only picks up the access when it starts. Then start ` +
        "Storyboard from it again: cd ~/Projects/ai-diffusers/storyboard && ./start.sh --restart --lan"
      : "Click Restart Storyboard.",
  ]) steps.appendChild(el("li", "", text));
  box.appendChild(steps);
  const row = el("div", "rename-row");
  const open = el("button", "btn btn-sm", "Open the macOS setting");
  open.type = "button";
  open.addEventListener("click", async () => {
    try {
      await API.allowArchiveAccess();
    } catch (err) {
      toast(err.message, "error");
    }
  });
  const restart = el("button", "btn btn-sm", "Restart Storyboard");
  restart.type = "button";
  restart.addEventListener("click", async () => {
    restart.disabled = true;
    try {
      await API.restartServer();
      await reloadWhenServerIsBack();
    } catch (err) {
      toast(`Could not restart: ${err.message}`, "error");
      restart.disabled = false;
    }
  });
  row.append(open);
  if (!fromApp) row.append(restart);
  box.appendChild(row);
  return box;
}

/* The bar under the Archive button while files copy. `what` is "Archiving"
   or "Restoring"; event is a progress event from server/archive.py, or null
   to hide the bar. */
function showArchiveProgress(what, name, event) {
  const box = $("#archiveProgress");
  box.hidden = !event;
  if (!event) return;
  const { text, pct } = archiveProgressLabel(what, name, event);
  $("#archiveProgressText").textContent = text;
  $("#archiveProgressFill").style.width = `${pct}%`;
}

function archiveProgressLabel(what, name, event) {
  let text;
  let pct = 100;
  if (event.stage === "removing") {
    text = `${what} “${name}”: copied and checked; removing the project folder…`;
  } else if (!event.files) {
    pct = 0;
    text = `${what} “${name}”: starting…`;
  } else {
    pct = event.totalBytes ? Math.floor((100 * event.bytes) / event.totalBytes) : 0;
    text = `${what} “${name}”: copying and checking file ${event.file} of ${event.files} ` +
           `(${sizeLabel(event.totalBytes / 2)} in all) · ${pct}%`;
  }
  return { text, pct };
}

async function saveArchiveDir() {
  const path = $("#archiveDirInput").value.trim();
  const btn = $("#btnSaveArchiveDir");
  btn.disabled = true;
  try {
    const r = await API.setArchiveDir(path);
    state.info.archiveDir = r.archiveDir || "";
    toast(r.archiveDir ? `Archive folder saved: ${r.archiveDir}` : "Archive folder cleared.");
    paintArchive();
  } catch (err) {
    toast(`Archive folder not saved: ${err.message}`, "error");
  } finally {
    btn.disabled = false;
  }
}

async function archiveProject() {
  if (!state.board || state.deletingBoard) return;
  const { board, slug } = state;
  if (boardBusyReason() || state.status?.projectBatch?.active) {
    toast("Wait for rendering to finish before archiving a project.", "warn");
    return;
  }
  const btn = $("#btnArchiveProject");
  btn.disabled = true;
  try {
    await saveNow();
    const plan = await API.archivePlan(slug);
    const dropped = Object.entries(plan.droppedByFolder || {})
      .slice(0, 4).map(([k, v]) => `${k} ${sizeLabel(v)}`).join(", ");
    const typed = await ask({ title: "Archive project", okLabel: "Archive", danger: true, input: "",
      placeholder: board.name, message:
      `Archive “${board.name}” to ${plan.archiveDir}?\n\n` +
      `Kept (${plan.keptFiles} files, ${sizeLabel(plan.keptBytes)}): the board, references, sound, ` +
      `spoken dialogue, notes and scripts, final.mp4, and each rendered scene's clip and upscale.\n\n` +
      `Deleted for good (${plan.droppedFiles} files, frees ${sizeLabel(plan.freedBytes)}): the scenes' ` +
      `other frames, upscale+raw mixes, takes, other cut versions and media in work/` +
      `${dropped ? ` (${dropped})` : ""}.\n\n` +
      `The project leaves the projects list; it is listed under Open, where Restore brings it back.\n\n` +
      `Type the exact project name to continue:` });
    if (typed === null) return;
    if (typed !== board.name) {
      toast("Name did not match. Nothing was archived.", "warn");
      return;
    }
    state.deletingBoard = true;
    clearTimeout(state.saveTimer);
    await Promise.allSettled([...state.pendingSaves]);
    showArchiveProgress("Archiving", board.name, { stage: "copying", file: 0, files: plan.keptFiles,
                                                   bytes: 0, totalBytes: 2 * plan.keptBytes });
    const r = await API.archiveProject(slug, typed, (e) => showArchiveProgress("Archiving", board.name, e));
    showArchiveProgress("Archiving", board.name, null);
    stopPolling();
    state.slug = null;
    state.board = null;
    state.dirty = false;
    try { localStorage.removeItem(LAST_OPENED_KEY); } catch { /* optional storage */ }
    clearPersistedChat(slug);
    await ask({ title: "Archived", alert: true,
                message: `Archived “${board.name}” to ${r.archive}.\n\n${r.kept} files kept ` +
                         `(${sizeLabel(r.keptBytes)}); ${sizeLabel(r.freedBytes)} freed.` });
    window.location.reload();
  } catch (err) {
    state.deletingBoard = false;
    showArchiveProgress("Archiving", board.name, null);
    toast(`Archive failed: ${err.message}`, "error");
  } finally {
    btn.disabled = !state.board || state.deletingBoard;
  }
}

/* Restore an archived project from the Open dialog, with its progress shown
   in its own row; the restored project then appears in the list above. */
async function restoreArchived(item, row, btn) {
  if (!(await ask({ title: "Restore project", okLabel: "Restore",
                    message: `Restore “${item.name}” to the projects folder?\n\nScenes that were rendered ` +
                             `come back rendered, with their upscales; final.mp4 is kept. Upscale+raw ` +
                             `mixes are remade at the next assembly.` }))) return;
  for (const b of $("#openList").querySelectorAll(".open-row.archived button")) b.disabled = true;
  const label = el("div", "open-meta");
  const track = el("div", "progress-track");
  const fill = el("div", "progress-fill");
  fill.style.width = "0%";
  track.appendChild(fill);
  row.querySelector(".open-main").append(label, track);
  const show = (event) => {
    const { text, pct } = archiveProgressLabel("Restoring", item.name, event);
    label.textContent = text;
    fill.style.width = `${pct}%`;
  };
  show({ stage: "copying", file: 0, files: 0 });
  try {
    const r = await API.restoreArchived(item.folder, show);
    const unlocked = r.unlocked && r.unlocked.length
      ? ` Unlocked scene${r.unlocked.length === 1 ? "" : "s"} ${r.unlocked.join(", ")} so they can render.` : "";
    const redo = r.reset.length ? ` ${r.reset.length} scene(s) need rendering.` : "";
    toast(`Restored “${r.name}”.${redo}${unlocked}`);
    await openDialog();
    renderBoardPicker();
  } catch (err) {
    label.remove();
    track.remove();
    for (const b of $("#openList").querySelectorAll(".open-row.archived button")) b.disabled = false;
    toast(`Restore failed: ${err.message}`, "error");
  }
}

/* The Open dialog's "Archived" section, under the projects. Says nothing
   when no archive folder is set. */
async function paintOpenArchived(host) {
  const dir = (state.info && state.info.archiveDir) || "";
  if (!dir) return;
  // The list can be repainted while this waits; only the latest paint adds.
  const ticket = String((Number(host.dataset.archivePaint) || 0) + 1);
  host.dataset.archivePaint = ticket;
  let list;
  try {
    list = await API.archived();
  } catch (err) {
    if (host.dataset.archivePaint !== ticket) return;
    host.appendChild(el("div", "open-section", "Archived"));
    host.appendChild(el("div", "open-meta", err.payload && err.payload.macosBlocked
      ? "macOS is blocking the archive folder; see Settings → General → Archive."
      : `Couldn't read the archive folder: ${err.message}`));
    return;
  }
  if (host.dataset.archivePaint !== ticket || !list.projects.length) return;
  host.appendChild(el("div", "open-section", `Archived · ${list.archiveDir}`));
  for (const item of list.projects) {
    const row = el("div", "open-row archived");
    const main = el("div", "open-main");
    const title = el("div", "open-name");
    title.appendChild(el("span", null, item.name));
    title.appendChild(el("span", "open-tag", "archived"));
    main.appendChild(title);
    const when = (item.archivedAt || "").slice(0, 10);
    main.appendChild(el("div", "open-meta",
      `archived ${when || "?"} · ${sizeLabel(item.keptBytes)}` +
      `${item.freedBytes ? ` · ${sizeLabel(item.freedBytes)} of renders deleted` : ""}`));
    main.appendChild(el("div", "open-path", `${list.archiveDir}/${item.folder}`));
    row.appendChild(main);
    const btn = el("button", "btn btn-sm", "Restore");
    btn.type = "button";
    btn.addEventListener("click", () => restoreArchived(item, row, btn));
    row.appendChild(btn);
    host.appendChild(row);
  }
}

function paintBackend() {
  const current = (state.info && state.info.backend && state.info.backend.id) || "";
  const pick = $("#backendSelect");
  if ([...pick.options].some((o) => o.value === current)) pick.value = current;
  paintBackendButton();
}

function paintBackendButton() {
  const current = (state.info && state.info.backend && state.info.backend.id) || "";
  const chosen = $("#backendSelect").value;
  const unchanged = chosen === current;
  $("#btnSaveBackend").disabled = unchanged;
  $("#backendNote").textContent = unchanged
    ? `Running now: ${state.info.backend.label}.`
    : "Switching restarts the server. Shots already rendered keep their " +
      "clips, but the two engines' output can look different.";
}

/* After a restart request: poll until the server answers, then reload. */
async function reloadWhenServerIsBack() {
  const deadline = Date.now() + 30000;
  while (Date.now() < deadline) {
    await new Promise((res) => setTimeout(res, 700));
    try {
      await API.info();
      window.location.reload();
      return;
    } catch {
      // still restarting — keep polling
    }
  }
  toast("The server didn't come back within 30s — check the terminal it's " +
        "running in, then reload this page.", "error");
}

async function saveBackendAndRestart() {
  const choice = $("#backendSelect").value;
  if (!(await ask({ title: "Switch render engine", okLabel: "Switch and restart",
                    message: `Switch the render engine to ${choice} and restart the server ` +
                             `now?\n\nThis briefly drops every connection to this app.` }))) {
    return;
  }
  const btn = $("#btnSaveBackend");
  btn.disabled = true;
  const was = btn.textContent;
  try {
    btn.textContent = "saving…";
    await saveNow();
    const r = await API.setBackend(choice);
    if (r.overridden) {
      toast("Saved, but this server was started with SBV_BACKEND set, which " +
            "always wins — remove it from how the server is launched.", "error");
    }
    btn.textContent = "restarting…";
    await API.restartServer();
    await reloadWhenServerIsBack();
  } catch (err) {
    toast(`Could not switch the render engine: ${err.message}`, "error");
  } finally {
    btn.disabled = false;
    btn.textContent = was;
  }
}

function paintSearchUrl() {
  const search = (state.info && state.info.search) || {};
  $("#searchUrlInput").value = search.url || "";
  const warn = $("#searchUrlWarn");
  warn.textContent = search.overridden
    ? "This server was started with SBV_SEARCH_URL set, which always wins — " +
      "saving a URL here won't take effect until that variable is removed " +
      "from however this server is launched."
    : "";
  warn.classList.toggle("field-warn", !!search.overridden);
}

/** Mirror of the server's slugify, for previewing the folder a rename lands in. */
function slugify(name) {
  const s = (name || "").trim().toLowerCase().replace(/[^a-z0-9]+/g, "-")
    .replace(/^-+|-+$/g, "");
  return s.slice(0, 60) || "untitled";
}

function paintProjPath() {
  const typed = $("#projName").value.trim();
  const current = state.board ? state.board.name : "";
  const slug = typed && typed !== current ? slugify(typed) : state.slug;
  // Projects live under the data dir, not the vpipe workspace — those can
  // (and by default now do) differ.
  const root = (state.info && state.info.dataDir) || "<projects folder>";
  const note = $("#projPath");
  note.textContent = `${root}/${slug}/`;
  note.classList.toggle("field-warn", slug !== state.slug);
  if (slug !== state.slug) {
    note.textContent += "   ← the folder moves here";
  }
}

async function deleteProject() {
  if (!state.board || state.deletingBoard) return;
  const { board } = state;
  if (boardBusyReason()) {
    toast(boardBusyReason(), "warn");
    return;
  }
  const typed = await ask({ title: "Delete storyboard", okLabel: "Continue", danger: true, input: "",
    placeholder: board.name,
    message: `Delete storyboard “${board.name}”?\n\nThis removes its scene descriptions and settings. Rendered videos and reference files are kept.\n\nType the exact storyboard name to continue:` });
  if (typed === null) return;
  if (typed !== board.name) {
    toast("Name did not match. Nothing was deleted.", "warn");
    return;
  }
  if (!(await ask({ title: "Delete storyboard", okLabel: "Delete for good", danger: true,
                    message: `Permanently delete storyboard “${board.name}”?\n\nThis cannot be undone in the app. Videos and reference files will remain on disk.` }))) return;
  try {
    await deleteCurrentBoard(typed);
  } catch (err) {
    toast(`Delete failed: ${err.message}`, "error");
  }
}

function boardBusyReason() {
  return state.dialoguePreparing || state.status?.busy || state.status?.stills?.busy
    ? "Wait for rendering or dialogue preparation to finish before deleting a storyboard."
    : "";
}

/* Deletes the open board once the caller has confirmed it, then reloads the
   page. Shared by the Delete button and Storyboard AD's delete_board; throws
   rather than toasting, so each caller reports failure its own way. */
async function deleteCurrentBoard(confirmName) {
  if (boardBusyReason()) throw new Error(boardBusyReason());
  const { slug } = state;
  state.deletingBoard = true;
  const btn = $("#btnDeleteBoard");
  btn.disabled = true;
  clearTimeout(state.saveTimer);
  try {
    // Let already-sent saves finish before removing the board.
    await Promise.allSettled([...state.pendingSaves]);
    await API.deleteBoard(slug, confirmName);
    stopPolling();
    state.slug = null;
    state.board = null;
    state.dirty = false;
    try { localStorage.removeItem(LAST_OPENED_KEY); } catch { /* optional storage */ }
    clearPersistedChat(slug);
    window.location.reload();
  } catch (err) {
    state.deletingBoard = false;
    btn.disabled = false;
    if (state.dirty) markDirty();
    throw err;
  }
}

async function renameProject() {
  const name = $("#projName").value.trim();
  if (!name || !state.board || name === state.board.name) return;

  const btn = $("#btnRename");
  btn.disabled = true;
  const was = btn.textContent;
  btn.textContent = "renaming…";
  try {
    await renameCurrentBoard(name);
    toast(`Renamed to “${state.board.name}”.`);
  } catch (err) {
    toast(`Rename failed: ${err.message}`, "error");
    btn.disabled = false;
  } finally {
    btn.textContent = was;
  }
}

/* Shared by the Rename button and Storyboard AD's rename_board. */
async function renameCurrentBoard(name) {
  // Any unsaved edits must land first: the rename reloads the board from
  // disk, and would otherwise discard them.
  await saveNow();
  const oldSlug = state.slug;
  const r = await API.renameBoard(state.slug, name);
  state.slug = r.slug;
  state.board = r.board;
  rememberLastOpened(r.slug);
  // Renaming moves the project's folder, and the chat's storage key
  // follows it — otherwise a refresh would find no history under the new
  // slug and stale history sitting orphaned under the old one.
  if (r.slug !== oldSlug) {
    state.chats[r.slug] = state.chats[oldSlug] || loadPersistedChat(oldSlug);
    delete state.chats[oldSlug];
    persistChat(r.slug);
    clearPersistedChat(oldSlug);
  }
  state.boards = (await API.listBoards()).boards;
  state.sig = null;
  render();
  paintProjPath();
}

async function saveDataDirAndRestart() {
  const path = $("#dataDirInput").value.trim();
  if (!path) return;
  if (
    !(await ask({ title: "Change the projects folder", okLabel: "Save and restart", message:
      `Save "${path}" as the Storyboard data folder and restart the server ` +
        `now?\n\nThis briefly drops every connection to this app (any open ` +
        `tab). Projects are read directly from "${path}/". Existing project ` +
        `files are not moved automatically.` }))
  ) {
    return;
  }

  const btn = $("#btnSaveDataDir");
  btn.disabled = true;
  const was = btn.textContent;
  try {
    btn.textContent = "saving…";
    await API.setDataDir(path);
    btn.textContent = "restarting…";
    await API.restartServer();

    // The process is re-exec'ing itself: connections drop for a moment, then
    // it comes back up serving the new folder. Poll rather than reload
    // immediately, since an instant reload would just hit the gap and show
    // the browser's own connection-refused page.
    const deadline = Date.now() + 20000;
    while (Date.now() < deadline) {
      await new Promise((r) => setTimeout(r, 700));
      try {
        await API.info();
        window.location.reload();
        return;
      } catch {
        // still restarting — keep polling
      }
    }
    toast(
      "The server didn't come back within 20s — check the terminal it's " +
        "running in, then reload this page.",
      "error"
    );
  } catch (err) {
    toast(`Could not save the Storyboard data folder: ${err.message}`, "error");
  } finally {
    btn.disabled = false;
    btn.textContent = was;
  }
}

async function saveSearchUrl() {
  const url = $("#searchUrlInput").value.trim();
  if (url === ((state.info && state.info.search && state.info.search.url) || "")) return;
  try {
    const r = await API.setSearchUrl(url);
    if (state.info) {
      state.info.search = { url: r.searchUrl, overridden: false };
    }
    paintSearchUrl();
    toast(url ? "Web search enabled for the Storyboard AD." : "Web search disabled.");
  } catch (err) {
    toast(`Could not save the search URL: ${err.message}`, "error");
  }
}

/* ==========================================================================
   System load (Details card)
   ========================================================================== */

// CPU / GPU / memory %, as a second column beside the shot's own stats.
// Polled on its own slow timer, only while a Details column is on screen and
// the tab is visible, and written into the existing cells in place — the
// render poll rebuilds this panel, and a rebuild must not wait on a fetch.
const SYSTEM_LOAD_MS = 2000;
const SYSTEM_LOAD_ROWS = [
  ["cpu", "CPU"],
  ["gpu", "GPU"],
  ["memory", "Memory"],
  ["swapGB", "Swap"],
  ["powerW", "Power (1-min avg)"],
];

// Swap has no percentage of its own; it is judged against RAM instead. A
// quarter of RAM in swap is worth noticing, half means a render has
// outgrown memory and is thrashing (a 48 GB Mac hit 36 GB doing exactly that).
function swapLevel(load) {
  const gb = load && load.swapGB, ram = load && load.memoryTotalGB;
  if (gb == null || !ram) return "";
  return gb >= ram * 0.5 ? "high" : gb >= ram * 0.25 ? "mid" : "";
}

function systemLoadText(key, load) {
  const v = load && load[key];
  if (v == null) return "—";
  if (key === "powerW") return `${Math.round(v)} W`;
  if (key === "swapGB") return `${v} GB`;
  const pct = `${Math.round(v)}%`;
  return key === "memory" && load.memoryTotalGB
    ? `${pct} (${load.memoryUsedGB} / ${load.memoryTotalGB} GB)`
    : pct;
}

function paintSystemLoad() {
  document.querySelectorAll(".sys-load dd[data-load]").forEach((dd) => {
    const key = dd.dataset.load;
    dd.textContent = systemLoadText(key, state.systemLoad);
    const v = state.systemLoad && state.systemLoad[key];
    // Watts have no fixed ceiling to colour against; percentages do, and
    // swap is measured against RAM.
    dd.dataset.level = key === "swapGB" ? swapLevel(state.systemLoad)
      : v == null || key === "powerW" ? "" : v >= 90 ? "high" : v >= 70 ? "mid" : "";
  });
}

function systemLoadGrid() {
  const grid = el("dl", "stat-grid sys-load");
  grid.title = "This machine, updated every 2 seconds. Swap is memory macOS has moved to disk: if it keeps climbing during a render, the render needs more memory than this Mac has. Power is the whole machine's draw at the wall: macOS refreshes it about once a minute, so it is that minute's average.";
  SYSTEM_LOAD_ROWS.forEach(([key, label]) => {
    grid.appendChild(el("dt", null, label));
    const dd = el("dd", null, systemLoadText(key, state.systemLoad));
    dd.dataset.load = key;
    grid.appendChild(dd);
  });
  if (!state.systemLoadTimer) {
    state.systemLoadTimer = setInterval(refreshSystemLoad, SYSTEM_LOAD_MS);
    setTimeout(refreshSystemLoad, 0);
  }
  return grid;
}

async function refreshSystemLoad() {
  if (document.hidden || !document.querySelector(".sys-load")) return;
  if (state.systemLoadBusy) return;
  state.systemLoadBusy = true;
  try {
    state.systemLoad = await API.systemLoad();
  } catch {
    state.systemLoad = null;  // shown as "—"; the next tick tries again
  } finally {
    state.systemLoadBusy = false;
  }
  paintSystemLoad();
}

/* Auto-refine progress, kept as one turn in the AD chat: it fills in while the
   loop runs and, when it ends, becomes the summary plus an ordinary Apply
   card for the best prompt (a `update_shot`). Keyed by the run's start time,
   so a page reload mid-run picks the same run back up. */
function syncRefineTurn(s) {
  const r = s.refine;
  if (!r || s.operation !== "refine" || r.slug !== state.slug || !s.batchStartedAt) return;
  const key = `${r.slug}:${r.shotId}:${Math.round(s.batchStartedAt)}`;
  const turns = chatTurns();
  let turn = turns.find((t) => t.refineKey === key);
  const finished = r.state === "finished";
  if (!turn) {
    if (finished) return;   // a run we never watched; its chat card is gone
    turn = {role: "assistant", content: "", refineKey: key, refineLive: true};
    turns.push(turn);
  }
  // The status is polled every second; repainting the chat that often would
  // stop a clip that is playing and fold the prompts the user opened. Only
  // repaint when something the card shows has changed.
  const sig = JSON.stringify([r.state, r.phase, r.stopReason, r.best, (r.attempts || []).map(
    (a) => [a.status, a.score, a.clipUrl])]);
  if (turn.refineSig === sig) return;
  turn.refineSig = sig;
  turn.refine = r;
  if (finished && turn.refineLive) {
    turn.refineLive = false;
    turn.content = r.summary;
    turn.actions = r.proposal ? [r.proposal] : [];
    persistChat(state.slug);
  }
  renderAssistantChat();
}

/* Puts one attempt's prompt on the scene — the same edit as the Apply card,
   offered per attempt so any of them can be chosen, not only the best. */
async function useRefinePrompt(r, attempt) {
  if (!shotById(r.shotId)) throw new Error("that scene no longer exists");
  // An attempt that needed a new seed to land is only reproducible with it.
  const fields = attempt.seed != null ? {prompt: attempt.prompt, seed: attempt.seed} : {prompt: attempt.prompt};
  applyBoardEditActions([{tool: "update_shot", shotId: r.shotId, fields}]);
  await saveNow();
  render();
  renderAssistantChat();
  toast(`Scene ${r.number}'s prompt is now attempt ${attempt.n}'s. Render it to see the result.`);
}

/* The Start card's editable part. The checklist is what every draft is judged
   against, so it is put in front of the user before any GPU time is spent;
   edits go straight onto the action, which is what Apply then sends. */
function renderRefineEditor(action) {
  const box = el("div", "chat-refine-editor");
  box.appendChild(el("label", null, "Checks every draft is judged on — one per line"));
  box.appendChild(el("div", "chat-refine-note",
    "Start a line with ! to make it critical. The run keeps going until every critical check is met."));
  const ta = el("textarea");
  ta.value = (action.checks || []).join("\n");
  ta.rows = Math.min(14, Math.max(4, (action.checks || []).length + 1));
  ta.placeholder = "Empty: the checklist is written when the run starts.";
  ta.addEventListener("input", () => {
    action.checks = ta.value.split("\n").map((x) => x.trim()).filter(Boolean);
  });
  ta.addEventListener("change", () => persistChat(state.slug));
  box.appendChild(ta);
  const row = el("label", "chat-refine-attempts", "Attempts, at most ");
  const n = el("input");
  n.type = "number";
  n.min = "1";
  n.max = "8";
  n.value = String(action.maxAttempts);
  n.addEventListener("input", () => {
    action.maxAttempts = Math.max(1, Math.min(8, parseInt(n.value, 10) || 1));
  });
  n.addEventListener("change", () => persistChat(state.slug));
  row.appendChild(n);
  box.appendChild(row);
  return box;
}

/* Word-level diff of two prompts, for showing what a refine attempt changed.
   Returns [{kind: "same" | "add" | "del", text}], runs of one kind merged.
   A plain longest-common-subsequence over words: prompts are about 130 words,
   so the table is tiny. */
function diffWords(before, after) {
  const a = (before || "").split(/\s+/).filter(Boolean);
  const b = (after || "").split(/\s+/).filter(Boolean);
  const lcs = Array.from({length: a.length + 1}, () => new Array(b.length + 1).fill(0));
  for (let i = a.length - 1; i >= 0; i--) {
    for (let j = b.length - 1; j >= 0; j--) {
      lcs[i][j] = a[i] === b[j] ? lcs[i + 1][j + 1] + 1 : Math.max(lcs[i + 1][j], lcs[i][j + 1]);
    }
  }
  const out = [];
  const push = (kind, word) => {
    const last = out[out.length - 1];
    if (last && last.kind === kind) last.text += " " + word;
    else out.push({kind, text: word});
  };
  let i = 0, j = 0;
  while (i < a.length && j < b.length) {
    if (a[i] === b[j]) { push("same", a[i]); i++; j++; }
    else if (lcs[i + 1][j] >= lcs[i][j + 1]) { push("del", a[i]); i++; }
    else { push("add", b[j]); j++; }
  }
  while (i < a.length) push("del", a[i++]);
  while (j < b.length) push("add", b[j++]);
  return out;
}

/* "Changes from #N": what this attempt's prompt did to the one before it, so a
   fix that also rewrote something that was working is visible. */
function refineDiffBlock(prev, cur, remember) {
  const parts = diffWords(prev.prompt, cur.prompt);
  const count = (kind) => parts.filter((p) => p.kind === kind)
    .reduce((n, p) => n + p.text.split(" ").length, 0);
  const added = count("add"), removed = count("del"), kept = count("same");
  const d = el("details", "chat-refine-diff");
  remember(d, `diff${cur.n}`);
  const sum = el("summary", null,
    !added && !removed ? `Changes from #${prev.n} · same words${cur.reseeded ? ", new seed" : ""}`
      : `Changes from #${prev.n} · ${added} added, ${removed} removed`);
  d.appendChild(sum);
  // Keeping under 60% of the earlier words means most of the prompt was rewritten.
  const total = kept + removed;
  if (total && kept / total < 0.6) d.appendChild(el("div", "chat-refine-warn",
    "Most of the earlier prompt was rewritten, so something that worked may have changed."));
  const body = el("div", "chat-refine-prompt-text chat-refine-diff-text");
  parts.forEach((p, k) => {
    if (k) body.appendChild(document.createTextNode(" "));
    body.appendChild(p.kind === "same" ? document.createTextNode(p.text)
      : el(p.kind === "add" ? "ins" : "del", `diff-${p.kind}`, p.text));
  });
  d.appendChild(body);
  return d;
}

/* One checklist line with its verdict: a green tick when the clip met it, a red
   cross when it did not, nothing until a draft has been reviewed. Why it failed
   is shown only on the per-attempt list. */
function refineCheckItem(check, verdict, showEvidence, critical) {
  const li = el("li", "chat-refine-check" + (critical ? " critical" : ""));
  const known = verdict && typeof verdict.met === "boolean";
  const mark = el("span", "chat-refine-mark" + (known ? (verdict.met ? " met" : " unmet") : ""),
    known ? (verdict.met ? "✓" : "✗") : "·");
  mark.setAttribute("role", "img");
  mark.setAttribute("aria-label", known ? (verdict.met ? "Met" : "Not met") : "Not reviewed yet");
  li.appendChild(mark);
  const failed = known && !verdict.met && showEvidence && verdict.evidence;
  li.appendChild(el("span", null, failed ? `${check} — ${verdict.evidence}` : check));
  if (critical) li.appendChild(el("span", "chat-refine-crit", "critical"));
  return li;
}

function renderRefineBlock(r, turn) {
  // What the user has opened survives a repaint (see syncRefineTurn).
  const ui = (turn.refineUi = turn.refineUi || {});
  const remember = (node, id) => {
    node.open = !!ui[id];
    node.addEventListener("toggle", () => { ui[id] = node.open; });
  };
  const live = r.state !== "finished";
  const box = el("div", "chat-refine");
  box.appendChild(el("div", "chat-refine-head",
    live ? `Auto-refine · scene ${r.number} — ${r.phase || "working"}`
         : `Auto-refine · scene ${r.number} — ${{
             passed: "passed", "max-attempts": "ran out of attempts", "draft-only": "passed as a draft only", "no-change": "nothing left to change",
             stopped: "stopped", "render-failed": "render failed", error: "error",
           }[r.stopReason] || "finished"}`));
  if (r.checks && r.checks.length) {
    const checks = el("details", "chat-refine-checks");
    remember(checks, "checks");
    const nCrit = (r.critical || []).filter(Boolean).length;
    checks.appendChild(el("summary", null, `Checklist (${r.checks.length}) · ` +
      (nCrit ? `passes when all ${nCrit} critical check${nCrit === 1 ? " is" : "s are"} met`
             : `pass at ${r.passPercent}%`)));
    // Each item carries the verdict from the latest reviewed attempt, so the
    // list reads as a scoreboard once a draft has been judged.
    const judged = (r.attempts || []).filter((a) => (a.results || []).length).pop();
    const verdicts = new Map(((judged && judged.results) || []).map((x) => [x.check, x]));
    const ul = el("ul", "chat-refine-list");
    r.checks.forEach((c, i) => ul.appendChild(
      refineCheckItem(c, verdicts.get(c), false, !!(r.critical && r.critical[i]))));
    checks.appendChild(ul);
    box.appendChild(checks);
  }
  const current = (shotById(r.shotId) || {}).prompt;
  (r.attempts || []).forEach((a) => {
    const isBest = r.best === a.n && !live;
    const row = el("div", "chat-refine-attempt" + (isBest ? " best" : ""));
    const score = a.score === null || a.score === undefined ? a.status : `${a.score}%`;
    row.appendChild(el("span", "chat-refine-n", `#${a.n}`));
    row.appendChild(el("span", "chat-refine-score", score));
    const crit = (a.results || []).filter((x) => x.critical);
    if (crit.length) {
      const ok = crit.filter((x) => x.met).length;
      row.appendChild(el("span", "chat-refine-score" + (ok === crit.length ? "" : " short"),
        `${ok}/${crit.length} critical`));
    }
    if (a.reseeded) row.appendChild(el("span", "chat-refine-tag", "new seed"));
    if (a.full && a.confirms) row.appendChild(el("span", "chat-refine-tag", `full quality · confirms #${a.confirms}`));
    else if (a.full && r.draft) row.appendChild(el("span", "chat-refine-tag", "full quality"));
    if (isBest) row.appendChild(el("span", "chat-refine-tag", "best"));
    box.appendChild(row);
    if (a.clipUrl) {
      const play = el("details", "chat-refine-clip");
      remember(play, `clip${a.n}`);
      play.appendChild(el("summary", null, a.full ? "Play clip" : "Play draft"));
      let video = null;
      // The <video> is only built once opened, so a long run is not N players.
      const mount = () => {
        if (video || !play.open) return;
        video = el("video", "chat-refine-video");
        video.controls = true;
        video.playsInline = true;
        video.preload = "metadata";
        video.src = a.clipUrl;
        play.appendChild(video);
      };
      play.addEventListener("toggle", () => { mount(); if (!play.open && video) video.pause(); });
      mount();
      box.appendChild(play);
    }
    if (a.prompt) {
      const view = el("details", "chat-refine-prompt");
      remember(view, `prompt${a.n}`);
      view.appendChild(el("summary", null, isBest ? "Prompt (best)" : "Prompt"));
      view.appendChild(el("div", "chat-refine-prompt-text", a.prompt));
      if (a.prompt.trim() === (current || "").trim()) {
        view.appendChild(el("div", "chat-refine-note", "This is the scene's current prompt."));
      } else if (!live && a.score !== null && a.score !== undefined) {
        const use = el("button", "btn btn-sm btn-primary", "Update scene with this prompt");
        use.addEventListener("click", async () => {
          use.disabled = true;
          try { await useRefinePrompt(r, a); }
          catch (err) { use.disabled = false; toast(`Could not update the scene: ${err.message}`, "error"); }
        });
        view.appendChild(use);
      }
      box.appendChild(view);
    }
    const earlier = (r.attempts || []).find((x) => x.n === a.n - 1);
    if (earlier && earlier.prompt && a.prompt) box.appendChild(refineDiffBlock(earlier, a, remember));
    const results = a.results || [];
    if (results.length) {
      const unmet = results.filter((x) => !x.met).length;
      const d = el("details", "chat-refine-unmet");
      remember(d, `unmet${a.n}`);
      d.appendChild(el("summary", null,
        unmet ? `${results.length - unmet} of ${results.length} met · ${unmet} unmet`
              : `All ${results.length} checks met`));
      const ul = el("ul", "chat-refine-list");
      results.forEach((x) => ul.appendChild(refineCheckItem(x.check, x, true, !!x.critical)));
      d.appendChild(ul);
      box.appendChild(d);
    }
  });
  if (live) {
    const stop = el("button", "btn btn-sm btn-ghost", "Stop");
    stop.addEventListener("click", () => runStopRender().catch((e) => toast(e.message, "error")));
    box.appendChild(stop);
  }
  return box;
}

/* ==========================================================================
   Polling
   ========================================================================== */

function startPolling() {
  stopPolling();
  state.poll = setInterval(refreshStatus, 1000);
}

function stopPolling() {
  if (state.poll) clearInterval(state.poll);
  state.poll = null;
}

/* What a render leaves on a scene. Only the server writes these (see
   SERVER_RENDER_FIELDS in server/app.py), so taking them over never touches
   anything being edited on the page. */
const RENDER_FIELDS = [
  "status", "reason", "progress", "runtimeSeconds", "outputs", "validation",
  "thumb", "logUrl", "renderedAs", "renderFingerprint", "renderedDialogueSource", "renderedWith",
  "stills", "recreationMask", "upscaled", "renderedOptions", "heldVersion", "clipStatus", "dubUrl", "dubAppliedMode",
];

/* A scene that finishes mid-batch looks as it would after a refresh: its
   CHANGED mark goes and its new picture shows, without waiting for the batch
   to end. The page keeps its own board object, as edits may be under way. */
async function takeFinishedScenes(s) {
  if (s.slug !== state.slug || !state.board) return;
  // The status too: a scene stopped before it began has no start time.
  const key = (id) => `${s.slug}:${id}:${s.runs[id].startedAt}:${s.runs[id].status}`;
  const fresh = Object.keys(s.runs || {}).filter((id) =>
    // "cancelled" was locked while it waited: skipped, with nothing written.
    shotById(id) && !["queued", "running", "cancelled"].includes(s.runs[id].status) && !state.finishedSeen.has(key(id)));
  // An answer to a save still under way may predate the finished scene and
  // would put the mark back, so look again on the next tick.
  if (!fresh.length || state.pendingSaves.size) return;
  const res = await API.getBoard(s.slug);
  if (s.slug !== state.slug || state.pendingSaves.size) return;
  takeStale(res);
  fresh.forEach((id) => {
    const from = res.board.shots.find((x) => x.id === id);
    const to = shotById(id);
    // The run reads finished a moment before its clip is on the board.
    // Not for ever: the scene may have been changed since it finished, and
    // each look reloads the whole board. After a few, the board is the answer.
    const looks = (state.finishedLooks.get(key(id)) || 0) + 1;
    state.finishedLooks.set(key(id), looks);
    const landed = looks >= 5 || (from && from.status === s.runs[id].status);
    if (landed && from && to) {
      RENDER_FIELDS.forEach((f) => {
        if (f in from) to[f] = from[f];
        else delete to[f];
      });
    }
    if (landed) state.finishedSeen.add(key(id));
  });
}

async function refreshStatus() {
  try {
    const s = await API.status();
    const wasBusy = state.status && state.status.busy;
    const wasStillsBusy = !!(state.status && state.status.stills && state.status.stills.busy);
    const wasProjectBatch = !!(state.status && state.status.projectBatch && state.status.projectBatch.active);
    state.status = s;
    syncRefineTurn(s);

    const stillsBusy = !!(s.stills && s.stills.busy);
    if ((s.busy || stillsBusy) && !state.poll) startPolling();

    // Advance the Output panel scene to scene with the orchestrator's own
    // idea of what it is rendering, rather than leaving it on whatever shot
    // happened to be selected when the batch started.
    //
    // Only for a render of the project that is open: a batch running on
    // another project names shots this board does not have. When this is the
    // first look after loading the board, the timeline scrolls to the running
    // shot even if it was already the selected one, so a long board opens on
    // what is being made, not at shot 1.
    if (s.busy && state.followRender && s.slug === state.slug && s.currentShotId &&
        shotById(s.currentShotId)) {
      if (s.currentShotId !== state.selectedId) {
        state.selectedId = s.currentShotId;
        state.scrollStripToSelected = true;
      } else if (state.scrollOnLoad) {
        state.scrollStripToSelected = true;
        render();
      }
      state.scrollOnLoad = false;
    }

    if (!s.busy && (wasBusy || state.awaitingBatch)) {
      state.awaitingBatch = false;
      if (!stillsBusy) stopPolling();
      // the server has been mutating the board as shots finish; re-read it
      const res = await API.getBoard(state.slug);
      takeStale(res);
      state.board = res.board;
      const done = wasProjectBatch ? projectBatchOutcome(s) : batchOutcome(s);
      toast(done.msg, done.kind);
      if (s.operation === "seeds" && s.seedSweep) {
        await reloadSeedTakes(s.seedSweep.shotId).catch(() => {});
        // Started from this tab: put the takes in front of whoever asked.
        if (state.seedSweepWatch === s.seedSweep.shotId && $("#seedDialog").hidden) {
          openSeedDialog(s.seedSweep.shotId);
        }
        state.seedSweepWatch = null;
      }
    }
    // A take finishing mid-sweep is worth showing straight away.
    if (s.busy && s.operation === "seeds" && s.seedSweep) {
      const doneNow = Object.values(s.runs || {}).filter((r) => !["queued", "running"].includes(r.status)).length;
      if (doneNow !== state.seedDoneCount) {
        state.seedDoneCount = doneNow;
        if (doneNow) await reloadSeedTakes(s.seedSweep.shotId).catch(() => {});
      }
    }
    if (s.busy) await takeFinishedScenes(s);
    paintSeedDialog(false);
    if (wasStillsBusy && !stillsBusy) {
      if (!s.busy) stopPolling();
      // Create Image saves its stills onto the shot server-side, so the board
      // is re-read. A reference image is not on the board until the page
      // that asked for it adds it (Cast editor, scene Reference images) --
      // re-reading then raced that edit and could replace the board with
      // one from just before it, so the new image vanished from the page.
      if (s.stills.kind !== "reference") {
        const res = await API.getBoard(state.slug);
        takeStale(res);
        state.board = res.board;
        toast(
          s.stills.error ? `Image failed: ${s.stills.error}` : "Image ready.",
          s.stills.error ? "error" : "info"
        );
      }
    }
    if (s.error) toast(s.error, "error");

    // A poll tick almost never changes the *shape* of the page — only
    // percentages, phase text and a progress bar. Rebuilding everything for
    // that flickered every image and every second (a <video> reloaded and
    // restarted), so the expensive path runs only when something structural
    // actually moved: a status transition, a new thumbnail, a new output.
    const sig = structuralSig();
    if (sig !== state.sig) {
      state.sig = sig;
      render();
    } else {
      paintLive();
    }
  } catch {
    /* transient — next tick will retry */
  }
}

/* ==========================================================================
   Render
   ========================================================================== */

function structuralSig() {
  const busy = !!(state.status && state.status.busy);
  const a = state.status && state.status.assembly;
  const st = state.status && state.status.stills;
  const sw = state.status && state.status.seedSweep;
  return JSON.stringify([
    busy,
    state.selectedId,
    sw && state.status.operation === "seeds"
      ? [sw.shotId, Object.values(state.status.runs || {}).map((r) => r.status),
         ((state.seedTakes || {})[sw.shotId] || []).length]
      : null,
    st ? [st.busy, st.shotId, st.phase, st.error] : null,
    // The assembly pass runs after the last shot, so its state moves while
    // nothing else does — without it the final panel would sit on "Joining
    // the clips" until something unrelated forced a rebuild.
    a ? [a.state, (a.message || "").replace(/: frame .*$/, ""), a.url] : null,
    finalVideoUrl(state.board.finalVideo) || "",
    finalWhy(),
    shots().map((raw) => {
      const v = view(raw);
      return [
        raw.id,
        v.status,
        raw.thumb || "",
        raw.dubUrl || "",
        raw.renderedAs || "",
        staleWhy(raw.id),
        (v.outputs || []).join("|"),
        raw.stills ? Object.keys(raw.stills).join(",") : "",
      ];
    }),
  ]);
}

/* The poll's normal path: update in place, touch no structure, create no
   elements that already exist. Nothing here clears a container, so nothing
   flickers and nothing focused is destroyed. */
function paintLive() {
  if (!state.board) return;
  const busy = !!(state.status && state.status.busy);
  const stillsBusy = !!(state.status && state.status.stills && state.status.stills.busy);
  $("#btnRender").disabled = busy || stillsBusy || state.dialoguePreparing || !state.info.backend.healthy;
  $("#btnBatchRender").disabled = busy || stillsBusy || !state.info.backend.healthy;
  $("#btnAssemble").disabled = busy || stillsBusy;
  $("#btnStop").disabled = !busy && !stillsBusy;
  paintRenderTitle();
  document.querySelectorAll(".seed-progress").forEach((line) => {
    const sweep = seedSweepFor(line.dataset.shot);
    if (!sweep) return;
    const i = sweep.runs.findIndex(([, r]) => r.status === "running");
    const done = sweep.runs.filter(([, r]) => !["queued", "running"].includes(r.status)).length;
    line.textContent = seedProgressText(sweep, i, done);
  });
  paintMeta();
  paintRenderHint();
  const liveCut = state.status && state.status.assembly;
  const liveNode = document.querySelector(".final-live");
  if (liveNode && liveCut && liveCut.state === "running") liveNode.textContent = finalLiveText(liveCut);

  shots().forEach((raw, i) => {
    const shot = view(raw);
    const pctOnly = `${Math.round(shot.progress || 0)}%`;

    const card = document.querySelector(`.shot-card[data-id="${raw.id}"]`);
    if (card) {
      const c = card.querySelector(".shot-foot .queue-pct");
      if (c) paintCardProgress(c, shot);
      const fill = card.querySelector(".progress-fill");
      if (fill) fill.style.width = `${shot.progress || 0}%`;
      const ph = card.querySelector(".progress-track + .shot-sub");
      if (ph && shot.phase) ph.textContent = shot.phase;
      const up = card.querySelector(".upscale-mark");
      if (up) paintUpscaleMark(up, raw, i);
    }

    if (raw.id === state.selectedId) {
      const pe = document.querySelector(".preview-empty span:not(.big)");
      if (pe && shot.status === "running") {
        pe.textContent =
          `Rendering — ${pctOnly}${shot.phase ? ` (${shot.phase})` : ""}${etaSuffix(shot)}`;
      }
      const rt = document.querySelector('#preview .stat-grid dt + dd');
      if (rt) rt.textContent = STATUS_LABELS[shot.status] || shot.status;
      paintLog(shot);
      paintStillsLog(raw);
      paintStageTiles(raw, shot);
    }
  });
}

// vpipe prints a progress line only every 10% of a phase, so a long denoise
// can leave the log still for ten minutes or more while the GPU is flat out.
// While the engine is quiet, a pinned line at the top of Backend output says
// where it last was, an estimate of where it is now, and when the next line
// is due — so a quiet log reads as "working", not "stuck".
const HEARTBEAT_QUIET_S = 30;

function heartbeatText(shot) {
  const hb = shot.heartbeat;
  if (shot.status !== "running" || !hb || !hb.serverTime || !hb.lastOutputAt) return "";
  const quiet = hb.serverTime - hb.lastOutputAt;
  if (quiet < HEARTBEAT_QUIET_S) return "";
  const phase = shot.phase || "render";
  const parts = [`${phase} still running — no engine output for ${dur(quiet)}`];
  const pct = hb.phasePercent;
  if (pct != null && hb.phaseReportedAt) {
    const since = hb.serverTime - hb.phaseReportedAt;
    parts.push(`last reported ${Math.round(pct)}% ${dur(since)} ago`);
    const elapsed = hb.phaseReportedAt - (hb.phaseStartedAt || hb.phaseReportedAt);
    if (pct > 0 && pct < 100 && elapsed > 0) {
      const perPct = elapsed / pct;
      const nextIn = perPct * (Math.floor(pct / 10) * 10 + 10 - pct) - since;
      const now = Math.min(pct + since / perPct, Math.floor(pct / 10) * 10 + 9.9);
      parts.push(`~${Math.round(now)}% now`);
      parts.push(nextIn > 0 ? `next report in ~${dur(nextIn)}` : "next report due any moment");
    }
  }
  const gpu = state.systemLoad && state.systemLoad.gpu;
  if (gpu != null) parts.push(`GPU ${Math.round(gpu)}%`);
  return `⏳ ${parts.join(" · ")} (the engine reports every 10%)`;
}

function paintHeartbeat(box, shot) {
  let hb = box.querySelector(".log-heartbeat");
  const text = heartbeatText(shot);
  if (!text) { if (hb) hb.remove(); return; }
  if (!hb) {
    hb = el("div", "log-heartbeat");
    box.insertBefore(hb, box.firstChild);
  }
  if (hb.textContent !== text) hb.textContent = text;
}

function paintLog(shot) {
  const box = $("#preview .log");
  const lines = shot.log;
  if (!box || !lines) return;
  paintHeartbeat(box, shot);
  // Appends into the render container, not the whole window: the same window
  // also holds the spoken line's log, and counting those lines as its own
  // would make it skip real output.
  const part = box.querySelector('[data-part="render"]') || box;

  // Only ever append: rewriting would fight the user's scroll and flash a few
  // hundred lines of text once a second.
  const have = Number(part.dataset.count || 0);
  if (lines.length <= have) return;

  // It was showing "No run yet." or a saved log; this run supersedes it.
  if (!have) part.innerHTML = "";

  // Newest first, so the latest status is the one already in view — each new
  // line goes in right above the previous newest, not at the end.
  const atTop = box.scrollTop <= 24;
  lines.slice(have).forEach((e) => part.insertBefore(logLine(e), part.firstChild));
  part.dataset.count = String(lines.length);

  // Hold the same window renderPreview draws, so the two agree. Oldest is
  // now the tail end, so that is what falls off.
  let extra = part.querySelectorAll(".log-line").length - LOG_WINDOW;
  while (extra-- > 0 && part.lastChild) part.removeChild(part.lastChild);

  if (atTop) box.scrollTop = 0;
}

/* Same incremental-append shape as paintLog, for the separate stills job's
   log — it lives on state.status.stills, not on the shot's own run. */
function paintStillsLog(raw) {
  const box = $("#preview .log");
  const st = state.status && state.status.stills;
  if (!box || !st || st.shotId !== raw.id) return;
  const lines = st.log || [];
  const part = box.querySelector('[data-part="stills"]');
  if (!part) return;

  const have = Number(part.dataset.count || 0);
  if (lines.length <= have) return;

  if (!have) {
    part.innerHTML = "";
    part.appendChild(logLine("# stills preview"));
  }

  // The header (above) always stays first; new lines go in right after it,
  // newest on top of the ones already there — not at the very top of the
  // container, which would shove the header down. The anchor is read fresh
  // each time (not cached) so a batch of several new lines still lands in
  // the right order relative to each other, the same trick paintLog uses.
  const atTop = box.scrollTop <= 24;
  lines.slice(have).forEach((e) =>
    part.insertBefore(logLine(e), part.firstChild.nextSibling)
  );
  part.dataset.count = String(lines.length);

  let extra = part.querySelectorAll(".log-line").length - LOG_WINDOW;
  while (extra-- > 0 && part.lastChild) part.removeChild(part.lastChild);

  if (atTop) box.scrollTop = 0;
}

function render() {
  if (!state.board) return;
  const snap = focusSnapshot();
  renderBoardPicker();
  renderRail();
  renderStrip();
  renderEditor();
  renderPreview();

  const busy = !!(state.status && state.status.busy);
  const stillsBusy = !!(state.status && state.status.stills && state.status.stills.busy);
  $("#btnRender").disabled = busy || stillsBusy || state.dialoguePreparing || !state.info.backend.healthy;
  $("#btnBatchRender").disabled = busy || stillsBusy || !state.info.backend.healthy;
  $("#btnAssemble").disabled = busy || stillsBusy;
  $("#btnStop").disabled = !busy && !stillsBusy;

  paintMeta();
  paintRenderHint();
  paintBladeContext();
  positionAssistantBlade();
  focusRestore(snap);
}

/* What "Render all" will actually do.

   It never re-renders a shot that is already a current render — that is the
   right rule, since a re-render costs half an hour, but it was also an
   invisible one, and an invisible skip is how a batch reported success having
   rendered one shot of three. So the count is stated before the click. */
function pendingShots() {
  return shots().filter(
    (raw) => !raw.locked && (RERUNNABLE.includes(view(raw).status) || !!staleWhy(raw.id))
  );
}

function paintRenderHint() {
  const pending = pendingShots();
  const changed = pending.filter((raw) => !!staleWhy(raw.id)).length;
  const blockers = renderDialogueBlockers();
  const autoCount = blockers.filter((entry) => canAutoPrepareDialogue(entry.raw)).length;
  const manualCount = blockers.length - autoCount;
  const blockerHint = manualCount
    ? ` ${manualCount} shot${manualCount === 1 ? "" : "s"} need dialogue setup before rendering.`
    : autoCount
    ? ` ${autoCount} missing or stale dialogue take${autoCount === 1 ? "" : "s"} will be generated automatically before rendering.`
    : "";
  $("#btnRender").dataset.hint = pending.length
    ? `Renders ${pending.length} of ${shots().length} shot(s)` +
      (changed
        ? `, ${changed} of them because the board changed since they were rendered`
        : "") +
      ", then joins every clip into the final video. A shot already rendered " +
      "from what the board says now is left alone." + blockerHint
    : "Every shot is already a render of what the board says now — this just " +
      "joins the clips into the final video." + blockerHint;
  paintRenderTitle();
}

/* The Render all tooltip leads with what the server is working on right now,
   as Project – Scene – Step, so hovering the (disabled) button answers
   "what's rendering?" even when the job belongs to another project. */
function paintRenderTitle() {
  const btn = $("#btnRender");
  const now = nowWorkingOn();
  const hint = btn.dataset.hint || "";
  btn.title = now ? `Working on now: ${now}\n\n${hint}` : hint;
}

function nowWorkingOn() {
  const s = state.status;
  if (!s) return "";
  const lines = [];
  const sceneOf = (slug, shotId, order) => {
    if (!shotId) return "";
    if (slug === state.slug) {
      const i = shots().findIndex((raw) => raw.id === shotId);
      if (i >= 0) return `Scene ${i + 1}`;
    }
    const k = (order || []).indexOf(shotId);
    return k >= 0 ? `scene ${k + 1} of ${order.length} in this render` : "";
  };
  if (s.busy) {
    const project = boardName(s.slug);
    const batch = s.projectBatch && s.projectBatch.active && s.projectBatch.total
      ? ` (project ${(s.projectBatch.done || []).length + 1} of ${s.projectBatch.total.length})`
      : "";
    const a = s.assembly;
    if (a && a.state === "running" && a.message) {
      // The assembly message already names the scene ("AI upscaling scene 2
      // (2 of 3): frame 88 of 124") or the whole board ("Joining the clips").
      lines.push(`${project}${batch} – ${a.message}`);
    } else {
      const run = (s.runs || {})[s.currentShotId] || {};
      const step = run.phase || run.status || s.operation || "working";
      const pct = run.status === "running" && run.progress ? ` ${Math.round(run.progress)}%` : "";
      lines.push([`${project}${batch}`, sceneOf(s.slug, s.currentShotId, s.order), `${step}${pct}`]
        .filter(Boolean).join(" – "));
    }
  }
  const st = s.stills;
  if (st && st.busy) {
    const what = st.kind === "reference" ? "reference image" : "image";
    lines.push([boardName(st.slug), sceneOf(st.slug, st.shotId),
      `${what}${st.phase ? ` (${st.phase})` : ""}`].filter(Boolean).join(" – "));
  }
  return lines.join("\n");
}

function paintMeta() {
  const counts = shots().reduce((a, s) => {
    const st = view(s).status;
    a[st] = (a[st] || 0) + 1;
    return a;
  }, {});
  const pending = pendingShots().length;
  const changed = shots().filter((raw) => !!staleWhy(raw.id)).length;
  $("#projectMeta").textContent =
    `${shots().length} shots` +
    (Object.keys(counts).length
      ? " · " +
        Object.entries(counts)
          .map(([k, v]) => `${v} ${(STATUS_LABELS[k] || k).toLowerCase()}`)
          .join(", ")
      : "") +
    (changed ? ` · ${changed} changed since rendered` : "") +
    (pending ? ` · ${pending} to render` : "");
}

/* --- rail ---------------------------------------------------------------- */

function videoRecreationEnabled(board = state.board) {
  if (typeof board?.videoRecreation === "boolean") return board.videoRecreation;
  return !!board?.shots?.some(shot => shot.referenceVideos?.length || shot.sourceVideo);
}

function renderRail() {
  $("#videoRecreation").checked = videoRecreationEnabled();
  $("#styleRefsHint").textContent = videoRecreationEnabled()
    ? "images and videos; use Add viewpoint in a scene to attach one"
    : "images; use Add viewpoint in a scene to attach one";
  const sd = $("#sceneDescription");
  if (document.activeElement !== sd) sd.value = state.board.sceneDescription || "";
  const renderStyle = $("#renderStyle");
  if (document.activeElement !== renderStyle) renderStyle.value = state.board.renderStyle || "";
  const snd = $("#soundscape");
  if (document.activeElement !== snd) snd.value = state.board.soundscape || "";
  const sndMode = $("#soundscapeInShots");
  sndMode.checked = state.board.soundscapeInShots !== false;
  sndMode.title = sndMode.checked
    ? "The background sound effects are included in every shot render."
    : "Background sound effects are off for rendering. Only per-shot sound accents are included.";

  const wrap = $("#styleRefs");
  wrap.innerHTML = "";
  (state.board.styleRefs || []).forEach((r, i) => {
    if (isVideoReference(r) && !videoRecreationEnabled()) return;
    const d = el("div", "style-ref");
    d.title = r.label || r.path;
    const video = isVideoReference(r);
    const img = el(video ? "video" : "img");
    img.src = r.url || r.src || `/media/${r.path}`;
    if (video) {
      img.controls = true;
      img.poster = videoThumbnailUrl(r);
      img.muted = true;
      img.preload = "metadata";
      img.setAttribute("aria-label", r.label || "Video reference");
    } else {
      img.alt = r.label || "";
      img.addEventListener("click", () => openLightbox(img.src, img.alt, true));
      // The tile is a scaled-down view: say what size the picture really is.
      img.addEventListener("load", () => {
        if (img.naturalWidth) d.title = `${r.label || r.path} (${img.naturalWidth}×${img.naturalHeight}) - click to view large`;
      });
    }
    d.appendChild(img);
    const x = el("button", "clear-ref", "✕");
    x.addEventListener("click", () => {
      state.board.styleRefs.splice(i, 1);
      markDirty();
      render();
    });
    d.appendChild(x);
    wrap.appendChild(d);
  });

  // Built fresh each render rather than moved: this container is cleared with
  // innerHTML, so a button living inside it would be destroyed on the first
  // render and appendChild(null) would throw on the second.
  const add = el("button", "style-ref-add", "+");
  add.title = "Add a reference image or video (pick an existing one or upload)";
  add.addEventListener("click", addStyleReferences);
  wrap.appendChild(add);
  renderUnlistedRefs(wrap);

  // Drag images or videos straight in from Finder.
  wrap.ondragover = (e) => {
    e.preventDefault();
    wrap.classList.add("dropping");
  };
  wrap.ondragleave = () => wrap.classList.remove("dropping");
  wrap.ondrop = async (e) => {
    e.preventDefault();
    wrap.classList.remove("dropping");
    for (const f of [...(e.dataTransfer.files || [])]) {
      if (!f.type.startsWith("image/") && !isVideoReference(f)) continue;
      try {
        state.board.styleRefs.push(await API.uploadRef(state.slug, f));
      } catch (err) {
        toast(`Upload failed: ${err.message}`, "error");
      }
    }
    markDirty();
    await saveNow();
    render();
  };

  // clip settings (project-level): aspect first, then a size within it
  const groups = resolutionsByAspect();
  const current = projectResolution();
  const currentAspect = aspectOf(current);
  if (!groups[currentAspect]) groups[currentAspect] = [];
  if (!groups[currentAspect].includes(current)) groups[currentAspect].push(current);

  const aspSel = $("#projAspect");
  aspSel.innerHTML = "";
  Object.keys(groups).forEach((a) => {
    const o = el("option", null, aspectLabel(a));
    o.value = a;
    if (a === currentAspect) o.selected = true;
    aspSel.appendChild(o);
  });

  const resSel = $("#projResolution");
  resSel.innerHTML = "";
  (groups[currentAspect] || []).forEach((r) => {
    const o = el("option", null, frameSizeLabel(r, groups[currentAspect]));
    o.value = r;
    if (r === current) o.selected = true;
    resSel.appendChild(o);
  });

  // H3-Base is the local generator. H3's advertised 2K output is produced by
  // a separate regeneration service which this backend does not include.
  const noteHost = $("#resNoteField");
  noteHost.innerHTML = "";
  const supported = allResolutions().includes(current);
  noteHost.appendChild(el(
    "div",
    supported ? "field-note" : "field-warn",
    supported
      ? "H3-Base canvas. The largest option for each ratio uses the official 768px short edge; smaller canvases render faster. 2K requires H3-Regenerate-2K, which is not installed locally."
      : `⚠ ${current.replace("x", " × ")} is a legacy custom size. Choose an H3-Base size before the next render.`
  ));
  renderUpscaleSettings();

  // draft mode
  const dt = $("#draftToggle");
  const draftOn = !!state.board.defaults.draft;
  dt.checked = draftOn;
  const [cw, ch] = current.split("x").map(Number);
  const cap = modelCap(effectiveShotModel(selectedShot())) || state.models[0] || null;
  const [dw, dh] = draftGeometry(cw, ch, cap ? cap.sizeAlign : 16);
  const turboOn = cap?.id !== "ltx-2.5" && !!(state.info && state.info.backend && state.info.backend.turbo);
  const h3Turbo = turboOn && state.info.backend.id === "h3c";
  const detailed = h3Turbo && !!state.board.defaults.detailedDraft;
  const half = h3Turbo && !detailed && !!state.board.defaults.halfTurbo;
  $("#draftQualityWrap").hidden = !h3Turbo || !draftOn || !!state.board.defaults.sketch;
  const quality = $("#draftQuality");
  quality.value = detailed ? "detailed" : half ? "rough" : "full";
  quality.querySelector('[value="detailed"]').disabled = !state.info?.backend?.detailedSteps;
  const [tw, th] = detailed ? detailedGeometry(cw, ch) : half ? halfTurboGeometry(cw, ch) : [cw, ch];
  $("#draftNote").textContent = turboOn
    ? `${detailed ? "Detailed" : half ? "Rough" : "Turbo"} drafts use ${tw}×${th} at ${turboDraftSteps()} steps. ` +
      (h3Turbo ? `Text-only and native frame drafts use ${dw}×${dh} at the scene’s own steps. ` : "") +
      (half ? "Use them for story, scene order and pacing. " : "") +
      (detailed ? "Use them to check performance, faces, framing and lip-sync. " : "") +
      "Final renders use the project size and each scene's own step count."
    : draftOn
    ? `Rendering at ${dw}×${dh}, at each scene's own step count, dialogue and ` +
      `sound effects included. Clip length and seed are unchanged, so the ` +
      `camera move is the one you will get.`
    : `Drafts render at ${dw}×${dh} — only the size drops; steps, clip length ` +
      `and seed stay as set — to check framing, motion, dialogue and sound ` +
      `quickly. Full frame dumps are skipped unless needed for chaining.`;

  // video engine — a project-wide override of automatic Ref2VA routing (see
  // effectiveShotModel). Only alternate ENGINES belong here; H3's own mode
  // stays implicit and is always Ref2VA.
  const engineSel = $("#videoEngine");
  if (engineSel.dataset.built !== "1") {
    const auto = el("option", null, "Automatic (MiniMax H3 — Ref2VA)");
    auto.value = "";
    engineSel.appendChild(auto);
    state.models
      .filter((m) => m.id === "wan-i2v" || m.id === "ltx-2.5")
      .forEach((m) => {
        const o = el("option", null, m.available ? m.label : `${m.label} — unavailable`);
        o.value = m.id;
        engineSel.appendChild(o);
      });
    engineSel.dataset.built = "1";
  }
  // "ref2va" is Store.migrate()'s concretized default.setdefault("model", ...)
  // value on the server -- it round-trips back from a save/load exactly like
  // "" (automatic) since effectiveShotModel treats both identically, but the
  // select only has "" and "wan-i2v" options, so it must be normalized back
  // to "" here or the dropdown renders blank after a reload.
  const rawEngine = state.board.defaults.model || "";
  const chosenEngine = rawEngine === "ref2va" ? "" : rawEngine;
  engineSel.value = chosenEngine;
  // With one engine there is nothing to choose: h3.c only runs MiniMax H3.
  $("#videoEngineField").hidden = engineSel.options.length < 2 && !chosenEngine;
  const engineNote = $("#videoEngineNote");
  const engineCap = chosenEngine ? modelCap(chosenEngine) : null;
  if (!chosenEngine) {
    engineNote.textContent =
      "Every shot renders on Ref2VA automatically. A Start or End frame is described to H3 as the clip's first or last frame.";
    engineNote.className = "field-note";
  } else if (!engineCap || !engineCap.available) {
    engineNote.textContent =
      (engineCap && engineCap.unavailableReason) || `${chosenEngine} is not prepared in this workspace.`;
    engineNote.className = "field-warn";
  } else if (chosenEngine === "ltx-2.5") {
    engineNote.textContent = "vpipe renders video and audio in 8 steps. Use a text prompt and optional Start or End frames.";
    engineNote.className = "field-note";
  } else {
    engineNote.textContent =
      `Every shot renders on ${engineCap.label.split("—")[0].trim()} instead, overriding the ` +
      "automatic Ref2VA routing above — including shots with a Start/End anchor." +
      (engineCap.supportsAudio ? "" : " Silent: no dialogue or sound effects are generated; " +
        "use a separate dialogue recording for any shot that speaks.");
    engineNote.className = "field-note";
  }

  // stills size — independent of draft/sketch, only "Create Stills" reads it
  const stillsSizeSel = $("#stillsSize");
  stillsSizeSel.value = state.board.defaults.stillsSize || "small";
  $("#stillsStyle").value = state.board.defaults.stillsStyle || "global";
  const largeStills = stillsSizeSel.value === "large";
  $("#stillsSizeNote").textContent = largeStills
    ? `Renders at this project's real resolution and step count — big enough ` +
      `to use as a reference image, but noticeably slower than the small size.`
    : `Renders at draft size (384px long edge) — fast, good for ` +
      `judging composition, too small to use as a reference image.`;

  // stills engine — mirrors Orchestrator._still_model's "auto" rule
  const stillsEngineSel = $("#stillsEngine");
  const imageModels = state.models.filter((m) => m.kind === "image");
  if (stillsEngineSel.dataset.built !== "1") {
    stillsEngineSel.textContent = "";
    const auto = el("option", null, "Automatic");
    auto.value = "auto";
    stillsEngineSel.appendChild(auto);
    // Status is shown by the Ready/Unavailable chip beside the dropdown.
    imageModels.forEach((m) => {
      const o = el("option", null, m.label.split("—")[0].trim());
      o.value = m.id;
      stillsEngineSel.appendChild(o);
    });
    stillsEngineSel.dataset.built = "1";
  }
  const stillsEngine = state.board.defaults.stillsEngine || "auto";
  const addingStills = stillsAddingNew();
  if (!addingStills) stillsEngineSel.value = stillsEngine;
  const editableStill = mfluxConfigs().some((c) => c.id === stillsEngineSel.value) ||
    (stillsEngineSel.value && stillsEngineSel.value !== "auto" &&
     modelCap(stillsEngineSel.value)?.engine === "mflux");
  $("#btnEditStillsEngine").disabled = !editableStill;
  $("#btnEditStillsEngine").title = editableStill ? ""
    : stillsEngineSel.value === "auto" ? "Pick an mflux engine to edit it"
    : "Built-in vpipe engine — not defined in mflux-engines.json";
  // While "+ Add" is open, the dropdown shows the draft — leave it alone.
  if (!addingStills) {
    const autoPick = imageModels.find((m) => m.available);
    const engineCapStill = stillsEngine === "auto" ? autoPick : modelCap(stillsEngine);
    const stillsChip = $("#stillsStatus");
    stillsChip.hidden = !engineCapStill;
    stillsChip.dataset.status = engineCapStill?.available ? "ready" : "unavailable";
    stillsChip.textContent = engineCapStill?.available ? "Ready" : "Unavailable";
    stillsChip.title = engineCapStill && !engineCapStill.available ? engineCapStill.unavailableReason || "" : "";
    const stillsEngineNote = $("#stillsEngineNote");
    if (!engineCapStill) {
      stillsEngineNote.textContent = "No still engine is ready — download Krea-2 into " +
        "the vpipe workspace, or install mflux (uv tool install mflux).";
      stillsEngineNote.className = "field-warn";
    } else if (!engineCapStill.available) {
      stillsEngineNote.textContent = engineCapStill.unavailableReason || "Not available.";
      stillsEngineNote.className = "field-warn";
    } else {
      const name = engineCapStill.label.split("—")[0].trim();
      stillsEngineNote.textContent = (stillsEngine === "auto" ? `Using ${name}. ` : "") +
        (engineCapStill.engine === "mflux"
          ? mfluxReferenceNote(((state.info && state.info.mflux) || [])
              .find((e) => e.id === engineCapStill.id)?.references)
          : "Uses the shot's prompt, scene and cast, plus its Start Ref or a cast " +
            "portrait as an identity reference.");
      stillsEngineNote.className = "field-note";
    }

    // mflux model: what this Mac already has downloaded, and only when there is
    // nothing does it fall back to letting mflux download the default.
    const mfx = engineCapStill && engineCapStill.available && engineCapStill.engine === "mflux"
      ? ((state.info && state.info.mflux) || []).find((e) => e.id === engineCapStill.id)
      : null;
    $("#stillsModelWrap").hidden = !mfx;
    if (mfx) {
      const gb = (b) => `${(b / 1e9).toFixed(1)} GB`;
      const modelSel = $("#stillsModel");
      const sig = [mfx.id, mfx.chosen, mfx.resolved.source, ...mfx.cached.map((c) => c.model)].join("|");
      if (modelSel.dataset.sig !== sig) {
        modelSel.textContent = "";
        const auto = el("option", null, mfx.cached.length
          ? "Automatic — use a downloaded model"
          : `Download ${mfx.defaultModel} on first use`);
        auto.value = "";
        modelSel.appendChild(auto);
        mfx.cached.forEach((c) => {
          const o = el("option", null, `${c.model} — ${gb(c.sizeBytes)}, ` +
            (c.quantization ? `${c.quantization}-bit` : "full precision"));
          o.value = c.model;
          modelSel.appendChild(o);
        });
        // A chosen local folder is not in the cache list; a chosen repo that is
        // no longer downloaded is simply not offered (resolve() ignores it too).
        if (mfx.resolved.source === "selected" && !mfx.cached.some((c) => c.model === mfx.chosen)) {
          const o = el("option", null, mfx.chosen);
          o.value = mfx.chosen;
          modelSel.appendChild(o);
        }
        modelSel.dataset.sig = sig;
      }
      modelSel.dataset.engine = mfx.id;
      modelSel.value = mfx.resolved.source === "selected" ? mfx.chosen : "";
      const r = mfx.resolved;
      const modelNote = $("#stillsModelNote");
      if (r.source === "download") {
        modelNote.textContent = `Nothing downloaded for this engine yet — mflux will ` +
          `download ${r.model} the first time you create stills.`;
        modelNote.className = "field-warn";
      } else {
        modelNote.textContent = `Using ${r.model}` +
          (r.quantization ? ` (already ${r.quantization}-bit)` : " (full precision)") +
          " — already downloaded, nothing to fetch.";
        modelNote.className = "field-note";
      }
    }

  }

  // stills steps / seed — mirror orchestrator.still_params
  const stillDefaults = state.board.defaults;
  const paintInput = (id, v) => {
    const inp = $(id);
    if (document.activeElement !== inp) inp.value = v;
  };
  paintInput("#stillsSteps", stillDefaults.stillsSteps || "");
  paintInput("#stillsSeed", stillDefaults.stillsSeed || "");
  $("#stillsStepsNote").textContent = stillDefaults.stillsSteps
    ? `${stillDefaults.stillsSteps} steps at both sizes. Turbo models look good at 4–8; more is slower and rarely better.`
    : `Automatic: ${largeStills ? 8 : 4} steps at this size (4 at Small, 8 at Large).`;
  const seedNote = $("#stillsSeedNote");
  seedNote.textContent = stillDefaults.stillsSeed
    ? "Same seed every time, so the same prompt gives the same image."
    : "A new random seed each time you press Create Image.";
  const lastStills = (selectedShot() || {}).stills || {};
  const lastSeed = lastStills.start && lastStills.start.seed;
  if (lastSeed && lastSeed !== stillDefaults.stillsSeed) {
    const keep = el("button", "btn btn-ghost btn-sm", `Keep seed ${lastSeed}`);
    keep.dataset.seed = lastSeed;
    keep.title = "Fix the seed this shot's current stills were made with";
    seedNote.append(" ", keep);
  }

  const ttsSel = $("#ttsEngine");
  if (ttsSel.dataset.built !== "1") {
    ttsSel.textContent = "";
    // Status is shown by the Online/Offline chip beside the dropdown.
    state.tts.forEach((e) => {
      const o = el("option", null, e.label);
      o.value = e.id;
      ttsSel.appendChild(o);
    });
    ttsSel.dataset.built = "1";
  }
  // While "+ Add" is open, the dropdown shows the draft — leave it alone.
  if (!ttsAddingNew()) {
    const chosenTts = state.board.defaults.tts || "none";
    ttsSel.value = chosenTts;
    const eng = state.tts.find((e) => e.id === chosenTts);
    const noteBox = $("#ttsNote");
    const recordingLines = shots().filter((raw) =>
      (raw.dialogue || "").trim() &&
      (raw.dialogueSource || "auto") === "recording" &&
      !raw.dialogueAudioUrl
    ).length;
    if (eng && !eng.healthy && eng.id !== "none") {
      noteBox.textContent = eng.message || "This speech engine is unavailable.";
    } else if (recordingLines) {
      noteBox.textContent =
        `${recordingLines} dialogue shot${recordingLines === 1 ? "" : "s"} still need a generated recording. ` +
        "Select this engine, then use Generate in each shot's Dialogue panel before rendering.";
    } else {
      noteBox.textContent = eng && eng.id === "none" ? (eng.message || "") : "";
    }
    noteBox.className = eng && !eng.healthy && eng.id !== "none" || recordingLines ? "field-warn" : "field-note";
    const chip = $("#ttsStatus");
    chip.hidden = !eng || eng.id === "none";
    chip.dataset.status = eng?.healthy ? "online" : "offline";
    chip.textContent = eng?.healthy ? "Online" : "Offline";
    chip.title = eng && !eng.healthy ? eng.message || "" : "";
    paintStartButton($("#btnStartTts"), "tts", eng);
  }
  $("#btnEditTtsService").disabled = !ttsSel.value || ttsSel.value === "none";

  const llmSel = $("#llmService");
  const llmAll = (state.info.llm && state.info.llm.services) || [];
  if (llmSel.dataset.built !== "1" && llmAll.length) {
    llmSel.textContent = "";
    llmAll.forEach((sv) => {
      // Status is shown by the Online/Offline chip beside the dropdown.
      const o = el("option", null,
        sv.id === "none" || !sv.model ? sv.label : `${sv.label} · ${sv.model}`);
      o.value = sv.id;
      llmSel.appendChild(o);
    });
    llmSel.dataset.built = "1";
  }
  // While "+ Add" is open, the dropdown shows the draft — leave it alone.
  if (!llmAddingNew()) {
    const chosenLlm =
      state.board.defaults.llm || (state.info.llm && state.info.llm.default) || "none";
    llmSel.value = chosenLlm;
    const sv = llmAll.find((x) => x.id === chosenLlm);
    const llmNote = $("#llmNote");
    llmNote.textContent = sv && !sv.healthy
      ? sv.message
      : sv && sv.id !== "none"
      ? "Rewrites are shown for approval before they replace anything."
      : !llmConfigs().length
      ? "No LLM services yet — click + Add to set one up."
      : "";
    llmNote.className = sv && !sv.healthy ? "field-warn" : "field-note";
    const chip = $("#llmStatus");
    chip.hidden = !sv || sv.id === "none";
    chip.dataset.status = sv?.healthy ? "online" : "offline";
    chip.textContent = sv?.healthy ? "Online" : "Offline";
    chip.title = sv && !sv.healthy ? sv.message || "" : "";
    paintStartButton($("#btnStartLlm"), "llm", sv);
  }
  $("#btnEditLlmService").disabled = !llmSel.value || llmSel.value === "none";


  const stepsInput = $("#defSteps");
  stepsInput.disabled = chosenEngine === "ltx-2.5";
  $("#defStepsHint").textContent = stepsInput.disabled ? "LTX-2.5 distilled uses 8 steps" : "final renders · 16–20 recommended";
  if (document.activeElement !== stepsInput) {
    stepsInput.value = stepsInput.disabled ? 8 : state.board.defaults.steps || 8;
  }

  renderCast();


}

/* --- rail text fields: click to edit in a larger window ------------------

   Scene description, Render style and Background sound effects are long
   paragraphs, and the rail is too narrow to write them in. The rail boxes are
   read-only previews; clicking one opens #fieldEditor with a tall editing
   area and the Rewrite button. Edits write straight to the board as you type
   (same as the old rail boxes did), so closing the window never loses text. */
const FIELD_EDITORS = {
  sceneDescription: {
    title: "Scene description", sub: "reused every shot", input: "#sceneDescription",
    wand: (svc) =>
      `Restyle the scene description using ${svc.label} (${svc.model}). ` +
      `Takes up to a minute on a local model, and shows you the result ` +
      `before changing anything.`,
    replaced: "Scene description replaced. Undo by editing it back — the old text is above.",
  },
  renderStyle: {
    title: "Render style", sub: "reused in every shot", input: "#renderStyle",
    wand: (svc) =>
      `Restyle the render style using ${svc.label} (${svc.model}): the look only — ` +
      `medium, lens, light and colour. Takes up to a minute on a local model, and ` +
      `shows you the result before changing anything.`,
    replaced: "Render style replaced. Undo by editing it back — the old text is above.",
  },
  soundscape: {
    title: "Background sound effects", sub: "rendered by H3 into every shot", input: "#soundscape",
    wand: (svc) =>
      `Restyle the background sound effects using ${svc.label} (${svc.model}). ` +
      `Takes up to a minute on a local model, and shows you the result ` +
      `before changing anything.`,
    replaced: "Background sound effects replaced. Undo by editing it back — the old text is above.",
  },
};
let fieldEditorKey = null;

/* The one place a field's text is written, whether typed or accepted from a
   rewrite: board, the rail preview, the open editor, and the resolved prompt. */
function setBoardField(key, text) {
  if (!state.board) return;
  state.board[key] = text;
  const cfg = FIELD_EDITORS[key];
  if (cfg) $(cfg.input).value = text;
  if (fieldEditorKey === key && $("#fieldEditorText").value !== text) $("#fieldEditorText").value = text;
  markDirty();
  updateResolvedPreview();
}

function openFieldEditor(key) {
  const cfg = FIELD_EDITORS[key];
  if (!cfg || !state.board) return;
  fieldEditorKey = key;
  $("#fieldEditorTitle").textContent = cfg.title;
  $("#fieldEditorSub").textContent = `— ${cfg.sub}`;
  const ta = $("#fieldEditorText");
  ta.value = state.board[key] || "";
  ta.placeholder = $(cfg.input).placeholder;
  $("#fieldEditorProposalSlot").innerHTML = "";
  // Built fresh each time the window opens, so it reflects the language model
  // that is configured right now and starts with no stale "rewriting…" state.
  $("#fieldEditorWandSlot").replaceChildren(
    wandButton({
      title: cfg.wand,
      slot: () => $("#fieldEditorProposalSlot"),
      rewrite: () => API.rewrite(state.slug, { field: key, text: $("#fieldEditorText").value }),
      onUse: (text) => {
        setBoardField(key, text);
        toast(cfg.replaced);
      },
    })
  );
  $("#fieldEditor").hidden = false;
  ta.focus();
  ta.setSelectionRange(ta.value.length, ta.value.length);
}

function closeFieldEditor() {
  fieldEditorKey = null;
  $("#fieldEditor").hidden = true;
  $("#fieldEditorProposalSlot").innerHTML = "";
}

function setupFieldEditor() {
  for (const key of Object.keys(FIELD_EDITORS)) {
    const box = $(FIELD_EDITORS[key].input);
    box.addEventListener("click", () => openFieldEditor(key));
    box.addEventListener("keydown", (e) => {
      if (e.key === "Enter") { e.preventDefault(); openFieldEditor(key); }
    });
  }
  $("#fieldEditorText").addEventListener("input", (e) => {
    if (fieldEditorKey) setBoardField(fieldEditorKey, e.target.value);
  });
  $("#fieldEditorClose").addEventListener("click", closeFieldEditor);
  // Close on a backdrop click; a press that started inside the card never
  // gets here (see "dialogs: close on the backdrop only…" near the top).
  const modal = $("#fieldEditor");
  modal.addEventListener("click", (e) => { if (e.target === modal) closeFieldEditor(); });
  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape" && !modal.hidden) closeFieldEditor();
  });
}

/* --- Settings → Soundtrack ----------------------------------------------- */

/* Music for the whole cut, kept apart from the Background sound effects H3
   renders into each shot. Whether it can be generated yet is the server's
   call — every shot needs a clip first, so the cut's length is known (see
   server/soundtrack/board.py) — and this tab only shows the answer. A board
   from before the tab existed with a background file attached keeps using
   that file as its soundtrack. */
function soundtrackOpts() {
  if (!state.board.soundtrack) {
    const legacy = !!(state.board.assembly || {}).backgroundAudio;
    state.board.soundtrack = legacy ? { enabled: true, source: "upload" } : { enabled: false, source: "generate" };
  }
  return state.board.soundtrack;
}

function soundtrackEngines() {
  return (state.info && state.info.soundtrack && state.info.soundtrack.engines) || [];
}

const SOUNDTRACK_DEFAULTS = { model: "sm-music", referenceStrength: 0.5, duck: true, duckDb: 12, duckAttack: 0.15, duckRelease: 0.5 };

function soundtrackChanged({ repaint = false } = {}) {
  markDirty();
  if (repaint) renderSoundtrackSettings();
  // The status depends on the saved board, so ask again once this lands.
  clearTimeout(soundtrackChanged._t);
  soundtrackChanged._t = setTimeout(() => saveNow().then(refreshSoundtrackStatus), 800);
}

async function refreshSoundtrackStatus() {
  if (!state.slug) return;
  const slug = state.slug;
  try {
    const st = await API.soundtrackStatus(slug);
    if (state.slug !== slug) return;
    state.soundtrackStatus = st;
  } catch (err) {
    state.soundtrackStatus = { state: "blocked", message: err.message };
  }
  paintSoundtrackStatus();
}

function renderSoundtrackSettings() {
  const host = $("#soundtrackSettings");
  if (!host || !state.board) return;
  host.innerHTML = "";
  const s = soundtrackOpts();
  const cut = () => (state.board.assembly ||= {});
  const val = (k) => (s[k] ?? SOUNDTRACK_DEFAULTS[k]);

  const toggle = (text, checked, change) => {
    const label = el("label", "toggle");
    const input = el("input"); input.type = "checkbox"; input.checked = !!checked;
    input.addEventListener("change", () => change(input.checked));
    label.append(input, el("span", "toggle-track"), el("span", null, text));
    return label;
  };
  const field = (labelText, control, note) => {
    const f = el("div", "field");
    const l = el("label", null, labelText);
    f.append(l, control);
    if (note) f.appendChild(el("div", "field-note", note));
    return f;
  };
  const number = (key, min, max, step, onChange) => {
    const input = el("input"); input.type = "number";
    input.min = String(min); input.max = String(max); input.step = String(step);
    input.value = String(val(key));
    input.addEventListener("change", () => {
      const n = Number(input.value);
      if (!Number.isFinite(n) || n < min || n > max) { input.value = String(val(key)); return; }
      (onChange || ((v) => { s[key] = v; }))(n);
      soundtrackChanged();
    });
    return input;
  };
  const upload = (label, onRef) => {
    const input = el("input"); input.type = "file"; input.accept = "audio/*";
    input.setAttribute("aria-label", label);
    input.addEventListener("change", async () => {
      if (!input.files[0]) return;
      const slug = state.slug, board = state.board;
      try {
        const ref = await API.uploadRef(slug, input.files[0]);
        if (state.board !== board) return;
        onRef(ref); soundtrackChanged({ repaint: true });
      } catch (err) { toast(err.message, "error"); }
    });
    return input;
  };

  host.appendChild(toggle("Add a soundtrack to the final cut", s.enabled, (on) => {
    s.enabled = on;
    if (on && !s.seed) s.seed = 1 + Math.floor(Math.random() * 2147483646);
    // Asking H3 to leave music out changes every shot's prompt, so it is only
    // switched on for the user while nothing has been rendered with the old one.
    if (on && s.noMusicInShots === undefined) {
      s.noMusicInShots = !shots().some((raw) => (raw.outputs || []).length);
    }
    soundtrackChanged({ repaint: true });
  }));
  if (!s.enabled) {
    host.appendChild(el("div", "field-note",
      "Music is separate from the Background sound effects, which H3 renders into each shot. " +
      "The soundtrack is one continuous piece laid under the whole cut, ducked under dialogue."));
    return;
  }

  const source = el("select");
  for (const [v, t] of [["generate", "Generate with Stable Audio 3"], ["upload", "Use my own audio file"]]) {
    const o = el("option", null, t); o.value = v; source.appendChild(o);
  }
  source.value = s.source || "generate";
  source.addEventListener("change", () => { s.source = source.value; soundtrackChanged({ repaint: true }); });
  host.appendChild(field("Source", source));

  if ((s.source || "generate") === "generate") {
    const engines = soundtrackEngines();
    if (!engines.length) {
      host.appendChild(el("div", "final-warn",
        "No soundtrack engine is set up on this Mac. Run setup/install-stable-audio-3.sh, then restart Storyboard."));
    } else {
      const engineSel = el("select");
      engines.forEach((e) => {
        const o = el("option", null, e.healthy ? e.label : `${e.label} — unavailable`); o.value = e.id; engineSel.appendChild(o);
      });
      const engine = engines.find((e) => e.id === s.engine) || engines.find((e) => e.healthy) || engines[0];
      engineSel.value = engine.id;
      engineSel.addEventListener("change", () => { s.engine = engineSel.value; soundtrackChanged({ repaint: true }); });
      const row = el("div", "field-row");
      row.appendChild(field("Engine", engineSel, engine.healthy ? "" : engine.message));

      const modelSel = el("select");
      (engine.models || []).forEach((m) => {
        const o = el("option", null, `${m.label} · up to ${dur(m.maxSeconds)}${m.installed ? "" : " · not downloaded"}`);
        o.value = m.id; modelSel.appendChild(o);
      });
      modelSel.value = val("model");
      modelSel.addEventListener("change", () => { s.model = modelSel.value; soundtrackChanged(); });
      row.appendChild(field("Model", modelSel));
      host.appendChild(row);
    }

    const promptField = el("div", "field");
    const head = el("div", "rename-row");
    head.append(el("label", null, "Music prompt"), el("span", null));
    const wandSlot = head.lastChild;
    const prompt = el("textarea"); prompt.id = "soundtrackPrompt"; prompt.rows = 4;
    prompt.placeholder = "Music only — e.g. “Heroic orchestral fanfare, soaring brass melody over driving strings and timpani, " +
      "triumphant 1980s adventure film score, builds to a climax, 110 BPM.”";
    prompt.value = s.prompt || "";
    prompt.addEventListener("input", () => { s.prompt = prompt.value; soundtrackChanged(); });
    const proposalSlot = el("div", "proposal-slot");
    wandSlot.appendChild(wandButton({
      title: (svc) =>
        `Turn this into a Stable Audio 3 music prompt using ${svc.label} (${svc.model}). ` +
        `Names of films or composers are rewritten as the style they stand for.`,
      slot: () => proposalSlot,
      rewrite: () => API.rewrite(state.slug, { field: "soundtrackPrompt", text: prompt.value }),
      onUse: (text) => {
        prompt.value = text; s.prompt = text; soundtrackChanged();
        toast("Music prompt replaced. Undo by editing it back — the old text is above.");
      },
    }));
    promptField.append(head, prompt, proposalSlot, el("div", "field-note",
      "Describe genre, instruments, mood and tempo. The model doesn't know film or composer names — " +
      "write “like the Jaws theme” and press Rewrite to turn it into a description of that style."));
    host.appendChild(promptField);

    const refField = el("div", "field");
    refField.appendChild(el("label", null, "Reference audio (optional) — sets the tone"));
    if (s.reference) {
      const row = el("div", "rename-row");
      const remove = el("button", "btn btn-sm", "Remove");
      remove.onclick = () => { s.reference = null; soundtrackChanged({ repaint: true }); };
      row.append(el("span", "field-note", s.reference.label || s.reference.path.split("/").pop()), remove);
      refField.appendChild(row);
      const strength = el("input"); strength.type = "range"; strength.min = "0"; strength.max = "1"; strength.step = "0.05";
      strength.value = String(val("referenceStrength"));
      const shown = el("span", "hint-inline");
      const paint = () => {
        const v = Number(strength.value);
        shown.textContent = ` ${Math.round(v * 100)}% — ${v < 0.35 ? "loose: tempo and mood" : v < 0.7 ? "instruments and feel" : "close: may keep the melody"}`;
      };
      paint();
      strength.addEventListener("input", paint);
      strength.addEventListener("change", () => { s.referenceStrength = Number(strength.value); soundtrackChanged(); });
      const sl = el("label", "field-note", "Reference strength"); sl.appendChild(shown);
      refField.append(sl, strength);
    } else {
      refField.appendChild(upload("Soundtrack reference audio", (ref) => { s.reference = ref; }));
    }
    refField.appendChild(el("div", "field-note",
      "Use music you own or are licensed to use. At high strength the result can reproduce the reference's melody."));
    host.appendChild(refField);

    const seedRow = el("div", "rename-row");
    const seed = number("seed", 0, 2147483647, 1);
    const reroll = el("button", "btn btn-sm", "New seed");
    reroll.title = "Same prompt, a different piece of music";
    reroll.onclick = () => { s.seed = 1 + Math.floor(Math.random() * 2147483646); soundtrackChanged({ repaint: true }); };
    seedRow.append(seed, reroll);
    host.appendChild(field("Seed", seedRow, "The same seed and settings always give the same music."));

    const status = el("div", "soundtrack-status"); status.id = "soundtrackStatus";
    host.appendChild(status);
  } else {
    const f = el("div", "field");
    f.appendChild(el("label", null, "Audio file (loops if shorter than the cut)"));
    const ref = cut().backgroundAudio;
    if (ref) {
      const row = el("div", "rename-row");
      const remove = el("button", "btn btn-sm", "Remove");
      remove.onclick = () => { delete cut().backgroundAudio; soundtrackChanged({ repaint: true }); };
      row.append(el("span", "field-note", ref.label || ref.path.split("/").pop()), remove);
      f.appendChild(row);
      if (ref.url) {
        // Play the uploaded file back here, so it can be checked without leaving Settings.
        const player = el("audio", "soundtrack-player");
        player.controls = true; player.preload = "none";
        // A replaced file can keep its name: the content hash stops the browser playing the old one.
        player.src = ref.contentHash && !ref.url.includes("?") ? `${ref.url}?v=${ref.contentHash.slice(0, 12)}` : ref.url;
        f.appendChild(player);
      }
    } else {
      f.appendChild(upload("Soundtrack audio file", (r) => { cut().backgroundAudio = r; }));
    }
    host.appendChild(f);
    host.appendChild(toggle("Scenes with a line sing to this soundtrack (lip-sync)", !!s.lipSync, (on) => {
      s.lipSync = on; soundtrackChanged();
    }));
    host.appendChild(el("div", "field-note",
      "For a music video. Each scene with lyrics in Dialogue (H3 native speech) and its own audio muted in the " +
      "final cut is rendered against its own part of the song, so the singer's lips follow the real vocal. Put " +
      "the words sung in that part of the song in Dialogue. A scene whose audio is not muted keeps its spoken " +
      "line as usual. It changes the shot prompt, and moving or trimming an earlier scene changes which part " +
      "later scenes sing, so they need rendering again."));
  }

  host.appendChild(el("div", "card-heading-title soundtrack-subhead", "Mix"));
  const volume = el("input"); volume.type = "number"; volume.min = "0"; volume.max = "2"; volume.step = "0.05";
  volume.value = String(cut().backgroundVolume ?? 0.15);
  volume.addEventListener("change", () => {
    const n = Number(volume.value);
    if (!Number.isFinite(n) || n < 0 || n > 2) return;
    cut().backgroundVolume = n; soundtrackChanged();
  });
  host.appendChild(field("Soundtrack volume (1 = as generated)", volume));
  host.appendChild(toggle("Duck the music under dialogue", val("duck"), (on) => { s.duck = on; soundtrackChanged({ repaint: true }); }));
  if (val("duck")) {
    const row = el("div", "field-row");
    row.append(
      field("Duck by (dB)", number("duckDb", 0, 30, 1)),
      field("Dip ahead (s)", number("duckAttack", 0, 2, 0.05)),
      field("Recover (s)", number("duckRelease", 0, 5, 0.05)),
    );
    host.appendChild(row);
    host.appendChild(el("div", "field-note",
      "Timed from each recorded line, so the music dips just before the first word and comes back after the last. " +
      "Shots where H3 speaks the line itself are ducked for their whole length."));
  }
  host.appendChild(toggle("Ask H3 to leave music out of each shot", !!s.noMusicInShots, (on) => {
    s.noMusicInShots = on; soundtrackChanged();
  }));
  host.appendChild(el("div", "field-note",
    "Stops H3 composing its own music per shot under the soundtrack. It changes the shot prompt, " +
    "so shots already rendered show as changed until re-rendered."));
  paintSoundtrackStatus();
}

function paintSoundtrackStatus() {
  const box = $("#soundtrackStatus");
  if (!box) return;
  box.innerHTML = "";
  const st = state.soundtrackStatus;
  if (!st) { box.appendChild(el("div", "field-note", "Checking the cut…")); return; }
  const warn = ["waiting", "blocked", "stale"].includes(st.state);
  box.appendChild(el("div", warn ? "final-warn" : "field-note", st.message || ""));
  if (st.seconds != null) {
    let line = `Cut length ${dur(st.seconds)}`;
    if (st.loops) line += ` — this model tops out at ${dur(st.maxSeconds)}, so the music loops after that. Medium goes to ${dur(380)}.`;
    box.appendChild(el("div", "field-note", line));
  }
  const r = st.render;
  if (r && r.url) {
    const audio = el("audio"); audio.controls = true; audio.preload = "none"; audio.src = r.url;
    box.append(audio, el("div", "field-note",
      `${st.state === "current" ? "Current" : "Previous"}: ${dur(r.seconds)} · ${r.model} · seed ${r.seed}`));
  }
  const busy = !!(state.status && (state.status.busy || (state.status.stills && state.status.stills.busy)));
  const go = el("button", "btn btn-sm btn-primary", st.state === "current" ? "Up to date" : "Generate now");
  go.disabled = busy || state.soundtrackGenerating || !["ready", "stale"].includes(st.state);
  if (busy) go.title = "Wait for the render to finish — the music model shares memory with it.";
  if (state.soundtrackGenerating) go.textContent = "Generating…";
  go.onclick = async () => {
    state.soundtrackGenerating = true; paintSoundtrackStatus();
    try {
      await saveNow();
      const res = await API.generateSoundtrack(state.slug);
      state.soundtrackStatus = res.status;
      if (res.status && res.status.render) state.board.soundtrackRender = res.status.render;
      toast(res.note.message);
    } catch (err) {
      toast(err.message, "error");
      if (err.payload && err.payload.status) state.soundtrackStatus = err.payload.status;
    } finally {
      state.soundtrackGenerating = false; paintSoundtrackStatus();
    }
  };
  const acts = el("div", "final-actions"); acts.appendChild(go);
  box.appendChild(acts);
}

async function renderVideoFilterSettings() {
  const host = $("#videoFilterSettings");
  const slug = state.slug;
  const loading = el("div", "field-note", "Loading filters…");
  host.replaceChildren(loading);
  let filters;
  try {
    ({ filters } = await API.videoFilters());
  } catch (err) {
    loading.textContent = err.message;
    return;
  }
  if (state.slug !== slug || !host.contains(loading)) return;

  const paint = () => {
    const cut = () => (state.board.assembly ||= {});
    const current = state.board.assembly?.pictureFilter;
    const plugin = filters.find(f => f.id === current?.id);
    const choices = [["", "None"], ...filters.map(f => [f.id, f.label])];
    if (current && !plugin) choices.push([current.id, `${current.id} (unavailable)`]);
    const picker = select(choices, current?.id || "", (id) => {
      if (state.slug !== slug) return;
      if (!id) delete cut().pictureFilter;
      else {
        const next = filters.find(f => f.id === id);
        if (!next) return;
        cut().pictureFilter = next.amount ? {id, amount: next.amount.default} : {id};
      }
      markDirty();
      paint();
    });
    picker.setAttribute("aria-label", "Assembly filter");
    host.replaceChildren(field("Filter", picker, "applied to the whole picture at assembly"));
    if (!plugin) return;

    const result = el("div", "filter-preview");
    result.setAttribute("aria-live", "polite");
    let amount = null;
    if (plugin.amount) {
      amount = el("input");
      amount.type = "range";
      amount.min = "0";
      amount.max = "100";
      amount.step = "1";
      amount.value = String(current.amount ?? plugin.amount.default);
      amount.setAttribute("aria-label", plugin.amount.label);
      const readout = el("output", "field-note", amount.value);
      amount.addEventListener("input", () => {
        if (state.slug !== slug) return;
        cut().pictureFilter.amount = Number(amount.value);
        readout.textContent = amount.value;
        result.replaceChildren();
        markDirty();
      });
      const group = el("div");
      group.append(amount, readout);
      host.appendChild(field(plugin.amount.label, group));
    }

    const clips = shots().map((shot, i) => ({ shot, i }))
      .filter(({ shot }) => (shot.outputs || []).some(url => hasExt(url, "mp4")));
    if (!clips.length) {
      host.appendChild(el("div", "field-note", "Render a scene to preview the filter."));
      return;
    }
    const selected = clips.find(entry => entry.shot.id === state.selectedId) || clips[0];
    const scenes = select(clips.map(({ shot, i }) => [shot.id, `${i + 1} · ${shot.title || "Scene"}`]),
      selected.shot.id, () => result.replaceChildren());
    scenes.setAttribute("aria-label", "Preview scene");
    const test = el("button", "btn btn-sm", "Generate test clip");
    test.type = "button";
    test.onclick = async () => {
      if (state.slug !== slug) return;
      const controls = [picker, amount, scenes, test].filter(Boolean);
      for (const control of controls) control.disabled = true;
      result.replaceChildren(el("div", "field-note", "Generating test clip…"));
      try {
        const preview = await API.previewVideoFilter(slug, scenes.value, cut().pictureFilter);
        const video = el("video");
        video.controls = true;
        video.preload = "metadata";
        video.src = preview.url;
        result.replaceChildren(video);
      } catch (err) {
        result.replaceChildren(el("div", "field-warn", err.message));
      } finally {
        for (const control of controls) control.disabled = false;
      }
    };
    host.append(field("Preview scene", scenes), test, result);
  };
  paint();
}

/* --- Settings → Publishing → Title overlay ------------------------------------ */

/* A channel tag such as "Hey it's Gwen" burned into final.mp4 when it is
   assembled, and the cut's export size (server/title_overlay.py). Both live in
   board.assembly, so changing either marks the assembled cut out of date. */
function renderTitleOverlaySettings() {
  const host = $("#titleOverlaySettings");
  if (!host || !state.board) return;
  host.innerHTML = "";
  const cut = () => (state.board.assembly ||= {});
  const o = () => (cut().textOverlay ||= { enabled: false, text: "", highlight: "", position: "bottom" });
  const changed = ({ repaint = false } = {}) => {
    markDirty();
    if (repaint) renderTitleOverlaySettings();
  };
  const toggle = (text, checked, change) => {
    const label = el("label", "toggle");
    const input = el("input"); input.type = "checkbox"; input.checked = !!checked;
    input.addEventListener("change", () => change(input.checked));
    label.append(input, el("span", "toggle-track"), el("span", null, text));
    return label;
  };
  const field = (labelText, control, note) => {
    const f = el("div", "field");
    f.append(el("label", null, labelText), control);
    if (note) f.appendChild(el("div", "field-note", note));
    return f;
  };
  const text = (key, placeholder) => {
    const input = el("input"); input.type = "text"; input.maxLength = 80;
    input.autocomplete = "off"; input.placeholder = placeholder;
    input.value = o()[key] || "";
    input.addEventListener("input", () => { o()[key] = input.value; changed(); });
    return input;
  };
  const on = !!(cut().textOverlay && cut().textOverlay.enabled);
  host.appendChild(toggle("Add a title to the final cut", on, (v) => { o().enabled = v; changed({ repaint: true }); }));
  if (on) {
    host.appendChild(field("Text", text("text", "e.g. Hey it's Gwen")));
    const row = el("div", "field-row");
    const where = el("select");
    for (const [value, label] of [["bottom", "Bottom — clear of YouTube's buttons"], ["top", "Top"]]) {
      const opt = el("option", null, label); opt.value = value; where.appendChild(opt);
    }
    where.value = o().position || "bottom";
    where.addEventListener("change", () => { o().position = where.value; changed(); });
    row.append(field("Words in gold", text("highlight", "e.g. Gwen")), field("Position", where));
    host.appendChild(row);
    host.appendChild(el("div", "field-note",
      "Avenir Next Heavy, white with the gold words, a soft shadow and a dark gradient behind it. " +
      "Long text is shrunk to stay within 70% of the width, so it never runs under a Short's like and share buttons."));
  }
  // A 768p board has Settings -> Frame size -> Upscale instead (1080p, 2K or
  // 4K, AI or resize); this switch stays reachable there only to turn it off.
  if (upscaleEligible() && !cut().upscale1080) return;
  host.appendChild(toggle("Export the final cut at 1080p", !!cut().upscale1080, (v) => {
    cut().upscale1080 = v; changed();
  }));
  host.appendChild(el("div", "field-note", upscaleEligible()
    ? "At 768p, use Settings → Video → Frame size → Upscale instead, which also offers 2K, 4K and AI upscaling."
    : "For YouTube: a 544×960 render is exported at 1080×1920 (and 960×544 at 1920×1080), so the title is sharp. " +
      "Scenes keep the frame size set in Video. Only the assembled file is scaled."));
}

function renderYouTubeExportSettings() {
  const host = $("#youtubeExportSettings");
  if (!host || !state.board) return;
  const toggle = (text, checked, change) => {
    const label = el("label", "toggle");
    const input = el("input"); input.type = "checkbox"; input.checked = !!checked;
    input.addEventListener("change", () => change(input.checked));
    label.append(input, el("span", "toggle-track"), el("span", null, text));
    return label;
  };
  host.replaceChildren(
    toggle("Create YouTube copy", state.board.assembly?.youtubeCopy === true, (enabled) => {
      const cut = (state.board.assembly ||= {});
      if (enabled) cut.youtubeCopy = true;
      else delete cut.youtubeCopy;
      markDirty();
    }),
    el("div", "field-note", "Save a bitrate-capped final-youtube.mp4 alongside the master after a complete assembly.")
  );
}

/* --- the assembled cut --------------------------------------------------- */

/* The board-level artefact, so it sits with the other board-level things
   rather than in the per-shot preview. Its whole job is to be visibly absent
   when it has not been built: a folder of clips and no video is the failure
   this panel exists to make obvious. */
function globalOverlayControl(busy) {
  const board = state.board, slug = state.slug;
  const overlay = board.assembly?.globalOverlay;
  const group = el("fieldset", "cut-settings-group global-overlay");
  group.disabled = busy;
  group.appendChild(el("legend", null, "Global video overlay"));
  // The buttons below open this; the browser's own file control stays hidden.
  const file = el("input");
  file.type = "file";
  file.hidden = true;
  file.accept = ".mp4,.mov,.m4v,.webm,.mkv";
  file.setAttribute("aria-label", "Global overlay video file");
  const mode = el("select");
  mode.add(new Option("Replace full frame", "full"));
  mode.add(new Option("Replace green screen", "green"));
  mode.value = overlay?.mode || "full";
  mode.setAttribute("aria-label", "Global overlay mode");
  const tolerance = greenToleranceInput(overlay?.tolerance);
  const floating = floatingBoxInputs(overlay?.pip);
  const fullSize = el("label", null);
  const fullSizeOn = el("input");
  fullSizeOn.type = "checkbox";
  fullSizeOn.checked = overlay?.fullSize === true;
  fullSize.append(fullSizeOn, " Assemble at this video's size");
  fullSize.title = "Makes the final video as large as this one, up to 4K, so small text stays sharp. Scenes are not rendered again.";
  const showControls = () => {
    tolerance.label.hidden = floating.label.hidden = mode.value !== "green";
    floating.sliders.hidden = mode.value !== "green" || !floating.on.checked;
  };
  showControls();
  const settings = () => ({mode: mode.value, tolerance: Number(tolerance.input.value), pip: floating.value(),
                           fullSize: fullSizeOn.checked});
  const note = el("div", "field-note", "Starts at 00:00:00:00. The video plays once over the final cut and keeps the storyboard audio.");
  async function saveOverlay(value) {
    // Board saves leave the overlay alone, so it goes through its own endpoint.
    group.disabled = true;
    try {
      const res = await req("POST", "/api/boards/" + encodeURIComponent(slug) + "/global-overlay",
        value ? {path: value.path, mode: value.mode, tolerance: value.tolerance, pip: value.pip,
                 fullSize: value.fullSize} : {remove: true});
      if (state.slug !== slug || !state.board) return;
      takeGlobalOverlay(res.globalOverlay || undefined);
      renderPreview();
      await saveNow();  // re-answers whether the final video is out of date
      if (state.slug === slug) renderPreview();
    } catch (err) {
      note.textContent = err.message;
      group.disabled = busy;
    }
  }
  file.onchange = async () => {
    const selected = file.files[0];
    if (!selected) return;
    group.disabled = true;
    note.textContent = "Uploading overlay video…";
    try {
      const ref = await req("POST", "/api/boards/" + encodeURIComponent(slug) + "/overlay-video",
        selected, {"Content-Type": selected.type || "application/octet-stream",
                   "X-Filename": selected.name.replace(/[^\x20-\x7e]/g, "_")});
      await saveOverlay({...ref, ...settings()});
    } catch (err) { note.textContent = err.message; group.disabled = false; }
    file.value = "";  // so the same file can be chosen again
  };
  const changed = () => {
    showControls();
    if (overlay) saveOverlay({...overlay, ...settings()});
  };
  mode.onchange = tolerance.input.onchange = floating.on.onchange = fullSizeOn.onchange = changed;
  for (const input of Object.values(floating.inputs)) input.onchange = changed;
  const fileRow = el("div", "overlay-file");
  const name = el("span", overlay ? "overlay-name" : "overlay-name empty",
    overlay ? overlay.label || overlay.path : "No video added");
  if (overlay) name.title = name.textContent;
  const choose = el("button", "btn btn-sm", overlay ? "Replace" : "Choose video");
  choose.type = "button";
  choose.onclick = () => file.click();
  fileRow.append(name, choose);
  if (overlay) {
    const remove = el("button", "btn btn-sm overlay-remove", "🗑");
    remove.type = "button";
    remove.title = "Remove overlay";
    remove.setAttribute("aria-label", remove.title);
    remove.onclick = () => saveOverlay(null);
    fileRow.append(remove);
  }
  group.append(file, fileRow, mode, fullSize, tolerance.label, floating.label, floating.sliders, note);
  return group;
}

function renderCutSettings(host, busy) {
  // A card like the others on this tab, closed until its heading is clicked.
  const details = el("details", "panel cut-settings");
  details.open = !!state.cutSettingsOpen;
  details.addEventListener("toggle", () => { state.cutSettingsOpen = details.open; });
  const summary = el("summary", "cut-settings-summary");
  summary.append(
    cardHeading("Continuity & dialogue", "scene chaining and speech preparation"),
    el("span", "cut-settings-chevron"));
  summary.lastChild.setAttribute("aria-hidden", "true");
  const body = el("div", "cut-settings-body");
  details.append(summary, body);
  const continuity = el("div", "cut-settings-group");
  body.appendChild(continuity);
  const chain = el("button", "btn btn-sm", "Chain all scenes from their previous shot");
  chain.title = "Chains that already skip back to an earlier shot are kept";
  chain.disabled = busy || shots().length < 2;
  chain.onclick = async () => {
    const manual = shots().filter((s, i) => i > 0 && s.startRef && s.startRef.kind !== "chain");
    if (manual.length && !(await ask({ title: "Chain all scenes", okLabel: "Replace them",
      message: `${manual.length} shot(s) already have a manually chosen Start frame. Replace them with a chain from the previous shot?` }))) return;
    shots().forEach((s, i, all) => {
      // A chain that deliberately skips back past a cutaway is kept.
      const src = s.startRef && s.startRef.kind === "chain" ? shotIndex(s.startRef.from) : -1;
      if (src >= 0 && src < i - 1) return;
      s.startRef = i ? chainRef(all[i - 1].id) : null;
    });
    markDirty(); render();
  };
  const prepare = el("button", "btn btn-sm", "Prepare all dialogue");
  prepare.disabled = busy || state.dialoguePreparing;
  prepare.onclick = async () => {
    prepare.disabled = true;
    try {
      await saveNow();
      state.status = await API.prepareDialogue(state.slug);
      state.awaitingBatch = true; startPolling(); render();
    } catch (err) { toast(err.message, "error"); prepare.disabled = false; }
  };
  const buttons = el("div", "cut-settings-actions");
  buttons.append(chain, prepare);
  continuity.append(buttons, el("div", "field-note",
    "Current takes are reused; missing or changed recordings are generated. Native speech is created during video rendering."));
  host.appendChild(details);
}

function renderBoundaryReview(host, raw, idx) {
  if (idx < 1) return;
  const previous = shots()[idx - 1];
  const clip = s => (s.renderedDialogueSource !== "native" && s.dubUrl) || (s.outputs || []).find(u => hasExt(u, "mp4"));
  if (!clip(previous) || !clip(raw)) return;
  const panel = el("details", "panel");
  panel.appendChild(el("summary", null, "Review the cut from the previous scene"));
  const row = el("div", "boundary-review");
  for (const [scene, ending] of [[previous, true], [raw, false]]) {
    const cell = el("div");
    const video = el("video"); video.src = clip(scene); video.controls = true; video.preload = "metadata";
    video.muted = outputMuted() || !!scene.muteAudio;
    let begin = 0, end = 0;
    video.addEventListener("loadedmetadata", () => {
      end = Math.max(0, video.duration - (scene.trimOut || 0));
      begin = ending ? Math.max(scene.trimIn || 0, end - 1.5) : (scene.trimIn || 0);
      if (!ending) end = Math.min(end, begin + 1.5);
      video.currentTime = begin;
    });
    video.addEventListener("play", () => { if (video.currentTime >= end) video.currentTime = begin; });
    video.addEventListener("timeupdate", () => { if (end && video.currentTime >= end) video.pause(); });
    cell.append(el("div", "field-note", ending ? "Previous ending" : "Current opening"), video); row.appendChild(cell);
  }
  panel.append(row, el("div", "field-note", "Review trimmed boundaries before assembling; transitions appear in the final cut."));
  host.appendChild(panel);
}

// From the shots as planned, not any rendered clip, so it works pre-render.
// Still-image shots contribute no clip to the cut (see assemble.py), so they
// are excluded; trims are applied the way assemble.py applies them. A crossfade
// plays over the start of its own shot, so it takes nothing off the cut.
function estimatedFinalStats() {
  const counted = shots().filter((raw) => (modelCap(effectiveShotModel(raw)) || {}).kind !== "image");
  const lengths = counted.map((raw) => Math.max(0, (raw.frames || 0) / 24 - (raw.trimIn || 0) - (raw.trimOut || 0)));
  const seconds = Math.max(0, lengths.reduce((a, b) => a + b, 0));
  return { clips: lengths.length, seconds, frames: Math.round(seconds * 24) };
}

function finalLiveText(live) {
  const m = live.message || "";
  return /^(AI upscaling|Encoding the YouTube copy)/.test(m) ? m : `Joining the clips — ${m}`;
}

function renderFinal(host = $("#preview .final-video-content")) {
  if (!host) return;
  const prev = host.querySelector("video");
  if (prev) prev.remove();     // detached, so innerHTML does not destroy it
  host.innerHTML = "";
  const f = state.board.finalVideo;
  const url = finalVideoUrl(f);
  const live = state.status && state.status.assembly;
  const busy = !!(state.status && state.status.busy);
  const why = finalWhy();

  if (live && live.state === "running") {
    host.appendChild(el("div", "final-empty final-live", finalLiveText(live)));
    return;
  }
  if (live && live.state === "failed") {
    host.appendChild(el("div", "final-err", `Not assembled — ${live.message}`));
  }

  if (url) {
    // Carried across rather than rebuilt when the source has not moved: this
    // panel is repainted on every save that changes a badge, and a fresh
    // <video> reloads the file and drops the playhead each time.
    const v = prev && prev.getAttribute("src") === url ? prev : el("video");
    if (v !== prev) v.src = url;
    v.controls = true;
    v.preload = "metadata";
    v.muted = outputMuted();
    const viewport = el("div", "final-video-viewport");
    viewport.appendChild(v);
    host.appendChild(viewport);
    host.appendChild(playbackTimecode(v, "Final"));
    host.appendChild(
      el("div", "final-meta",
         `${f.parts.length} clip(s) · ${dur(f.seconds)} · ${f.url.split("/").pop()}`)
    );
    if (f.missing && f.missing.length) {
      host.appendChild(
        el("div", "final-warn",
           `Incomplete — not rendered: ${f.missing.join(", ")}`)
      );
    }
    if (why) host.appendChild(el("div", "final-warn", `Out of date — ${why}.`));
    if (f.youtubeError) host.appendChild(el("div", "final-warn", f.youtubeError));
    if (f.exportSize) host.appendChild(el("div", "final-meta", `Exported at ${f.exportSize}.`));
    if (f.versions && f.versions.length) {
      const kept = el("div", "final-meta", "Kept to compare: ");
      const old = (state.stale && state.stale.finalVersions) || {};
      f.versions.forEach((v, i) => {
        if (i) kept.appendChild(document.createTextNode(" · "));
        const a = el("a", null, `${v.label} ${v.methodLabel}`);
        a.href = v.url; a.target = "_blank";
        kept.appendChild(a);
        if (old[v.file]) {
          a.title = `Out of date — ${old[v.file]}`;
          kept.appendChild(el("span", "final-version-stale", ` (out of date — ${old[v.file]})`));
        }
      });
      host.appendChild(kept);
    }
    const music = f.soundtrack;
    if (music && ["failed", "skipped"].includes(music.state)) {
      host.appendChild(el("div", "final-warn", `No soundtrack in this cut — ${music.message}`));
    } else if (music && ["generated", "current", "upload"].includes(music.state)) {
      host.appendChild(el("div", "final-meta", "Soundtrack mixed in" +
        (((state.board.soundtrack || {}).duck ?? true) ? ", ducked under dialogue." : ".")));
    }
  }

  host.append(globalOverlayControl(busy), cutTimingSheet(state.slug));

  const silent = shots().filter((raw) => !!dialogueWhy(raw.id));
  if (silent.length) {
    host.appendChild(
      el("div", "final-warn",
         `${silent.length} shot(s) have a spoken line that is not on the clip, ` +
         `so it is missing from the cut: ${silent.map((r) => r.title).join(", ")}.`)
    );
  }

  if (!url) {
    host.appendChild(
      el("div", "final-empty",
         "Not built yet. “Render all” assembles it after the last shot, or " +
         "press Re-Assemble to join whatever is already rendered.")
    );
    const est = estimatedFinalStats();
    host.appendChild(
      el("div", "final-meta final-estimate",
         est.clips
           ? `Estimated once rendered: ${est.clips} clip(s) · ${dur(est.seconds)} · ${est.frames} frames @ 24fps`
           : "No video shots yet, so there is nothing to estimate.")
    );
  }

  renderCutSettings(host, busy);
  const acts = el("div", "final-actions");
  const btn = el("button", "btn btn-sm", url ? "Re-Assemble" : "Assemble now");
  btn.disabled = busy;
  if (busy) btn.title = "A render is running — the clips are still being written.";
  btn.addEventListener("click", () => $("#btnAssemble").click());
  acts.appendChild(btn);
  if (url) {
    const download = el("a", "btn btn-sm btn-primary", "Download");
    download.href = url;
    download.download = downloadFileName(
      state.board.name || state.slug || "Project",
      extensionFromUrl(f.url)
    );
    download.title = "Download the assembled video";
    acts.appendChild(download);

    if (f.youtubeUrl) {
      const youtube = el("a", "btn btn-sm", "Download YouTube copy");
      youtube.href = f.youtubeUrl;
      youtube.download = downloadFileName(`${state.board.name || state.slug || "Project"} - YouTube`, "mp4");
      acts.appendChild(youtube);
    }

    const open = el("a", "btn btn-sm btn-ghost", "Open");
    open.href = url;
    open.target = "_blank";
    acts.appendChild(open);
  }
  host.appendChild(acts);
}

function renderFinalPane() {
  const pane = el("div", "final-box final-video-pane");
  const label = paneHint("Final video", "every shot, in order");
  const content = el("div", "final-video-content");
  pane.append(label, content);
  renderFinal(content);
  return pane;
}

/* --- cast ---------------------------------------------------------------- */

function renderCast() {
  const host = $("#castList");
  host.innerHTML = "";
  const cast = state.board.characters || [];
  if (!cast.length) {
    host.appendChild(
      el("div", "cast-note", "No characters yet. Add one to describe someone who should look and sound the same every time they appear.")
    );
    return;
  }
  cast.forEach((ch) => {
    const row = el("div", "cast-row");
    const av = el("div", "cast-avatar");
    if (ch.image && (ch.image.url || ch.image.path)) {
      const img = el("img");
      img.src = ch.image.url || ch.image.path;
      av.appendChild(img);
    } else {
      av.textContent = (ch.name || "?").slice(0, 1).toUpperCase();
    }
    row.appendChild(av);

    const body = el("div", "cast-body");
    body.appendChild(el("div", "cast-name", ch.name || "(unnamed)"));
    body.appendChild(el("div", "cast-desc", ch.description || "no description"));
    row.appendChild(body);

    const badges = el("div", "cast-badges");
    if (ch.image) badges.appendChild(el("span", "cast-badge", "img"));
    if (ch.voice) badges.appendChild(el("span", "cast-badge", "voice"));
    row.appendChild(badges);

    row.onclick = () => editCharacter(ch);
    host.appendChild(row);
  });
}

/** Modal editor. Name and description are required; media is optional. */
async function editCharacter(existing) {
  const modal = $("#castEditor");
  const isNew = !existing;
  const draft = existing
    ? JSON.parse(JSON.stringify(existing))
    : { id: null, name: "", description: "", image: null, voice: null };

  $("#castEditorTitle").textContent = isNew
    ? "New character"
    : `Edit ${draft.name || "character"}`;
  $("#castName").value = draft.name || "";
  $("#castDesc").value = draft.description || "";
  $("#castVoiceDesc").value = draft.voiceDescription || "";
  $("#castVoiceText").value = draft.voiceText || "";
  /* Cloning and transcription are separate capabilities: the board's speech
     engine may clone a voice and have no speech recognition at all. So the
     button reports on whichever configured service can transcribe, not on the
     selected one. */
  const transcriber = (state.tts || []).find(
    (e) => e.supportsTranscription && e.healthy
  );
  const trBtn = $("#castTranscribe");
  trBtn.onclick = () => autoTranscribe(draft);
  trBtn.disabled = !(draft.voice && draft.voice.path) || !transcriber;
  trBtn.title = !transcriber
    ? "No configured speech service can transcribe. Type the transcript instead."
    : `Transcribe with ${transcriber.label}`;
  const descBtn = $("#castDescribe");
  const descProposal = $("#castDescProposal");
  descProposal.innerHTML = "";
  descBtn.onclick = () => improveDescription(draft);
  $("#castNote").textContent =
    "The image and voice become reference inputs on models that accept them " +
    "(Ref2VA: up to 9 images and 3 voices per shot). On a model without " +
    "reference lists only the description is used. A voice-cloning speech " +
    "engine also needs the transcript above — leave it blank and the server " +
    "will transcribe the clip itself.";

  // NOTE: these are declared in this scope, not inside the Promise below.
  // A function declaration is only hoisted within its own function scope, so
  // defining them in the executor made paint() throw a ReferenceError before
  // the modal was ever unhidden — the dialog simply never appeared.
  // Each opening of the editor is its own session: an image still generating
  // from an earlier one must not land in whichever character is open now.
  const session = (editCharacter.session = (editCharacter.session || 0) + 1);
  const current = () => editCharacter.session === session && !modal.hidden;
  const genBtn = $("#castGenerateImage");
  const genNote = $("#castGenerateNote");
  genNote.textContent = "";
  delete genBtn.dataset.running;
  genBtn.onclick = () => generateCharacterImage();

  const paint = () => {
    mediaSlot($("#castImage"), draft, "image", "Image", "image");
    const gpuBusy = !!(state.status && (state.status.busy ||
      (state.status.stills && state.status.stills.busy)));
    genBtn.disabled = gpuBusy || genBtn.dataset.running === "1";
    genBtn.title = gpuBusy
      ? "Wait for the current render or image to finish"
      : "Create a reference image from the name and description, using the project's image engine and render style";
    mediaSlot($("#castVoice"), draft, "voice", "Voice clip", "audio");
    const llm = currentLLM();
    descBtn.disabled = !(draft.image && draft.image.path) || !llm || !llm.healthy;
    descBtn.title = !(draft.image && draft.image.path)
      ? "Add a reference image first."
      : !llm || !llm.healthy
        ? "No prompt rewriting service is available."
        : `Improve from the reference image with ${llm.label}`;
  };

  function mediaSlot(host, obj, key, label, kind) {
    host.innerHTML = "";
    host.className = "ref-slot";
    host.onclick = () => pickMedia(obj, key, kind);
    const cur = obj[key];
    if (cur) {
      host.classList.add("filled");
      host.title = cur.originalName ? `From ${cur.originalName} — click to replace` : "Click to replace";
      if (kind === "image") {
        const img = el("img");
        img.src = cur.url || cur.path;
        host.appendChild(img);
      } else {
        // An attached clip should be identifiable and audible, not just a
        // word saying it is there: filenames all look alike, and the whole
        // point of a reference voice is how it sounds.
        host.classList.add("ref-slot-audio");
        const l = el("div", "ref-slot-label");
        l.append(
          el("strong", null, "♪ " + (cur.label || "voice clip")),
          el("span", null, cur.originalName
            ? `from ${cur.originalName} — click to change`
            : "attached — click to change")
        );
        host.appendChild(l);
        if (cur.url) {
          const au = el("audio");
          au.src = cur.url;
          au.controls = true;
          au.preload = "none";
          au.className = "ref-slot-player";
          // The slot itself opens the picker; the player must not.
          au.onclick = (e) => e.stopPropagation();
          host.appendChild(au);
        }
      }
      const x = el("button", "clear-ref", "✕");
      x.title = "Remove";
      x.onclick = (e) => {
        e.stopPropagation();
        obj[key] = null;
        if (key === "voice") $("#castTranscribe").disabled = true;
        if (key === "image") descProposal.innerHTML = "";
        paint();
      };
      host.appendChild(x);
    } else {
      const l = el("div", "ref-slot-label");
      l.append(el("strong", null, label), el("span", null, "optional — click to add"));
      host.appendChild(l);
    }
  }

  /* Both kinds go through the picker, which offers what is already in the
     project as well as an upload. Audio used to jump straight to a file
     dialog, which meant a clip already uploaded into refs/ could never be
     attached — you could only upload it a second time. */
  async function pickMedia(obj, key, kind) {
    const typed = $("#castName").value.trim();
    const who = typed || "this character";
    // An image is filed under the character's name (alex-portrait.png).
    // A voice is filed by the server when the character is saved, as the
    // one alex-voice.wav that a new clip replaces (Store._canonical_voices).
    const stem = typed.toLowerCase().replace(/[^a-z0-9]+/g, "-").replace(/^-+|-+$/g, "");
    const chosen = await chooseMedia(
      kind === "image"
        ? `Choose an image for ${who}`
        : `Choose a reference voice for ${who}`,
      kind,
      stem && kind === "image" ? `${stem}-portrait` : ""
    );
    if (!chosen) return;
    obj[key] = chosen;
    // A new clip invalidates a transcript of the old one, and the Transcribe
    // button is only usable once something is attached.
    if (kind === "audio") {
      $("#castVoiceText").value = "";
      draft.voiceText = "";
      $("#castTranscribe").disabled = !transcriber;
    } else {
      descProposal.innerHTML = "";
    }
    paint();
  }

  /* Made from the name and description as typed (the character need not be
     saved yet). The server files it in refs/ and this sets it as the
     character's image; Save keeps it, like any other change here. */
  async function generateCharacterImage() {
    const name = $("#castName").value.trim();
    const description = $("#castDesc").value.trim();
    if (!description) {
      castError("Write the description first — the image is made from it.");
      return;
    }
    castError("");
    genBtn.dataset.running = "1";
    genBtn.disabled = true;
    genNote.textContent = "Generating…";
    // The progress line is under the picture slot, which can be below the fold.
    genNote.scrollIntoView({ block: "nearest", behavior: "smooth" });
    try {
      const image = await generateReferenceImage(
        { name, description, kind: "character" },
        (pct) => { genNote.textContent = `Generating… ${pct}%`; });
      if (!current()) {
        toast(`Generated ${image.label} — it is in refs/ to pick from the image slot.`);
        return;
      }
      draft.image = image;
      descProposal.innerHTML = "";
      genNote.textContent = "Set as the reference image — Save to keep it.";
    } catch (err) {
      if (!current()) {
        toast(`Could not generate an image: ${err.message}`, "error");
        return;
      }
      genNote.textContent = "";
      castError(`Could not generate an image: ${err.message}`);
    } finally {
      if (current()) {
        delete genBtn.dataset.running;
        paint();
      }
    }
  }

  function castError(msg) {
    // Reported in the dialog as well as the toast: an error about something
    // you are doing inside a modal should appear inside that modal.
    const box = $("#castNote");
    box.textContent = msg;
    box.className = msg ? "field-warn" : "cast-note";
    if (msg) toast(msg, "error");
  }

  async function autoTranscribe(obj) {
    const clip = obj.voice && obj.voice.path;
    if (!clip) return;
    const field = $("#castVoiceText");
    const prev = field.value;
    field.value = "transcribing…";
    field.disabled = true;
    try {
      const r = await API.transcribe(clip, state.board.defaults.tts);
      field.value = r.text;
      draft.voiceText = r.text;
      const via = r.engine && r.engine !== state.board.defaults.tts
        ? ` via ${r.engine}`
        : "";
      toast(`Transcribed the reference clip${via} — check it reads correctly.`);
    } catch (err) {
      field.value = prev;
      castError(
        `Could not transcribe: ${err.message} — type what the clip says instead.`
      );
    } finally {
      field.disabled = false;
    }
  }

  async function improveDescription(obj) {
    const image = obj.image && obj.image.path;
    if (!image) return;
    const llm = currentLLM();
    const field = $("#castDesc");
    descProposal.innerHTML = "";
    setRewriteButtonBusy(descBtn, true);
    try {
      const r = await API.describeCharacter(
        image,
        draft.voice && draft.voice.path,
        $("#castName").value.trim(),
        field.value.trim(),
        llm && llm.id
      );
      descProposal.appendChild(
        characterExtractionProposal(
          {
            character: r.character || r.text || "",
            environment: r.environment || "",
          },
          field,
          descProposal
        )
      );
      toast(`Character and environment descriptions proposed by ${r.service}.`);
    } catch (err) {
      castError(`Could not describe the image: ${err.message}`);
    } finally {
      setRewriteButtonBusy(descBtn, false);
      paint();
    }
  }

  function characterExtractionProposal(result, field, slot) {
    const box = el("div", "proposal");
    const character = (result.character || "").trim();
    const environment = (result.environment || "").trim();

    const characterHead = el("div", "proposal-head");
    characterHead.appendChild(el("strong", null, "Character only"));
    box.appendChild(characterHead);
    box.appendChild(el("div", "proposal-body", character));

    const characterActs = el("div", "proposal-acts");
    const useCharacter = el("button", "btn btn-sm btn-primary", "Use character");
    useCharacter.addEventListener("click", () => {
      field.value = character;
      draft.description = character;
      useCharacter.textContent = "Character applied";
      useCharacter.disabled = true;
    });
    characterActs.appendChild(useCharacter);
    box.appendChild(characterActs);

    if (environment) {
      const environmentPart = el("div", "proposal-section");
      const environmentHead = el("div", "proposal-head");
      environmentHead.appendChild(el("strong", null, "Environment / background"));
      environmentPart.appendChild(environmentHead);
      environmentPart.appendChild(el("div", "proposal-body", environment));

      const environmentActs = el("div", "proposal-acts");
      const useEnvironment = el("button", "btn btn-sm", "Use in scene");
      useEnvironment.title = "Replace the current project scene description with this environment description";
      useEnvironment.addEventListener("click", () => {
        const current = (state.board.sceneDescription || "").trim();
        if (current && !window.confirm("Replace the current scene description with this environment description?")) return;
        state.board.sceneDescription = environment;
        $("#sceneDescription").value = environment;
        markDirty();
        useEnvironment.textContent = "Scene updated";
        useEnvironment.disabled = true;
        toast("Environment copied to the scene description.");
      });
      environmentActs.appendChild(useEnvironment);
      environmentPart.appendChild(environmentActs);
      box.appendChild(environmentPart);
    }

    const discard = el("button", "btn btn-sm btn-ghost", "Discard");
    discard.addEventListener("click", () => (slot.innerHTML = ""));
    const discardActs = el("div", "proposal-acts proposal-dismiss");
    discardActs.appendChild(discard);
    box.appendChild(discardActs);
    return box;
  }

  const foot = $("#castFoot");
  foot.innerHTML = "";
  if (!isNew) {
    const del = el("button", "btn btn-sm btn-danger", "Delete character");
    del.onclick = async () => {
      state.board.characters = (state.board.characters || []).filter(
        (c) => c.id !== draft.id
      );
      shots().forEach((sh) => {
        sh.characterIds = (sh.characterIds || []).filter((id) => id !== draft.id);
      });
      modal.hidden = true;
      markDirty();
      await saveNow();
      render();
    };
    foot.appendChild(del);
  } else {
    foot.appendChild(
      el("span", null, "Name and description are required; image and voice are optional.")
    );
  }

  paint();
  modal.hidden = false;
  $("#castName").focus();

  return new Promise((resolve) => {
    const close = () => {
      modal.hidden = true;
      resolve();
    };
    $("#castCancel").onclick = close;
    modal.onclick = (e) => {
      if (e.target === modal) close();
    };
    $("#castSave").onclick = async () => {
      draft.name = $("#castName").value.trim();
      draft.description = $("#castDesc").value.trim();
      draft.voiceDescription = $("#castVoiceDesc").value.trim();
      draft.voiceText = $("#castVoiceText").value.trim();
      if (!draft.name || !draft.description) {
        castError("A character needs both a name and a description.");
        return;
      }
      state.board.characters = state.board.characters || [];
      if (draft.id) {
        const i = state.board.characters.findIndex((c) => c.id === draft.id);
        state.board.characters[i] = draft;
      } else {
        draft.id = "c" + Math.random().toString(36).slice(2, 10);
        state.board.characters.push(draft);
      }
      close();
      markDirty();
      await saveNow();
      render();
    };
  });
}

/* --- strip --------------------------------------------------------------- */

function renderStrip() {
  const strip = $("#strip");
  strip.innerHTML = "";
  wireDragList(strip);
  const importer = $("#importVideoScenes");
  if (importer) { importer.hidden = !videoRecreationEnabled(); importer.onclick = importScenesFromVideo; importer.disabled = !state.board; }
  const recreate = $("#recreateVideo");
  if (recreate) { recreate.hidden = !videoRecreationEnabled() || !state.info?.recreationWorkflow; recreate.onclick = recreateSourceVideo; }

  shots().forEach((raw, i) => {
    const shot = view(raw);
    const card = el("div", "shot-card");
    card.dataset.id = raw.id;
    card.draggable = true;
    if (raw.id === state.selectedId) card.classList.add("selected");

    const thumb = el("div", "shot-thumb");
    if (raw.thumb) {
      const img = el("img");
      img.src = raw.thumb;
      img.alt = "";
      if (shot.status !== "done") {
        img.style.opacity = "0.3";
        img.style.filter = "grayscale(1)";
      }
      // A recorded thumbnail can outlive the file it names — a folder cleaned
      // out, a project copied without its renders. Fall back rather than
      // showing a broken image.
      img.onerror = () => {
        img.remove();
        const ph = el("img", "shot-placeholder");
        ph.src = "assets/shot-placeholder.png";
        ph.alt = "";
        thumb.insertBefore(ph, thumb.firstChild);
      };
      thumb.appendChild(img);
    } else {
      // A generated placeholder rather than empty space, so an unrendered
      // card still reads as a shot. Deliberately low contrast: it is a hint
      // about what is missing, not something competing with real frames.
      const ph = el("img", "shot-placeholder");
      ph.src = "assets/shot-placeholder.png";
      ph.alt = "";
      thumb.appendChild(ph);
      thumb.appendChild(el("div", "shot-thumb-empty", "not rendered"));
    }
    thumb.appendChild(el("span", "shot-index", String(i + 1).padStart(2, "0")));
    if (raw.renderedAs === "draft") {
      thumb.appendChild(el("span", "draft-badge", "DRAFT"));
    }
    if (raw.locked) {
      const b = el("span", "lock-badge", "🔒 LOCKED");
      b.title = "Locked: not edited or re-rendered, whatever the project settings say";
      thumb.appendChild(b);
      card.classList.add("locked");
    }
    const staleReason = staleWhy(raw.id);
    if (staleReason && shot.status !== "running") {
      // Not a status: the clip is real and plays. It is just not a clip of
      // what the board says now, which is exactly the thing that shipped a
      // finished-looking board built from replaced prompts.
      const b = el("span", "stale-badge", "CHANGED");
      b.title = staleReason;
      thumb.appendChild(b);
    }
    if (raw.startRef && raw.startRef.kind === "chain") {
      const problem = chainProblem(raw, i);
      const src = shotIndex(raw.startRef.from);
      const b = el("span", problem ? "chain-badge broken" : "chain-badge");
      b.append(el("span", null, "⛓"), el("span", null,
        problem ? "broken chain" : src === i - 1 ? "chained" : `from ${src + 1}`));
      b.title = problem || `Start frame: ${chainLabel(raw.startRef)}`;
      thumb.appendChild(b);
    }
    card.appendChild(thumb);

    const body = el("div", "shot-body");
    body.appendChild(el("div", "shot-title", raw.title || "Untitled"));
    const cap = modelCap(effectiveShotModel(raw));
    // What will actually render, not just what's configured: draft mode
    // shrinks the frame (see draftGeometry / the backend's own
    // _draft_geometry), so this must track that toggle and
    // the project resolution live rather than always showing the full-size
    // numbers.
    const draftOn = !!(state.board.defaults && state.board.defaults.draft);
    const sketchOn = draftOn && !!state.board.defaults.sketch;
    const [rw, rh] = projectResolution().split("x").map(Number);
    const turbo = turboDraft(raw);
    const frozen = lockedRecord(raw);
    const resLabel = frozen
      ? `${frozen.width}×${frozen.height}` +
        (raw.renderedAs === "draft" ? ` (${frozen.turbo ? "Turbo draft" : "draft"})` : "")
      : draftOn
      ? `${previewGeometry(raw, rw, rh, cap).join("×")} (${sketchOn ? "sketch" : turbo ? "Turbo draft" : "draft"})`
      : projectResolution();
    const stepsLabel = frozen ? frozen.steps
      : turbo ? `${turboDraftSteps()} (Turbo draft)` : sceneSteps(raw);
    // Sketch renders far fewer real frames (see the backend's own comment
    // in prepare()) then stretches the clip back to this same duration, so
    // the length shown here still holds — only the frame count actually
    // generated is different, which is what the (sketch) tag is for.
    body.appendChild(
      el(
        "div",
        "shot-sub",
        `${resLabel}` +
          (cap && cap.kind === "image" ? " · still" : ` · ${fmtDur(raw.frames)}`) +
          ` · ${stepsLabel} steps`
      )
    );

    // The progress bar and phase text go in before the foot row, not after,
    // so the foot row — carrying the running ETA, then the final runtime
    // once done — is always the last child and stays pinned to the same
    // bottom-right spot via .shot-foot's margin-top:auto, in both states.
    // Appending them after foot used to push the ETA up and out of that
    // corner while a shot was still running.
    if (shot.status === "running") {
      const track = el("div", "progress-track");
      const fill = el("div", "progress-fill");
      fill.style.width = `${shot.progress}%`;
      track.appendChild(fill);
      body.appendChild(track);
      if (shot.phase) body.appendChild(el("div", "shot-sub", shot.phase));
    }

    const foot = el("div", "shot-foot");
    const tags = el("span", "shot-tags");
    const up = el("span", "upscale-mark");
    paintUpscaleMark(up, raw, i);
    tags.append(chip(shot.status), up);
    foot.appendChild(tags);
    if (shot.status === "running") {
      const pct = el("span", "queue-pct");
      paintCardProgress(pct, shot);
      foot.appendChild(pct);
    } else if (shot.runtimeSeconds != null) {
      foot.appendChild(el("span", "shot-sub", dur(shot.runtimeSeconds)));
    }
    body.appendChild(foot);
    card.appendChild(body);

    card.addEventListener("click", () => {
      state.selectedId = raw.id;
      state.followRender = false;
      render();
    });
    wireDrag(card, raw, "x");
    strip.appendChild(card);
  });

  const add = el("button", "add-shot");
  add.append(el("span", "plus", "+"), el("span", null, "Add shot"));
  add.addEventListener("click", addShot);
  strip.appendChild(add);

  if (state.scrollStripToSelected) {
    state.scrollStripToSelected = false;
    const card = [...strip.querySelectorAll(".shot-card")].find((c) => c.dataset.id === state.selectedId);
    // inline only: the page itself must not jump vertically.
    if (card) requestAnimationFrame(() => card.scrollIntoView({inline: "center", block: "nearest", behavior: "smooth"}));
  }
}

const SHOT_DRAG_TYPE = "application/x-storyboard-shot";
let activeDragShotId = null;

function clearDropClasses(root = document) {
  root
    .querySelectorAll(".drop-target, .drop-before, .drop-after, .dropping")
    .forEach((n) => {
      n.classList.remove("drop-target", "drop-before", "drop-after", "dropping");
    });
}

function dropAfter(node, axis, e) {
  const r = node.getBoundingClientRect();
  return axis === "y"
    ? e.clientY > r.top + r.height / 2
    : e.clientX > r.left + r.width / 2;
}

/* Shot folders are numbered by position, so a locked shot that changed
   position would lose track of its clip (and the server refuses the save).
   Returns true, after saying why, when *next* would move one. */
/* The one lock control. Its label follows this scene (Lock Scene / Unlock
   Scene); clicking it opens a menu with that action first, then Lock All and
   Unlock All, each saying how many scenes it would change and greyed out when
   it would change none. */
function lockMenu(raw) {
  const all = shots();
  const nLocked = all.filter((s) => s.locked).length;
  const nOpen = all.length - nLocked;
  const wrap = el("span", "menu-wrap");
  wrap.dataset.lockExempt = "";
  const btn = el("button", `btn btn-sm${raw.locked ? " btn-primary" : " btn-ghost"}`,
    `${raw.locked ? "🔓 Unlock Scene" : "🔒 Lock Scene"} ▾`);
  btn.type = "button";
  btn.dataset.lockExempt = "";
  btn.title = "Lock or unlock this scene, or every scene at once";
  btn.setAttribute("aria-haspopup", "menu");
  btn.setAttribute("aria-expanded", "false");
  const menu = el("div", "menu-pop menu-pop-right");
  menu.hidden = true;
  menu.setAttribute("role", "menu");

  const close = () => {
    menu.hidden = true;
    btn.setAttribute("aria-expanded", "false");
    document.removeEventListener("click", onDoc, true);
    document.removeEventListener("keydown", onKey, true);
  };
  const onDoc = (e) => { if (!wrap.isConnected || !wrap.contains(e.target)) close(); };
  const onKey = (e) => { if (e.key === "Escape") close(); };
  const item = (title, hint, enabled, run) => {
    const b = el("button", "menu-item");
    b.type = "button";
    b.dataset.lockExempt = "";
    b.setAttribute("role", "menuitem");
    b.disabled = !enabled;
    b.append(el("span", "menu-item-title", title), el("span", "menu-item-hint", hint));
    b.addEventListener("click", async () => {
      close();
      try { await run(); } catch (err) { toast(err.message, "error"); }
    });
    return b;
  };
  menu.append(
    raw.locked
      ? item("🔓 Unlock this scene",
             "Edit or re-render it. Project settings changed while it was locked will then apply to it.",
             true, () => setShotLocked(raw.id, false))
      : item("🔒 Lock this scene",
             "No edits, renders, takes or dubs, and project setting changes leave it alone.",
             true, () => setShotLocked(raw.id, true)),
    item(`🔒 Lock all scenes${nOpen ? ` (${nOpen})` : ""}`,
         "Every scene that is not locked yet.", nOpen > 0, () => setAllShotsLocked(true)),
    item(`🔓 Unlock all scenes${nLocked ? ` (${nLocked})` : ""}`,
         "Asks first: Render all can then re-render any scene that has changed.",
         nLocked > 0, () => setAllShotsLocked(false)));

  btn.addEventListener("click", () => {
    if (!menu.hidden) { close(); return; }
    menu.hidden = false;
    btn.setAttribute("aria-expanded", "true");
    document.addEventListener("click", onDoc, true);
    document.addEventListener("keydown", onKey, true);
  });
  wrap.append(btn, menu);
  return wrap;
}

function refuseLockedShift(next) {
  const moved = shots().find((s, i) => s.locked && next.indexOf(s) !== i);
  if (!moved) return false;
  toast(
    `Shot ${shotIndex(moved.id) + 1} “${moved.title || "Untitled"}” is locked and would change position — ` +
      "unlock it first, or leave the shots before it where they are.",
    "warn"
  );
  return true;
}

/* Lock or unlock every scene at once. Unlocking asks first: a locked scene is
   what keeps "Render all" from re-rendering hours of finished video, so taking
   that protection off everything deserves a second look. */
async function setAllShotsLocked(locked) {
  const all = shots();
  const affected = all.filter((s) => !!s.locked !== locked).length;
  if (!affected) {
    toast(locked ? "Every scene is already locked." : "No scenes are locked.");
    return;
  }
  if (!locked && !(await ask({ title: "Unlock scenes", okLabel: "Unlock", message:
    `Unlock ${affected === 1 ? "the locked scene" : `all ${affected} locked scenes`}? ` +
    "Render all will then re-render any that have changed since they were rendered." }))) return;
  await saveNow();
  const r = await API.lockAll(state.slug, locked);
  state.board = r.board;
  state.stale = r.stale || state.stale;
  state.dirty = false;
  render();
  toast(`${locked ? "Locked" : "Unlocked"} ${r.changed} scene${r.changed === 1 ? "" : "s"}` +
    (r.skipped ? `; ${r.skipped} still rendering was left unlocked.` : "."));
}

async function setShotLocked(id, locked) {
  await saveNow();
  const r = await API.lockShot(state.slug, id, locked);
  state.board = r.board;
  state.stale = r.stale || state.stale;
  state.dirty = false;
  render();
}

/* Put the scenes in a new order, or delete those left out of *next*. Rendered
   clips are filed by scene number, so the server moves the files along and
   sends the board back. Returns whether it happened. */
async function arrangeShots(next, selectedId) {
  const order = next.map((s) => s.id);
  try {
    await saveNow();
    if (state.dirty) throw new Error("The board could not be saved first, so nothing was moved.");
    const r = await API.arrangeShots(state.slug, order);
    setBoard(r.slug, r.board, r.stale);
    if (selectedId && shotById(selectedId)) { state.selectedId = selectedId; render(); }
    return true;
  } catch (err) {
    toast(err.message, "error");
    return false;
  }
}

async function moveShot(dragId, targetId = null, after = false) {
  if (!dragId || !state.board || !Array.isArray(state.board.shots)) return false;
  const from = shotIndex(dragId);
  if (from < 0) return false;

  let to = targetId ? shotIndex(targetId) : state.board.shots.length;
  if (to < 0) return false;
  if (targetId && after) to += 1;
  if (from < to) to -= 1;
  if (from === to) return false;

  const next = state.board.shots.slice();
  const [moved] = next.splice(from, 1);
  next.splice(to, 0, moved);
  if (refuseLockedShift(next)) return false;
  const was = state.board.shots;
  const broken = next.filter((s, i) => !chainProblem(s, was.indexOf(s), was) && chainProblem(s, i, next));
  if (broken.length) {
    const yes = await ask({ title: "Move shot", okLabel: "Move anyway", message:
      `This move puts ${broken.length === 1 ? "a shot" : `${broken.length} shots`} before the shot ` +
      `${broken.length === 1 ? "its" : "their"} Start frame is chained from ` +
      `(${broken.map((s) => `“${s.title || "Untitled"}”`).join(", ")}). ` +
      "Those chains will not render until fixed. Move anyway?" });
    // The board may have been reloaded or changed while the question was up.
    if (!yes || !state.board || state.board.shots !== was) return false;
  }
  return arrangeShots(next, state.selectedId);
}

function draggedShotId(e) {
  return (
    e.dataTransfer.getData(SHOT_DRAG_TYPE) ||
    e.dataTransfer.getData("text/plain") ||
    activeDragShotId
  );
}

function hasShotDrag(e) {
  return (
    !!activeDragShotId ||
    Array.from(e.dataTransfer.types || []).includes(SHOT_DRAG_TYPE)
  );
}

function wireDrag(node, shot, axis = "x") {
  node.addEventListener("dragstart", (e) => {
    activeDragShotId = shot.id;
    node.classList.add("dragging");
    e.dataTransfer.effectAllowed = "move";
    e.dataTransfer.setData(SHOT_DRAG_TYPE, shot.id);
    e.dataTransfer.setData("text/plain", shot.id);
  });
  node.addEventListener("dragend", () => {
    activeDragShotId = null;
    clearDropClasses();
  });
  node.addEventListener("dragover", (e) => {
    e.preventDefault();
    e.dataTransfer.dropEffect = "move";
    const after = dropAfter(node, axis, e);
    node.classList.add("drop-target");
    node.classList.toggle("drop-before", !after);
    node.classList.toggle("drop-after", after);
  });
  node.addEventListener("dragleave", () => {
    node.classList.remove("drop-target", "drop-before", "drop-after");
  });
  node.addEventListener("drop", (e) => {
    e.preventDefault();
    e.stopPropagation();
    const id = draggedShotId(e);
    const after = dropAfter(node, axis, e);
    activeDragShotId = null;
    clearDropClasses();
    if (!id || id === shot.id) return;
    moveShot(id, shot.id, after);
  });
}

function wireDragList(list) {
  if (list.dataset.dragListWired === "1") return;
  list.dataset.dragListWired = "1";
  list.addEventListener("dragover", (e) => {
    if (!hasShotDrag(e)) return;
    if (e.target.closest(".shot-card")) return;
    e.preventDefault();
    e.dataTransfer.dropEffect = "move";
    list.classList.add("dropping");
  });
  list.addEventListener("dragleave", (e) => {
    if (!list.contains(e.relatedTarget)) list.classList.remove("dropping");
  });
  list.addEventListener("drop", (e) => {
    if (e.target.closest(".shot-card")) return;
    e.preventDefault();
    const id = draggedShotId(e);
    activeDragShotId = null;
    clearDropClasses();
    moveShot(id);
  });
}

// A new shot starts from the headings every shot prompt is written in.
// Setting names the room or location; leave it empty to inherit the scene.
const SHOT_PROMPT_TEMPLATE =
  "Camera Direction & Framing: \n\nClothing / Appearance: \n\nSetting: \n\nPose / Action: ";

async function addShot() {
  try {
    const { board, shot } = await API.addShot(state.slug, { prompt: SHOT_PROMPT_TEMPLATE });
    state.board = board;
    state.selectedId = shot.id;
    // Adding a shot is an explicit editing action. Do not let an in-flight
    // batch's output-follow mode immediately move the editor back to the
    // shot the orchestrator is rendering.
    state.followRender = false;
    render();
  } catch (err) {
    toast(err.message, "error");
  }
}

async function previewRecreationMask(shot) {
  try {
    const path=shot.recreationMask?.path;
    const reference=shot.referenceVideos?.[0];
    if (!path || !reference) throw new Error("This scene has no prepared head map");
    const response=await fetch(`/media/${path.replace(/\.bin$/, ".json")}`,{cache:"no-store"});
    if (!response.ok) throw new Error("The head-map preview is unavailable; prepare it again");
    const map=await response.json();
    const modal=el("div","modal");modal.setAttribute("role","dialog");modal.setAttribute("aria-modal","true");
    const card=el("div","modal-card video-import-card"),head=el("div","modal-head");
    const close=el("button","btn btn-ghost btn-sm","Close");
    const player=el("video");player.controls=true;player.preload="metadata";player.src=reference.url || `/media/${reference.path}`;
    close.onclick=()=>{player.pause();modal.remove();};head.append(el("strong",null,"Visible head edits"),close);
    const body=el("div","video-import-body"),stage=el("div");stage.style.position="relative";stage.style.aspectRatio=`${map.width}/${map.height}`;
    player.style.width="100%";player.style.height="100%";player.style.objectFit="fill";
    const svg=document.createElementNS("http://www.w3.org/2000/svg","svg");svg.setAttribute("viewBox",`0 0 ${map.width} ${map.height}`);
    Object.assign(svg.style,{position:"absolute",inset:"0",width:"100%",height:"100%",pointerEvents:"none",overflow:"hidden"});
    const draw=()=>{
      svg.replaceChildren();const frame=Math.min(map.rectangles.length-1,Math.max(0,Math.floor(player.currentTime*24)));
      for (const [x0,y0,x1,y1] of map.rectangles[frame] || []) {
        const ellipse=document.createElementNS(svg.namespaceURI,"ellipse");
        for (const [key,value] of Object.entries({cx:(x0+x1)/2,cy:y0+.55*(y1-y0),rx:(x1-x0)/2,ry:.49*(y1-y0),fill:"#469eff44",stroke:"#70bdff","stroke-width":2})) ellipse.setAttribute(key,String(value));
        svg.append(ellipse);
      }
    };
    player.ontimeupdate=draw;player.onseeked=draw;player.onloadedmetadata=draw;
    if (player.requestVideoFrameCallback) {const tick=()=>{draw();if(modal.isConnected)player.requestVideoFrameCallback(tick);};player.requestVideoFrameCallback(tick);}
    stage.append(player,svg);body.append(stage,el("p","field-note","Blue marks the visible head edits. Body, clothing and scenery outside these regions come from the original footage. Inspect head coverage, cropped views and occlusions before a full batch."));
    card.append(head,body);modal.append(card);document.body.append(modal);
  } catch(error) {toast(error.message,"error");}
}

async function recreateSourceVideo() {
  if (!state.board || !state.slug) return;
  const slug=state.slug;
  try {
    await saveNow();
    const plan=await API.recreationPlan(slug);
    const modal=el("div","modal"); modal.setAttribute("role","dialog"); modal.setAttribute("aria-modal","true");
    const card=el("div","modal-card video-import-card");
    const head=el("div","modal-head"); const close=el("button","btn btn-ghost btn-sm","Close");
    close.onclick=()=>modal.remove(); head.append(el("strong",null,"Recreate source video"),close);
    const body=el("div","video-import-body");
    body.append(el("p",null,`${plan.scenes.length} scenes · ${plan.seconds.toFixed(2)} seconds · ${plan.replacementScenes} Cast replacement scenes · ${plan.sourceScenes} original cutaways`));
    for (const note of plan.notes) body.append(el("p","field-note",note));
    body.append(el("p","field-note","Preparing backs up existing clips, restores source padding trims and hard cuts, and uses the original song at full volume. Prompts and Cast selections stay scene-specific. Current adapter takes can be reused; Render resumes missing or changed scenes."));
    const adapter=el("select");
    for (const [value,label] of [["akatz","Akatz Character Swap V1.5"],["head-swap","H3 Head Swap"]]) {const option=el("option",null,label);option.value=value;adapter.append(option);}
    const steps=el("select");
    for (const [value,label] of [["8","8 steps — fast review"],["16","16 steps — full model"]]) {const option=el("option",null,label);option.value=value;steps.append(option);}
    body.append(field("Replacement adapter",adapter),field("New renders",steps));
    const protect=el("input");protect.type="checkbox";
    protect.checked=!!state.board.recreationWorkflow?.protectSource;
    if (state.info?.recreationSourceProtection) {
      const label=el("label","toggle");label.append(protect,el("span",null,"Protect source outside tracked heads (experimental)"));body.append(label);
      protect.disabled=!plan.maskReady;
      if (protect.disabled) protect.checked=false;
      body.append(el("p","field-note",plan.maskReady
        ? "Prepared head maps are available for every replacement scene. This uses one Cast member per pass, keeps original pixels outside the head regions and retains original scene audio. Two-person scenes need two passes. Tests can retain original identities in wide shots; check a sample before rendering a batch. Review head edges, occlusions and lip movement."
        : `Prepared head maps are available for ${plan.maskScenes || 0} replacement scenes. Prepare maps for the remaining scenes before enabling source protection.`));
    }
    const message=el("p","field-note"); body.append(message);
    const foot=el("div","modal-foot");
    const prepare=el("button","btn","Prepare workflow"); const run=el("button","btn btn-primary","Prepare and render");
    const apply=async(render)=>{
      prepare.disabled=run.disabled=true;
      message.textContent="Backing up existing takes and preparing the original soundtrack…";
      try {
        if (slug!==state.slug) throw new Error("Project changed; reopen the recreation workflow");
        const result=await API.prepareRecreation(slug,adapter.value,Number(steps.value),render,state.board,protect.checked);
        state.board=result.board; state.dirty=false;
        modal.remove(); render();
        toast(render?"Reference recreation started; the original song will span the complete cut":"Reference recreation prepared. Render resumes missing or changed scenes.");
      } catch(err) {message.textContent=err.message;prepare.disabled=run.disabled=false;}
    };
    prepare.onclick=()=>apply(false);run.onclick=()=>apply(true);foot.append(prepare,run);card.append(head,body,foot);modal.append(card);document.body.append(modal);
  } catch(err) {toast(err.message,"error");}
}

async function importScenesFromVideo(reference = null) {
  if (!state.board || !state.slug) return;
  if (!videoRecreationEnabled()) { toast("Enable Video recreation in the project sidebar first", "error"); return; }
  if (effectiveShotModel(selectedShot()) !== "ref2va") {
    toast("Importing video scenes requires the MiniMax H3 video engine", "error");
    return;
  }
  const slug = state.slug;
  const templateId = selectedShot()?.id;
  const source = reference?.path && isVideoReference(reference) ? reference : await chooseMedia("Choose a video to split into scenes", "video");
  if (!source || state.slug !== slug) return;
  const modal = el("div", "modal");
  modal.setAttribute("role", "dialog");
  modal.setAttribute("aria-modal", "true");
  modal.setAttribute("aria-label", "Import scenes from video");
  const card = el("div", "modal-card video-import-card");
  const header = el("div", "modal-head");
  const close = el("button", "btn btn-ghost btn-sm", "Close");
  close.type = "button";
  const spacer = el("div", "header-spacer");
  header.append(el("strong", null, "Import scenes from video"), spacer, close);
  const body = el("div", "video-import-body");
  const player = el("video");
  player.src = source.url || `/media/${source.path}`;
  player.controls = true;
  player.preload = "metadata";
  body.append(el("div", "field-note", source.label || source.path), player);
  const controls = el("div", "video-import-controls");
  const mode = select([["cuts", "Detect camera cuts"], ["fixed", "Split by length only"]], "cuts", () => invalidate());
  mode.setAttribute("aria-label", "Split method");
  const maximum = el("input");
  maximum.type = "number"; maximum.min = "4"; maximum.max = "15"; maximum.step = "1"; maximum.value = "8";
  maximum.setAttribute("aria-label", "Maximum scene length in seconds");
  const threshold = el("input");
  threshold.type = "number"; threshold.min = "0.01"; threshold.max = "0.9"; threshold.step = "0.01"; threshold.value = "0.15";
  threshold.setAttribute("aria-label", "Cut detection threshold");
  const minimum = el("input");
  minimum.type = "number"; minimum.min = "0"; minimum.max = "2"; minimum.step = "0.1"; minimum.value = "0";
  minimum.setAttribute("aria-label", "Group shots shorter than seconds");
  for (const [label, input] of [["Split method", mode], ["Maximum seconds per scene", maximum], ["Cut threshold (lower finds more cuts)", threshold], ["Group shots shorter than (seconds; 0 keeps cuts)", minimum]]) {
    const field = el("label", "field"); field.append(el("span", null, label), input); controls.appendChild(field);
  }
  body.append(controls, el("div", "field-note", "Every detected cut is kept by default, including rapid close-ups. Increase grouping only to merge brief shots or flashes. A black opening stays with the first visible shot. Short references are padded for H3 and trimmed back to their original timing. Preview before creating scenes; existing scenes are kept."));
  const reuse = el("input"); reuse.type = "checkbox"; reuse.checked = !!templateId; reuse.disabled = !templateId;
  const reuseLabel = el("label", "video-import-reuse");
  reuseLabel.append(reuse, el("span", null, "Reuse the selected scene’s Cast, identity scope and image references"));
  body.appendChild(reuseLabel);
  body.appendChild(el("div", "field-note", "The Shot prompt and singing setting are not copied. After Preview split, review each scene’s framing, visible Cast, background and performance below. Singing starts off and must be enabled per scene when appropriate. Dialogue, renders and fades are not copied."));
  const actions = el("div", "video-import-actions");
  const preview = el("button", "btn", "Preview split"); preview.type = "button";
  const create = el("button", "btn btn-primary", "Create scenes"); create.type = "button"; create.disabled = true;
  const status = el("div", "field-note"); status.setAttribute("aria-live", "polite");
  const results = el("div", "video-import-results");
  actions.append(preview, create);
  body.append(actions, status, results);
  card.append(header, body); modal.appendChild(card); document.body.appendChild(modal);
  let plan = null;
  let sceneDirections = [];
  let previewEnd = null;
  player.ontimeupdate = () => { if (previewEnd !== null && player.currentTime >= previewEnd) { player.pause(); previewEnd = null; } };
  let working = false;
  const invalidate = () => { plan = null; sceneDirections = []; create.disabled = true; results.innerHTML = ""; };
  maximum.onchange = threshold.onchange = minimum.onchange = reuse.onchange = invalidate;
  const setWorking = value => {
    working = value;
    for (const control of [close, mode, maximum, threshold, minimum, preview, reuse]) control.disabled = value;
    if (!templateId) reuse.disabled = true;
    for (const control of results.querySelectorAll("input, textarea")) control.disabled = value;
    create.disabled = value || !plan;
  };
  const onProgress = event => { if (event.message) status.textContent = event.message; };
  const ensureSaved = async () => {
    await saveNow();
    if (state.dirty) throw new Error("Save the storyboard before importing scenes");
    if (state.slug !== slug) throw new Error("The open storyboard changed; reopen the video import");
    await Promise.all([...state.pendingSaves]);
  };
  close.onclick = () => { if (!working) { player.pause(); modal.remove(); } };
  preview.onclick = async () => {
    setWorking(true); invalidate();
    try {
      await ensureSaved();
      const maxSeconds = Number(maximum.value);
      if (!Number.isFinite(maxSeconds) || maxSeconds < 4 || maxSeconds > 15) throw new Error("Choose a maximum between 4 and 15 seconds");
      const cutThreshold = Number(threshold.value);
      if (!Number.isFinite(cutThreshold) || cutThreshold < 0.01 || cutThreshold > 0.9) throw new Error("Choose a cut threshold between 0.01 and 0.9");
      const minSceneSeconds = Number(minimum.value);
      if (!Number.isFinite(minSceneSeconds) || minSceneSeconds < 0 || minSceneSeconds > 2) throw new Error("Choose a grouping length between 0 and 2 seconds");
      plan = await API.previewVideoScenes(slug, {path:source.path, mode:mode.value, maxSeconds, threshold:cutThreshold, minSceneSeconds}, onProgress);
      status.textContent = `${plan.segments.length} scenes · ${(plan.totalFrames / 24).toFixed(2)} seconds in total · ${plan.detectedCuts} detected cuts${plan.groupedCuts ? ` · ${plan.groupedCuts} grouped` : " · rapid cuts kept"}. Click a row to preview its starting point.`;
      const table = el("table", "video-import-table");
      const heading = el("tr");
      for (const title of ["Scene", "Start", "End", "Length", "Scene direction and performance"]) heading.appendChild(el("th", null, title));
      const thead = el("thead"); thead.appendChild(heading); table.appendChild(thead);
      const tbody = el("tbody");
      plan.segments.forEach((segment, index) => {
        const row = el("tr");
        const jump = el("button", "btn btn-ghost btn-sm", String(index + 1)); jump.type = "button";
        jump.onclick = () => { previewEnd = segment.endFrame / 24; player.currentTime = segment.startFrame / 24; };
        const first = el("td"); first.appendChild(jump); row.appendChild(first);
        for (const text of [videoImportTime(segment.startFrame), videoImportTime(segment.endFrame), `${((segment.endFrame - segment.startFrame) / 24).toFixed(2)}s`]) row.appendChild(el("td", null, text));
        const direction = {startFrame:segment.startFrame, prompt:"", followReferenceSinging:false};
        sceneDirections.push(direction);
        const edit = el("td");
        const detail = el("details"); detail.appendChild(el("summary", null, "Review scene"));
        const notes = el("textarea"); notes.rows = 5; notes.maxLength = 12000;
        notes.placeholder = "Describe this scene: close-up or wide shot; visible people and positions; setting; gaze, gestures and mouth movements. Leave blank for reference-following directions.";
        notes.setAttribute("aria-label", `Scene ${index + 1} Shot prompt`);
        notes.oninput = () => { direction.prompt = notes.value; };
        detail.appendChild(notes);
        const defaults = reuse.checked ? (shotById(templateId)?.characterIds || []) : [];
        const castChecks = [];
        for (const character of state.board.characters || []) {
          const label = el("label", "cast-identity-option");
          const check = el("input"); check.type = "checkbox"; check.checked = defaults.includes(character.id);
          check.setAttribute("aria-label", `Scene ${index + 1} Cast ${character.name}`);
          check.onchange = () => {
            direction.characterIds = castChecks.filter(([input]) => input.checked).map(([, id]) => id);
          };
          castChecks.push([check, character.id]);
          label.append(check, el("span", null, character.name)); detail.appendChild(label);
        }
        const singing = el("input"); singing.type = "checkbox";
        singing.setAttribute("aria-label", `Scene ${index + 1} follow reference singing`);
        singing.onchange = () => { direction.followReferenceSinging = singing.checked; };
        const singingLabel = el("label", "cast-identity-option");
        singingLabel.append(singing, el("span", null, "Follow reference singing / lip-sync"));
        detail.append(singingLabel, el("div", "field-note", "Select only the Cast visible in this shot. Describe which performer sings, listens, or simply moves to the music. These directions are manual; the split detector does not analyse performance."));
        edit.appendChild(detail); row.appendChild(edit);
        tbody.appendChild(row);
      });
      table.appendChild(tbody); results.appendChild(table);
      create.textContent = `Create ${plan.segments.length} scenes`;
    } catch (error) { plan = null; status.textContent = error.message; }
    finally { setWorking(false); }
  };
  create.onclick = async () => {
    if (!plan || working) return;
    setWorking(true);
    try {
      await ensureSaved();
      const result = await API.createVideoScenes(slug, {plan, templateShotId:reuse.checked ? templateId : null, sceneDirections}, onProgress);
      if (state.slug === slug) {
        state.board = result.board;
        state.selectedId = result.shotIds[0] || state.selectedId;
        state.followRender = false;
        state.scrollStripToSelected = true;
        state.dirty = false;
        render();
      }
      player.pause(); modal.remove();
      toast(`Created ${result.shotIds.length} scenes from the reference video.`);
    } catch (error) { status.textContent = error.message; }
    finally { setWorking(false); }
  };
}

function videoImportTime(frame) {
  const seconds = frame / 24;
  return `${Math.floor(seconds / 60)}:${(seconds % 60).toFixed(2).padStart(5, "0")}`;
}

/* --- editor -------------------------------------------------------------- */

function renderEditor() {
  renderEditorBody();
  if (state.troubleShotId) paintTroubleshooting();
  const raw = selectedShot();
  if (!raw || !raw.locked) return;
  /* Everything that changes the shot is off; the lock button, players and
     downloads (links, not controls) are left alone. The server holds the
     line regardless — this is so nothing looks editable that isn't. */
  const host = $("#editor");
  host.classList.add("is-locked");
  host
    .querySelectorAll("input, select, textarea, button:not([data-lock-exempt])")
    .forEach((n) => { n.disabled = true; });
}

function renderEditorBody() {
  const host = $("#editor");
  host.innerHTML = "";
  host.classList.remove("is-locked");
  const raw = selectedShot();
  if (!raw) {
    host.appendChild(el("div", "empty-state", "No shots yet — add one above."));
    return;
  }
  const shot = view(raw);
  const cap = modelCap(effectiveShotModel(raw));
  const idx = shotIndex(raw.id);
  let panelDubRow = null;

  /* Handlers below fire long after this function returns, and `raw` is a
     reference into the board array as it was at build time. Several paths
     legitimately replace state.board — opening another board, renaming it,
     reloading it when a render batch finishes — and an edit written through a
     stale reference lands in an orphaned object and is lost silently, while
     the indicator still reads "saved". So mutations resolve the shot by id at
     the moment they happen, not when the editor was built. */
  const live = () => shotById(raw.id) || raw;

  const head = el("div", "editor-head");
  const h = cardHeading(`Shot ${idx + 1}`);
  h.style.margin = "0";
  head.append(h, chip(shot.status));
  const sp = el("div");
  sp.style.flex = "1";
  head.appendChild(sp);

  /* Speaking a line is a preview, not a post-production step: it uses the
     speaking character's own reference clip and transcript, and it works
     before the shot has been rendered. Finding out half an hour later that a
     cloned voice reads the line wrong is exactly the wrong order. */
  if ((raw.dialogue || "").trim()) {
    const dubRow = el("div", "speak-row");
    const engNow = state.tts.find((e) => e.id === (state.board.defaults.tts || "none"));

    // who says it — inferred when the shot has one character, chosen when more
    const castHere = (state.board.characters || []).filter((c) =>
      (raw.characterIds || []).includes(c.id)
    );
    const inferred =
      castHere.find((c) => c.voice && c.voice.path) || castHere[0] || null;
    const speaker =
      castHere.find((c) => c.id === raw.speakerId) || inferred;

    if (castHere.length > 1) {
      // A distinct "Auto" option, separate from any real character's id, so
      // picking the character that's already inferred is a genuine value
      // change the native <select> will actually fire — otherwise, with the
      // inferred choice pre-selected, clicking that same name again is a
      // no-op to the browser and speakerId never commits.
      const pick = select(
        [
          ["", `Auto${inferred ? ` (${inferred.name})` : ""}`],
          ...castHere.map((c) => [
            c.id,
            c.voice && c.voice.path ? `${c.name} (cloned voice)` : `${c.name} (no clip)`,
          ]),
        ],
        raw.speakerId || "",
        (v) => {
          live().speakerId = v;
          markDirty();
          renderEditor();
        }
      );
      dubRow.append(el("span", "field-note", "spoken by"), pick);
    } else if (speaker) {
      dubRow.appendChild(
        el("span", "field-note",
           speaker.voice && speaker.voice.path
             ? `in ${speaker.name}’s cloned voice`
             : `as ${speaker.name} — no voice clip, so the engine's own voice`)
      );
    }

    const canClone = !!(engNow && engNow.supportsCloning);
    const willClone = !!(speaker && speaker.voice && speaker.voice.path && canClone);

    // Ref2VA already sends the speaking character's own voice clip in as a
    // soundtrack reference (see server/backends/vpipe_backend.py), and is
    // asked to speak the line in it directly — verified to work well enough
    // that a separate TTS dub is not just redundant here, it is actively
    // wrong: muxing a second, independently-synthesised take of the same
    // line over a clip that already speaks it is exactly the "doubled
    // dialogue" bug this replaced. So for a shot this applies to, the
    // manual dub controls are replaced with a note instead of shown
    // alongside them.
    const h3ClonesVoice = shotClonesVoice(raw);
    if (h3ClonesVoice) {
      dubRow.appendChild(
        el("span", "field-note",
           `🎙 spoken directly in the render, in ${speaker.name}’s cloned voice — no separate dub needed`)
      );
    } else if (raw.dialogueSource === "native") {
      // H3 speaks the line itself, so there is no dub to generate or mix.
      dubRow.appendChild(
        el("span", "field-note",
           "🎙 spoken directly in the render — add a voice clip to the speaker in Cast to keep the same voice in every shot")
      );
    } else {
      // The video model is asked not to generate its own dialogue, but it does
      // not always listen — leaving a second, mumbled voice under the real
      // line. "Mix" is right when that instruction held (it keeps engine hum
      // and wind alive under the spoken line); flip to "replace" for a shot
      // where it didn't, and the dub becomes the clip's only audio.
      const replaceToggle = el("label", "toggle");
      const replaceBox = el("input");
      replaceBox.type = "checkbox";
      replaceBox.checked = raw.dubMode === "replace";
      replaceBox.addEventListener("change", () => {
        live().dubMode = replaceBox.checked ? "replace" : "mix";
      markDirty();
      });
      replaceToggle.title =
        "On: the dub replaces the clip's own audio entirely — use this if the " +
        "clip's generated audio already has a (wrong) voice in it. " +
        "Off: the dub is mixed over the clip's audio, keeping its ambience.";
      replaceToggle.append(
        replaceBox,
        el("span", "toggle-track"),
        el("span", null, "Replace clip audio with the dub")
      );
      dubRow.appendChild(replaceToggle);

      const dubBtn = el("button", "btn btn-sm", "Generate");
      dubBtn.disabled = raw.dialogueSource === "native" || !engNow || !engNow.healthy;
      dubBtn.title = raw.dialogueSource === "native"
        ? "H3 generates speech during rendering. Select Dialogue-window recording to generate a separate take."
        : !engNow || !engNow.healthy
        ? (engNow && engNow.message) || "No speech engine selected — see ⚙ Settings"
        : willClone
        ? `Synthesise with ${engNow.label}, cloning ${speaker.name}’s voice`
        : `Synthesise with ${engNow.label}`;

      dubBtn.onclick = async () => {
        dubBtn.disabled = true;
        dubBtn.textContent = "generating…";
        setSpeakAudioBusy(dubRow, true);
        try {
          // send the line as typed; it may not be saved yet
          const sh = live();
          const r = await runDubShot(raw.id);
          if (r.note) toast(r.note, "warn");
          else if (r.warning) toast(r.warning, "warn");
          else {
            toast(
              `Spoke ${r.seconds}s in ${r.cloned ? `${r.speaker}’s cloned voice` : "the engine voice"}` +
                (r.muxed
                  ? sh.dubMode === "replace"
                    ? " and replaced the clip's audio with it."
                    : " and mixed it over the clip."
                  : " — the clip is not rendered yet, so nothing was mixed.")
            );
          }
          render();
        } catch (err) {
          // The engine's own log is the useful part of a speech failure, and the
          // error body carries it — a toast alone would throw it away.
          if (err.payload && err.payload.log && err.payload.log.length) {
            state.speechLog[raw.id] = err.payload.log;
          }
          toast(`Could not speak this line: ${err.message}`, "error");
          render();
        }
      };
      dubRow.appendChild(dubBtn);

      if (speaker && speaker.voice && speaker.voice.path && !canClone) {
        dubRow.appendChild(
          el("span", "field-warn",
             `${engNow ? engNow.label : "this engine"} cannot clone — the clip will not be used`)
        );
      }
      if (engNow && !engNow.healthy) {
        dubRow.appendChild(el("span", "field-warn", "speech engine unavailable"));
      }
    }

    // the spoken line, playable right here
    // dialogueAudioUrl is a cached, separate TTS take. Native H3 speech is
    // regenerated inside clip.mp4 on every render, so an older recording can
    // legitimately remain on disk but must not be presented as the native
    // render's voice preview.
    if (raw.dialogueAudioUrl && raw.dialogueSource !== "native") {
      const au = el("audio", "speak-player");
      au.src = raw.dialogueAudioUrl;
      au.controls = true;
      au.preload = "none";
      dubRow.appendChild(au);
      const dl = el("a", "btn btn-sm speak-download", "Download");
      dl.href = raw.dialogueAudioUrl;
      dl.download = `${downloadName(state.slug, raw.title || "shot", "dialogue")}.wav`;
      dl.title = "Download this generated dialogue take";
      dubRow.appendChild(dl);
    }
    if (raw.dubUrl && raw.renderedDialogueSource !== "native") {
      dubRow.appendChild(
        el("span", "field-note",
           raw.dubMode === "replace"
             ? "replaced the clip's audio — see Output"
             : "mixed over the clip — see Output")
      );
    }
    panelDubRow = dubRow;
  }

  const lock = lockMenu(raw);

  const stillsBusy = !!(state.status && state.status.stills && state.status.stills.busy);
  const one = el("button", "btn btn-sm", "Render this shot");
  one.disabled = !!(state.status && state.status.busy) || stillsBusy;
  const initialDialogueIssue = dialogueReadiness(raw);
  one.title = initialDialogueIssue
    ? `${initialDialogueIssue.title}. ${initialDialogueIssue.action}`
    : "Render this shot";
  one.addEventListener("click", async () => {
    // Disable immediately, not after the save + render round trips —
    // otherwise the button sits clickable for however long those take,
    // which reads as "nothing happened" and invites a second click.
    one.disabled = true;
    let started = false;
    try {
      await runStartRender([raw.id]);
      started = true;
    } catch (err) {
      toast(err.message, "error");
    } finally {
      if (!started) one.disabled = false;
    }
  });
  head.appendChild(one);

  const stillsBtn = el("button", "btn btn-ghost btn-sm", "Create Image");
  stillsBtn.title = "Creates a story board image from the scene prompt.";
  stillsBtn.disabled = !!(state.status && state.status.busy) || stillsBusy;
  stillsBtn.addEventListener("click", async () => {
    stillsBtn.disabled = true;
    await saveNow();
    try {
      state.status = await API.stills(state.slug, raw.id);
      state.previewMainTab = "stills";
      startPolling();
      render();
    } catch (err) {
      toast(err.message, "error");
      stillsBtn.disabled = false;
    }
  });
  head.appendChild(stillsBtn);

  const del = el("button", "btn btn-ghost btn-sm", "Delete");
  del.addEventListener("click", async () => {
    const next = state.board.shots.filter((s) => s.id !== raw.id);
    if (refuseLockedShift(next)) return;
    del.disabled = true;
    await arrangeShots(next);
    del.disabled = false;
  });
  head.appendChild(del);
  head.appendChild(lock);
  host.appendChild(head);
  if (raw.locked) {
    host.appendChild(el("div", "lock-note",
      "🔒 This shot is locked. Its prompt, settings and clip stay exactly as they are — " +
      "project setting changes, Render all and the AD all leave it alone. Unlock it to change anything."));
  }

  // prompt panel
  const panel = el("div", "panel");
  const shotNameInput = input("text", raw.title, (v) => {
    live().title = v;
    markDirty();
    renderStrip();
    renderRail();
  });
  shotNameInput.dataset.fkey = "shot-name";
  const shotNameField = el("div", "field");
  shotNameField.append(paneHint("Shot name", null), shotNameInput);
  panel.appendChild(shotNameField);

  /* The four long-form fields share one tall pane instead of stacking four
     short boxes down the page. Each was 2-5 rows before, which is not enough
     to see a paragraph you are actually writing. Tabs cost a click but the
     content markers on each tab keep what is hidden visible. */
  const tabs = [
    { id: "prompt", label: "Shot prompt", has: () => (raw.prompt || "").trim() },
    ...(!cap || cap.supportsAudio
      ? [
          { id: "dialogue", label: "Dialogue", has: () => (raw.dialogue || "").trim() },
          { id: "sound", label: "Sound accents", has: () => (raw.soundNote || "").trim() },
        ]
      : []),
    { id: "sfx", label: "Sound effects", has: () => (raw.soundEffects || []).length },
    { id: "resolved", label: "Prompt", has: () => false },
  ];
  if (!tabs.some((t) => t.id === state.tab)) state.tab = "prompt";

  const bar = el("div", "tabs");
  const panes = el("div", "tab-panes");
  /* Everything below the tab panel — cast, Start/End frames, trim, reference
     images, render settings — is about building the shot prompt's inputs, so
     it is shown on the Shot prompt tab only. Dialogue, Sound accents and
     Prompt each show just their own content. */
  const lower = el("div", "shot-lower");

  const showTab = (id) => {
    state.tab = id;
    lower.hidden = id !== "prompt";
    [...bar.children].forEach((b) => (b.dataset.on = String(b.dataset.tab === id)));
    [...panes.children].forEach((pn) => (pn.hidden = pn.dataset.tab !== id));
    if (id === "resolved") paintResolvedInto(resolved, raw);
  };

  tabs.forEach((t) => {
    const b = el("button", "tab");
    b.dataset.tab = t.id;
    b.appendChild(el("span", null, t.label));
    // A tab with something in it says so, so tabbing away never hides the
    // fact that a shot has dialogue or sound notes.
    if (t.has()) b.appendChild(el("span", "tab-dot"));
    b.addEventListener("click", () => showTab(t.id));
    bar.appendChild(b);
  });
  panel.appendChild(bar);

  const pane = (id, node) => {
    const pn = el("div", "tab-pane");
    pn.dataset.tab = id;
    pn.appendChild(node);
    panes.appendChild(pn);
    return pn;
  };

  /* --- shot prompt, with the rewrite button ----------------------------- */
  const ta = el("textarea", "ta-tall");
  ta.value = raw.prompt || "";  ta.placeholder =
    "What happens in THIS shot — action, camera move, mood.\n" +
    "The scene description is prepended automatically; don't restate the subject.";
  const setPrompt = (text) => {
    ta.value = text;
    live().prompt = text;
    markDirty();
    updateResolvedPreview();
    syncTabDots();
  };
  const versions = versionBar({
    owner: live, key: "promptVersions", fields: ["prompt"], noun: "shot prompt",
    apply: (values) => setPrompt(values.prompt),
  });
  ta.addEventListener("input", () => {
    live().prompt = ta.value;
    markDirty();
    updateResolvedPreview();
    syncTabDots();
    versions.refresh();
  });

  const promptPane = el("div");
  const promptHead = paneHint("Action / camera / mood only", "not the subject or the style");
  promptHead.appendChild(el("div", "header-spacer"));
  // Seed comparison is for video; a still image has nothing to compare.
  if (!(cap && cap.kind === "image")) promptHead.appendChild(troubleshootButton(raw));
  promptHead.appendChild(
    wandButton({
      title: (svc) =>
        `Restyle this shot prompt for ${modelLabel(STORYBOARD_MODEL)} using ` +
        `${svc.label} (${svc.model}). Takes up to a minute on a local model, and ` +
        `shows you the result before changing anything.`,
      slot: () => promptPane.querySelector(".proposal-slot"),
      rewrite: () => API.rewrite(state.slug, { shotId: raw.id, text: ta.value }),
      onUse: (text) => {
        const kept = snapshotVersion(live(), "promptVersions", ["prompt"]);
        setPrompt(text);
        versions.refresh();
        toast(kept
          ? "Shot prompt replaced. The old one is kept in Versions."
          : "Shot prompt replaced.");
      },
    })
  );
  promptPane.append(promptHead, versions, ta, el("div", "proposal-slot"));
  pane("prompt", promptPane);

  if (!cap || cap.supportsAudio) {
    const dlg = el("textarea", "ta-tall");
    const guide = el("div", "dialogue-guide");
    dlg.value = raw.dialogue || "";
    dlg.placeholder =
      "A line someone speaks in this clip.\n" +
      "Used as a visual cue for mouth movement, then synthesised by the " +
      "speech engine and muxed over the finished clip.";
    dlg.addEventListener("input", () => {
      const hadDialogue = !!(live().dialogue || "").trim();
      live().dialogue = dlg.value;
      markDirty();
      updateResolvedPreview();
      syncTabDots();
      dialogueGuide(guide, live());
      // The speaking controls are only useful once a line exists. Rebuild on
      // the empty -> non-empty transition so the Generate button appears,
      // while renderEditor's focus snapshot keeps the caret in the textarea.
      if (!hadDialogue && dlg.value.trim()) renderEditor();
    });
    dlg.dataset.fkey = "dialogue";
    const dialogueSpeaker = (() => {
      const cast = state.board.characters || [];
      const inShot = cast.filter((c) => (raw.characterIds || []).includes(c.id));
      return cast.find((c) => c.id === raw.speakerId) ||
        inShot.find((c) => c.voice && c.voice.path) || inShot[0] || null;
    })();
    const style = el("textarea", "ta-compact");
    style.value = raw.dialogueStyle || "";
    style.placeholder =
      "Voice direction for the cloned take, not spoken aloud.\n" +
      "Example: tired, quiet, breathy, slight smile, urgent whisper.\n" +
      "For Qwen-style TTS you can paste a full [STYLE / VOICE DIRECTION] block.";
    style.addEventListener("input", () => {
      live().dialogueStyle = style.value;
      markDirty();
      dialogueGuide(guide, live());
    });
    style.dataset.fkey = "dialogue-style";
    const dp = el("div");
    const source = el("select");
    source.setAttribute("aria-label", "Dialogue source");
    // "auto" is how older boards stored it; it is only offered to a shot that still has it.
    for (const [value, label] of [["recording", "Use separate Dialogue recording (TTS)"], ["native", "H3 native speech (cast voice clip keeps the voice consistent)"], ["auto", "Legacy automatic selection"]]) {
      if (value === "auto" && raw.dialogueSource && raw.dialogueSource !== "auto") continue;
      const option = el("option", null, label); option.value = value; source.appendChild(option);
    }
    source.value = raw.dialogueSource || "auto";
    source.onchange = () => { live().dialogueSource = source.value; markDirty(); renderEditor(); };
    dialogueGuide(guide, raw);
    const dialogueHead = paneHint(
      "Spoken words", "rewritten in the selected speaker’s researched tone"
    );
    dialogueHead.appendChild(el("div", "header-spacer"));
    dialogueHead.appendChild(
      wandButton({
        title: (svc) =>
          `Research ${dialogueSpeaker ? dialogueSpeaker.name : "the selected speaker"} ` +
          `and rewrite this line in character using ${svc.label} (${svc.model}). ` +
          `The result is shown for approval before changing anything.`,
        disabledReason: !dialogueSpeaker
          ? "Choose a cast character for this shot before rewriting dialogue."
          : !(state.info && state.info.search && state.info.search.url)
            ? "Configure Web search in Settings before rewriting dialogue."
            : "",
        slot: () => dp.querySelector(".proposal-slot"),
        rewrite: () => API.rewrite(state.slug, {
          shotId: raw.id,
          field: "dialogue",
          text: dlg.value,
          speakerId: dialogueSpeaker && dialogueSpeaker.id,
        }),
        onUse: (text) => {
          dlg.value = text;
          live().dialogue = text;
          markDirty();
          updateResolvedPreview();
          syncTabDots();
          dialogueGuide(guide, live());
          toast(
            `Dialogue rewritten${dialogueSpeaker ? ` for ${dialogueSpeaker.name}` : ""}. ` +
            "Undo by editing it back — the old line is above."
          );
        },
      })
    );
    dp.append(paneHint("Dialogue source", "recording uses a generated take; H3 native speech uses the cast member's reference voice"), source, guide);
    // Where in the clip the line starts (shot.dialogueAt). At 0 the prompt
    // builder gives the line a short lead-in of its own; a line that follows an
    // opening action or pause needs its own time. The Storyboard AD can set it too.
    const lineAtRow = el("div", "trim-fields");
    const lineAtLabel = el("label", "field-note trim-field", "Line starts at (sec into the clip)");
    lineAtLabel.title = "Seconds from the start of this clip to where the line begins. 0 = automatic short lead-in";
    const lineAtInput = el("input");
    lineAtInput.type = "number"; lineAtInput.min = "0"; lineAtInput.max = "15"; lineAtInput.step = "0.1";
    lineAtInput.value = String(raw.dialogueAt || 0);
    lineAtInput.dataset.fkey = "dialogue-at";
    lineAtInput.addEventListener("change", () => {
      const n = Number(lineAtInput.value);
      if (!Number.isFinite(n) || n < 0 || n >= 15) { lineAtInput.value = String(live().dialogueAt || 0); return; }
      if (n) live().dialogueAt = Math.round(n * 100) / 100; else delete live().dialogueAt;
      markDirty();
      updateResolvedPreview();
    });
    lineAtLabel.appendChild(lineAtInput);
    lineAtRow.appendChild(lineAtLabel);
    dp.append(
      dialogueHead,
      dlg,
      el("div", "proposal-slot"),
      lineAtRow,
      el("div", "field-note",
        "0 = automatic. Use it for a line that comes after an opening action or pause. " +
        "On a scene that sings to the soundtrack, set it to where the vocal comes in: the singer keeps lips closed until then."),
      paneHint("Voice direction", "sent to compatible speech engines, not spoken aloud"),
      style
    );
    // Speaking the line belongs with the line. It used to hang off the panel
    // below the tab strip, which put a speech-generation button and an audio
    // player under the Prompt, Sound accents and Resolved tabs as well —
    // controls for something none of those tabs is about.
    if (panelDubRow) {
      dp.appendChild(panelDubRow);
      panelDubRow = null;
    }
    pane("dialogue", dp);

    const sa = el("textarea", "ta-tall");
    sa.value = raw.soundNote || "";
    sa.placeholder =
      "Low electrical hum throughout the shot.\n" +
      "[00:02.400] a distant siren passes outside.";
    sa.addEventListener("input", () => {
      live().soundNote = sa.value;
      markDirty();
      updateResolvedPreview();
      syncTabDots();
    });
    sa.dataset.fkey = "sound-accents";

    const sp2 = el("div");
    const saHead = paneHint("Local background sounds",
      "For approximate H3 timing, start a line with [MM:SS.mmm] measured from the start of the untrimmed clip.");
    saHead.appendChild(el("div", "header-spacer"));
    saHead.appendChild(
      wandButton({
        title: (svc) =>
          `Propose local background sound accents for this shot using ${svc.label} (${svc.model}). ` +
          `Adds only local scene-background sounds not already in the general ` +
          `Background sound effects; dialogue and foreground action Foley are never included. ` +
          `Takes up to a minute on a local model, and shows you the result ` +
          `before changing anything.`,
        slot: () => sp2.querySelector(".proposal-slot"),
        rewrite: () =>
          API.rewrite(state.slug, { shotId: raw.id, field: "soundNote", text: sa.value }),
        onUse: (text) => {
          sa.value = text;
          live().soundNote = text;
          markDirty();
          updateResolvedPreview();
          syncTabDots();
          toast("Sound accents replaced. Undo by editing it back — the old text is above.");
        },
      })
    );
    sp2.append(saHead, sa, el("div", "proposal-slot"));
    pane("sound", sp2);
  }

  /* --- sound effects --------------------------------------------------- */
  /* Audio files laid over the final cut on top of the soundtrack (a clap, a
     door slam), each at a time in this scene's clip. Mixed at assembly, so
     adding or moving one never re-renders the scene; it works on a locked
     scene too. Stored as shot.soundEffects [{path, url, label, at, volume}]. */
  const fxPane = el("div");
  const fxList = el("div", "sfx-list");
  const fxChanged = () => { markDirty(); syncTabDots(); paintFx(); };
  const fxNumber = (label, value, min, max, step, onSet) => {
    const lab = el("label", "field-note trim-field", label);
    const inp = el("input");
    inp.type = "number"; inp.min = String(min); inp.max = String(max); inp.step = String(step);
    inp.value = String(value);
    inp.addEventListener("change", () => {
      const n = Number(inp.value);
      if (!Number.isFinite(n) || n < min || n > max) { inp.value = String(value); return; }
      onSet(Math.round(n * 100) / 100);
    });
    lab.appendChild(inp);
    return lab;
  };
  const paintFx = () => {
    fxList.replaceChildren();
    const list = live().soundEffects || [];
    if (!list.length) fxList.appendChild(el("div", "field-note", "No sound effects on this scene."));
    list.forEach((fx, i) => {
      const row = el("div", "trim-fields sfx-row");
      row.appendChild(el("div", "field-note", fx.label || "sound effect"));
      const player = el("audio"); player.controls = true; player.preload = "none"; player.src = fx.url;
      row.appendChild(player);
      row.appendChild(fxNumber("Starts at (sec into the clip)", fx.at || 0, 0, 15, 0.01, (n) => {
        live().soundEffects[i].at = n; fxChanged();
      }));
      row.appendChild(fxNumber("Volume (1 = as recorded)", fx.volume ?? 1, 0, 4, 0.05, (n) => {
        live().soundEffects[i].volume = n; fxChanged();
      }));
      const remove = el("button", "btn btn-sm btn-ghost", "Remove");
      remove.onclick = () => {
        live().soundEffects.splice(i, 1);
        if (!live().soundEffects.length) delete live().soundEffects;
        fxChanged();
      };
      row.appendChild(remove);
      fxList.appendChild(row);
    });
  };
  const fxInput = el("input"); fxInput.type = "file"; fxInput.accept = "audio/*";
  fxInput.setAttribute("aria-label", "Add a sound effect");
  fxInput.addEventListener("change", async () => {
    const file = fxInput.files[0];
    if (!file) return;
    const slug = state.slug, shotId = raw.id;
    try {
      const ref = await API.uploadRef(slug, file);
      fxInput.value = "";
      if (state.slug !== slug) return;
      const shot = shotById(shotId);
      if (!shot) return;
      (shot.soundEffects = shot.soundEffects || []).push(
        { path: ref.path, url: ref.url, label: ref.label, at: 0, volume: 1 });
      fxChanged();
    } catch (err) { toast(err.message, "error"); }
  });
  fxPane.append(
    paneHint("Sound effects over the soundtrack", "mixed into the final cut; changing them never re-renders the scene"),
    fxList,
    field("Add a sound effect", fxInput),
    el("div", "field-note",
      "Each effect starts at a time in this scene's clip (as the scene's own player shows it), " +
      "so it stays on its action when scenes are trimmed or moved. Assemble the final cut to hear it.")
  );
  paintFx();
  pane("sfx", fxPane);

  /* --- resolved -------------------------------------------------------- */
  const resolved = el("div", "resolved-pane");
  resolved.id = "resolvedPrompt";
  const rp = el("div");
  rp.append(
    paneHint("exactly what the backend assembles, in order, from these sources"),
    resolved
  );
  pane("resolved", rp);

  panel.appendChild(panes);
  showTab(state.tab);
  // Only reachable when the shot carries a line but its model has no audio,
  // so there is no Dialogue tab to hold it — usually a line left behind by a
  // model switch. Shown rather than dropped, since a line you cannot see is
  // one you cannot delete.
  if (panelDubRow) panel.appendChild(panelDubRow);
  host.appendChild(panel);
  host.appendChild(lower);

  // which cast members appear in this shot
  const cast = state.board.characters || [];
  if (cast.length) {
    const castPanel = el("div", "panel");
    castPanel.style.marginTop = "var(--sp-3)";
    castPanel.appendChild(paneHint("Characters in this shot", "refer to them by name in the prompt"));

    const picks = el("div", "cast-picks");
    cast.forEach((ch) => {
      const on = (raw.characterIds || []).includes(ch.id);
      const pill = el("div", "cast-pick");
      pill.dataset.on = String(on);
      if (ch.image && (ch.image.url || ch.image.path)) {
        const img = el("img");
        img.src = ch.image.url || ch.image.path;
        pill.appendChild(img);
      }
      pill.appendChild(el("span", null, ch.name || "(unnamed)"));
      pill.onclick = () => {
        const ids = new Set(raw.characterIds || []);
        if (ids.has(ch.id)) ids.delete(ch.id);
        else ids.add(ch.id);
        const current = live();
        current.characterIds = [...ids];
        markDirty();
        renderEditor();
      };
      picks.appendChild(pill);
    });
    castPanel.appendChild(picks);

    const chosen = cast.filter((c) => (raw.characterIds || []).includes(c.id));
    const withMedia = chosen.filter((c) => c.image || c.voice);
    const modelNow = effectiveShotModel(raw);
    if (chosen.length && withMedia.length) {
      const mediaMsg =
        modelNow === "wan-i2v"
          ? `${withMedia.length} character reference set(s) are selected, but Wan 2.2 does not send separate Cast media — only the shot prompt and its required Start frame reach the model. Describe appearance in the Cast description instead.`
          : modelNow === "ltx-2.5"
          ? `${withMedia.length} character reference set(s) are selected, but LTX-2.5 has no reference-image mechanism at all — only the shot prompt and any Start/End frame anchor reach the model. Describe appearance in the Cast description instead.`
          : `${withMedia.length} character reference set(s) will be included in the Ref2VA request.`;
      castPanel.appendChild(el("div", "inline-warn", mediaMsg));
    }
    lower.appendChild(castPanel);
  }

  // Ref2VA receives Start/End frame images (manually chosen or chained from
  // the previous shot's last frame) as ordered references, never a hard
  // anchor. Wan and LTX-2.5 are the exceptions: neither has a reference-list
  // mode at all, and each wires Start (and, for LTX-2.5, End) frame directly
  // to its own image-to-video input instead — Wan requires one, LTX-2.5
  // does not.
  const isVideoShot = cap && cap.kind !== "image";
  if (isVideoShot) {
    const refPanel = el("div", "panel");
    refPanel.style.marginTop = "var(--sp-3)";
    const modelNow = effectiveShotModel(raw);
    const anchorMode = modelNow === "wan-i2v";
    const h3c = modelNow === STORYBOARD_MODEL && state.info?.backend?.id === "h3c";
    const native = h3c && raw.nativeFrames && (raw.startRef || raw.endRef) && !nativeFrameConflict(raw);
    refPanel.appendChild(paneHint(
      "Start & end references",
      modelNow === "wan-i2v"
        ? "Wan 2.2 requires a Start frame; End frame is not sent"
        : modelNow === "ltx-2.5"
        ? "sent to LTX-2.5 as hard-pinned anchors, not ordered references — the frame IS that picture"
        : native ? "native H3 first and last frames"
        : "described to H3 as the clip's first and last frame"
    ));

    const slots = el("div", "ref-slots");
    slots.appendChild(refSlot("Start frame", raw, "startRef"));
    slots.appendChild(refSlot("End frame", raw, "endRef"));
    refPanel.appendChild(slots);
    if (h3c && (raw.startRef || raw.endRef || raw.nativeFrames)) {
      const label = el("label", "toggle");
      const input = el("input");
      input.type = "checkbox";
      input.checked = !!raw.nativeFrames;
      input.addEventListener("change", () => {
        if (input.checked) live().nativeFrames = true;
        else delete live().nativeFrames;
        markDirty();
        render();
      });
      label.append(input, el("span", "toggle-track"), el("span", null, "Use native H3 frames for continuity"));
      refPanel.appendChild(label);
      if (raw.nativeFrames && !native) {
        refPanel.appendChild(el("div", "field-note warn", nativeFrameConflict(raw)
          ? "Using Ref2VA to keep the additional picture, video, voice or song references."
          : "Choose a start or end frame to use this setting."));
      }
    }

    if (idx > 0) {
      const wrap = el("div");
      wrap.style.marginTop = "var(--sp-3)";
      const chained = raw.startRef && raw.startRef.kind === "chain" ? raw.startRef : null;
      const t = el("label", "field-note", "Chain start frame from ");
      const pick = el("select");
      pick.setAttribute("aria-label", "Chain start frame from");
      const none = el("option", null, chained || !raw.startRef ? "No chain" : "No chain (keeps the picked Start frame)");
      none.value = "";
      pick.appendChild(none);
      // Earlier shots only, nearest first: the usual pick is the shot just
      // before, and the server refuses a chain to a later shot.
      for (let j = idx - 1; j >= 0; j--) {
        const s = shots()[j];
        const o = el("option", null,
          `Shot ${j + 1} · ${s.title || "Untitled"}${j === idx - 1 ? " (previous)" : ""} — last frame`);
        o.value = s.id;
        pick.appendChild(o);
      }
      const problem = chainProblem(raw, idx);
      if (chained && problem) {
        const o = el("option", null, "⚠ broken chain");
        o.value = chained.from;
        pick.appendChild(o);
      }
      pick.value = chained ? chained.from : "";
      pick.addEventListener("change", () => {
        const current = live();
        if (pick.value) current.startRef = chainRef(pick.value);
        else if (current.startRef && current.startRef.kind === "chain") current.startRef = null;
        markDirty();
        render();
      });
      t.appendChild(pick);
      wrap.appendChild(t);
      if (problem) wrap.appendChild(el("div", "field-note warn", problem));
      else if (chained && shotIndex(chained.from) !== idx - 1) {
        wrap.appendChild(el("div", "field-note",
          `Skips shot${idx - shotIndex(chained.from) > 2 ? "s" : ""} ${shotIndex(chained.from) + 2}` +
          `${idx - shotIndex(chained.from) > 2 ? `–${idx}` : ""}: this shot picks up where shot ` +
          `${shotIndex(chained.from) + 1} ends, and the continuity check treats the shots between as a cutaway.`));
      }
      wrap.appendChild(el("div", "field-note",
        modelNow === "wan-i2v" || modelNow === "ltx-2.5"
          ? `Sent to ${modelNow === "wan-i2v" ? "Wan 2.2" : "LTX-2.5"} as a hard-pinned anchor — the opening frame IS that picture, not guidance. Upload a still above instead for a hand-picked opening image.`
          : native ? "The last visible frame of the linked scene becomes the native opening frame."
          : "Sent to Ref2VA as an ordered reference — guides the opening (identity, environment, lighting, direction of motion) without pinning an exact frame. Upload a still above instead for a hand-picked opening image."));
      refPanel.appendChild(wrap);
    }
    refPanel.appendChild(
      el(
        "div",
        "hint-body",
        modelNow === "wan-i2v"
          ? "Wan 2.2 wires Start frame directly to the model's image-to-video input, and requires one — this checkpoint has no text-only mode, and rendering without a Start frame set will fail. End frame is not sent — Wan has no port for one. Separate Cast, style and shot-reference images are not sent either."
          : modelNow === "ltx-2.5"
          ? "LTX-2.5 has a genuine text-only mode, so Start/End frame are optional here — but when set, each is wired straight to the model as a hard anchor (the opening/closing frame IS that picture), not a soft reference. Separate Cast, style and shot-reference images are not sent — describe appearance in the prompt instead."
          : native ? "FL2VA uses the selected frames directly. Images are centre-cropped to fit. Drafts use a smaller canvas and the scene’s own steps. Check motion at the join."
          : "The Start frame is described to H3 as the clip's first frame and the End frame as its last. The clip opens (or ends) close to that picture when the prompt describes a composition that agrees with it. Cast portraits and shot references set identity and look for the whole clip."
      )
    );
    lower.appendChild(refPanel);
    const trim = el("div", "panel");
    trim.appendChild(paneHint("Trim and fades for the final cut", "trim removes whole frames at this shot's 24fps; fades are in seconds"));
    // Small numbers, so label and box share a line and the fields sit two to a row.
    const trimFields = el("div", "trim-fields");
    trim.appendChild(trimFields);
    for (const [key, title, hint] of [
      ["trimIn", "Trim start (frames)", "Remove this many frames from the start of the clip (24 frames = 1 second)"],
      ["trimOut", "Trim end (frames)", "Remove this many frames from the end of the clip (24 frames = 1 second)"],
    ]) {
      const label = el("label", "field-note trim-field", title);
      label.title = hint;
      const input = el("input"); input.type = "number"; input.min = "0"; input.step = "1";
      input.value = String(Math.round((raw[key] || 0) * 24));
      input.addEventListener("change", () => {
        const n = Number(input.value);
        if (Number.isFinite(n) && n >= 0) { live()[key] = Math.round(n) / 24; markDirty(); }
      });
      label.appendChild(input); trimFields.appendChild(label);
    }
    // Fades to or from black belong to the shot they happen in.
    // A crossfade plays over the start of this
    // shot while the one before runs on underneath, so nothing moves in the cut
    // (and the first shot has none).
    const fadeFields = [
      ["fadeInSeconds", "Fade in (sec)", 3, "Fade in from black at the start of this shot, in seconds. 0 = off"],
      ["fadeOutSeconds", "Fade out (sec)", 3, "Fade out to black at the end of this shot, in seconds. 0 = off"],
      ...(idx > 0 ? [["crossfadeSeconds", "Crossfade in (sec)", 2, "Blend in from the previous shot over the first seconds of this one. The cut's timing does not change. 0 = a straight cut"]] : []),
    ];
    for (const [key, title, max, hint] of fadeFields) {
      const label = el("label", "field-note trim-field", title);
      label.title = hint;
      const input = el("input"); input.type = "number"; input.min = "0"; input.max = String(max); input.step = "0.05";
      input.value = String(raw[key] || 0);
      input.addEventListener("change", () => {
        const n = Number(input.value);
        if (Number.isFinite(n) && n >= 0 && n <= max) { live()[key] = n; markDirty(); }
        else input.value = String(live()[key] || 0);   // out of range: put the saved value back
      });
      label.appendChild(input); trimFields.appendChild(label);
    }
    const pictureOnlyToggle = el("label", "toggle");
    const pictureOnlyBox = el("input");
    pictureOnlyBox.type = "checkbox";
    pictureOnlyBox.checked = raw.pictureOnlyFade === true;
    pictureOnlyBox.addEventListener("change", () => {
      if (pictureOnlyBox.checked) live().pictureOnlyFade = true;
      else delete live().pictureOnlyFade;
      markDirty();
    });
    pictureOnlyToggle.append(pictureOnlyBox, el("span", "toggle-track"),
                             el("span", null, "Fade picture only"));
    trim.appendChild(pictureOnlyToggle);
    trim.appendChild(el("div", "field-note",
      "0 = off. Fade picture only keeps the shot audio and soundtrack playing through fades to and from black. " +
      "A crossfade blends in from the previous shot over the start of this one and never changes the cut's timing or lip-sync. " +
      "The dissolve shortens to fit the previous shot’s remaining footage. With fewer than two spare frames it becomes a straight cut."));
    trim.appendChild(el("div", "field-note", "Trims and fades affect assembly only. Continuity references use the original final rendered frame."));
    // H3 always generates sound, even for a title card with nothing to hear.
    // Muting drops the clip's own audio (and any dub on it) from the cut; the
    // soundtrack keeps playing underneath. The render itself is untouched.
    const muteToggle = el("label", "toggle");
    const muteBox = el("input");
    muteBox.type = "checkbox";
    muteBox.checked = !!raw.muteAudio;
    muteBox.addEventListener("change", () => {
      live().muteAudio = muteBox.checked;
      markDirty();
    });
    muteToggle.style.marginTop = "var(--sp-3)";
    muteToggle.append(muteBox, el("span", "toggle-track"),
                      el("span", null, "Mute this shot's audio in the final cut"));
    trim.append(muteToggle, el("div", "field-note",
      "Silences everything H3 generated for this shot (sound effects, ambience, speech). The soundtrack added at assembly still plays."));
    lower.appendChild(trim);
    renderBoundaryReview(host, raw, idx);
  }

  if (isVideoShot) {
    const refPanel = el("div", "panel");
    refPanel.style.marginTop = "var(--sp-3)";
    refPanel.appendChild(paneHint("References", videoRecreationEnabled() ? "Add viewpoint accepts images and videos" : "Add viewpoint accepts images"));
    refPanel.appendChild(shotReferenceImages(raw));

    const noteModel = effectiveShotModel(raw);
    const note = noteModel === "wan-i2v"
      ? "Wan 2.2 is the selected video engine. These separate images are retained on the board but are not sent — Wan only reads the shot prompt and its required Start frame."
      : noteModel === "ltx-2.5"
      ? "LTX-2.5 is the selected video engine. These separate images are retained on the board but are not sent — LTX-2.5 only reads the shot prompt and its Start/End frame anchors."
      : `${cap.label.split("—")[0].trim()} uses these alongside the ` +
        `cast portraits selected for this shot. Style references are a library — ` +
        `add one here to include it in this shot's render. Tag an image as @name to ` +
        `address it directly in the shot prompt.`;
    refPanel.appendChild(el("div", "hint-body", note));
    if (videoRecreationEnabled()) refPanel.appendChild(el("div", "hint-body",
      "Use Add viewpoint to select or upload images and videos. H3 accepts up to 3 video clips per scene (32 MB each). " +
      "Describe changes in the Shot prompt, e.g. ‘Follow <Video 1>’s movement and camera, replacing the performer with Maya from Cast.’ " +
      "A reference video’s soundtrack also guides generated audio."));
    if (videoRecreationEnabled() && raw.referenceVideos?.length && noteModel === "ref2va") {
      if (Array.isArray(state.info?.recreationAdapters)) {
      const adapterOptions = [["", "Standard H3 references"], ["head-swap", "H3 Head Swap LoRA"], ["akatz", "Akatz Character Swap V1.5 LoRA"], ["source", "Keep original reference — no Cast replacement"]];
      refPanel.appendChild(field("Replacement adapter", select(adapterOptions, raw.recreationAdapter || "", value => {
        live().recreationAdapter = value;
        if (!value || value === "source") { live().recreationMasked=false;live().recreationIndividual=false; }
        markDirty(); render(); updateResolvedPreview();
      })));
      if (raw.recreationAdapter) {
        const installed = state.info?.recreationAdapters?.find(item => item.id === raw.recreationAdapter);
        refPanel.appendChild(el("div", "field-note", installed?.available
          ? (raw.recreationAdapter === "source" ? "Keeps the source footage and motion. Use for cutaways without replacement Cast. The continuous soundtrack comes from the original video." : "Replacement adapters use vpipe. With Draft off, 8 steps uses the installed eight-step Turbo recipe and 16 steps uses the full model. Head Swap changes heads; review both identities in multi-person shots.")
          : "This adapter needs installation in server settings before rendering."));
      }
      }
      refPanel.appendChild(castIdentityControls(raw));
      if (raw.recreationMask && raw.recreationAdapter && raw.recreationAdapter !== "source") {
        const label=el("label","toggle"); const keep=el("input");keep.type="checkbox";keep.checked=!!raw.recreationMasked;
        keep.disabled=!state.info?.recreationSourceProtection && !keep.checked;
        keep.onchange=()=>{live().recreationMasked=keep.checked;live().recreationIndividual=keep.checked;markDirty();render();};
        label.append(keep,el("span",null,"Protect source outside tracked heads (experimental)"));refPanel.append(label);
        const preview=el("button","btn btn-sm","Preview head map…");preview.type="button";preview.onclick=()=>previewRecreationMask(raw);refPanel.append(preview);
        if (raw.recreationMasked) {
          refPanel.appendChild(el("div","field-note","Original body, clothing, camera and background stay outside the visible head edits. Multiple Cast members are replaced in separate passes. Inspect profiles, edges and singing; generated head performance remains approximate."));
          refPanel.appendChild(field("Intro caption replacement",input("text",raw.recreationCaption || "",value=>{live().recreationCaption=value;markDirty();}),"Leave blank to retain source lettering."));
        }
      }
      const singing = el("label", "toggle");
      const checkbox = el("input"); checkbox.type = "checkbox";
      checkbox.checked = !!raw.followReferenceSinging;
      checkbox.onchange = () => { live().followReferenceSinging = checkbox.checked; markDirty(); updateResolvedPreview(); };
      singing.append(checkbox, el("span", "toggle-track"), el("span", null, "Follow reference singing and lip-sync"));
      refPanel.append(singing, el("div", "field-note", "Leave Dialogue empty to follow the reference clip’s vocals and mouth movements. Describe the character replacements in the Shot prompt."));
    }
    lower.appendChild(refPanel);
  }

  // params
  const params = el("div", "panel");
  params.style.marginTop = "var(--sp-3)";
  params.appendChild(cardHeading("Parameters"));

  const isImage = cap && cap.kind === "image";
  const row = el("div", "field-row");
  if (!isImage) {
    // A duration picker rather than a frames box. Clip length is not free —
    // H3 only accepts 17n+5 frames and will not decode below 39 — so offering
    // every integer just invites a value that gets silently snapped. People
    // think in seconds anyway; the frame count stays visible so nothing is
    // hidden.
    const options = validLengths(cap);
    const exact = options.some(([f]) => f === raw.frames);
    if (!exact) options.push([raw.frames, `${fmtDur(raw.frames)} (${raw.frames}f, custom)`]);
    options.sort((a, b) => a[0] - b[0]);

    row.appendChild(
      field(
        "Duration",
        durationControl(
          select(
            options.map(([f, label]) => [String(f), label]),
            String(raw.frames),
            (v) => {
              live().frames = Number(v);
              markDirty();
              renderEditor();   // safe: a select commits on change, not per key
              renderStrip();
            }
          ),
          lengthCheck(raw, cap, live)
        ),
        null,
        frameHint(raw.frames, cap)
      )
    );
  }
  const stepsInput = input("number", sceneSteps(raw), (v) => {
    live().steps = Number(v);
    markDirty();
    renderStrip();
  });
  if (effectiveShotModel(raw) === "ltx-2.5") {
    stepsInput.disabled = true;
    stepsInput.title = "LTX-2.5 distilled always uses 8 steps";
  }
  row.appendChild(field("Steps", stepsInput));
  params.appendChild(row);

  const row2 = el("div", "field-row");
  row2.appendChild(
    field("Seed", input("number", raw.seed, (v) => {
      live().seed = Number(v);
      markDirty();
    }))
  );
  row2.appendChild(
    field(
      "Length",
      readOnly(isImage ? "still image" : `${raw.frames} frames @ 24fps`)
    )
  );
  params.appendChild(row2);

  const projRes = projectResolution();
  if (cap && cap.resolutions.length && !cap.resolutions.includes(projRes)) {
    params.appendChild(
      el(
        "div",
        "inline-warn",
        `⚠ the project resolution ${projRes} is not one this model lists ` +
          `(${cap.resolutions.join(", ")}) — change it in Clip settings`
      )
    );
  }
  if (cap && !cap.available) {
    params.appendChild(el("div", "inline-warn", `⚠ ${cap.unavailableReason}`));
  }
  lower.appendChild(params);
}

/** The one resolution every shot renders at — a storyboard makes one video. */
function projectResolution() {
  return (state.board && state.board.defaults && state.board.defaults.resolution)
    || "960x544";
}

/** Every resolution any available model offers, for the project-level picker. */
function allResolutions() {
  const seen = [];
  state.models.forEach((m) => {
    if (!m.available) return;
    (m.resolutions || []).forEach((r) => {
      if (!seen.includes(r)) seen.push(r);
    });
  });
  return seen.length ? seen : ["960x544"];
}

/** Nearest common ratio name for a WxH string. */
function aspectOf(res) {
  const [w, h] = res.split("x").map(Number);
  if (!w || !h) return "other";
  const r = w / h;
  const named = [
    ["21:9", 21 / 9],
    ["16:9", 16 / 9],
    ["4:3", 4 / 3],
    ["1:1", 1],
    ["3:4", 3 / 4],
    ["9:16", 9 / 16],
  ];
  let best = "other";
  let bestErr = 0.06;   // within ~6% counts as that ratio
  named.forEach(([name, target]) => {
    const err = Math.abs(r - target) / target;
    if (err < bestErr) {
      bestErr = err;
      best = name;
    }
  });
  return best;
}

/** Aspect -> resolutions, from what the models actually offer. */
function resolutionsByAspect() {
  const groups = {};
  allResolutions().forEach((r) => {
    const a = aspectOf(r);
    (groups[a] = groups[a] || []).push(r);
  });
  return groups;
}

/* --- upscaling (server/upscale.py) ----------------------------------------

   Offered once the frame size is the 768p canvas: the finished video at
   1080p, 2K or 4K, by AI (Real-ESRGAN on each scene's clip as it renders,
   or SeedVR2 on each clip when the cut is assembled, 2K at most) or by a
   plain resize of the joined cut, kept side by side to compare. */
const UPSCALE_TARGETS = [["off", "Off"], ["1080", "1080p"], ["1440", "2K (1440p)"], ["2160", "4K (2160p)"]];
const UPSCALE_METHODS = [["ai", "AI upscale (Real-ESRGAN)"], ["seedvr2", "AI video upscale (SeedVR2, up to 2K)"],
                         ["resize", "Simple resize (to compare)"]];
const UPSCALE_LONG = { 1080: 1920, 1440: 2560, 2160: 3840 };
// How much of each scene's own render is mixed back into SeedVR2's clip
// (server/upscale.py RAW_BLEND_DEFAULT): SeedVR2 alone can make faces look
// painted, as if wearing heavy matte make-up.
const RAW_BLEND_DEFAULT = 50;
const RAW_BLEND_CHOICES = [["0", "None (SeedVR2 only)"], ["25", "25%"], ["40", "40%"],
                           ["50", "50%"], ["60", "60%"], ["75", "75%"]];

// A board that hasn't picked a method: SeedVR2 when it is installed, as on the server.
function defaultUpscaleMethod() {
  return state.info && state.info.seedvr2 && state.info.seedvr2.ok ? "seedvr2" : "ai";
}
function upscaleChoice() {
  const u = state.board && state.board.assembly && state.board.assembly.upscale;
  return u && typeof u === "object" ? u : null;
}
function upscaleEligible(res = projectResolution()) {
  const [w, h] = String(res || "").split("x").map(Number);
  return Math.min(w, h) >= 768;
}
function upscaleActive() {
  const u = upscaleChoice();
  return !!(u && u.target && u.target !== "off" && upscaleEligible());
}
function upscaleAI() {
  return upscaleActive() && (upscaleChoice().method || defaultUpscaleMethod()) === "ai";
}
// SeedVR2: scenes are upscaled when the cut is assembled, not as they render.
function upscaleSeedVR2() {
  return upscaleActive() && (upscaleChoice().method || defaultUpscaleMethod()) === "seedvr2";
}
// The same sizes as title_overlay.output_size on the server.
function upscaleSize(short, res = projectResolution()) {
  const [w, h] = res.split("x").map(Number);
  const long = UPSCALE_LONG[short] || Math.round(short * 16 / 9 / 2) * 2;
  for (const [tw, th] of [[short, long], [long, short], [short, short]]) {
    if (Math.abs((w / h) / (tw / th) - 1) <= 0.02) return `${tw}×${th}`;
  }
  return w <= h ? `${short}×${Math.round(h * short / w / 2) * 2}`
                : `${Math.round(w * short / h / 2) * 2}×${short}`;
}

function renderUpscaleSettings() {
  const host = $("#upscaleField");
  if (!host) return;
  host.innerHTML = "";
  host.hidden = !upscaleEligible();
  if (host.hidden) return;
  const u = upscaleChoice() || {};
  const set = (patch) => {
    state.board.assembly = state.board.assembly || {};
    state.board.assembly.upscale = {
      target: u.target || "off", method: u.method || defaultUpscaleMethod(),
      ...(u.rawBlend !== undefined ? { rawBlend: u.rawBlend } : {}), ...patch,
    };
    markDirty();
    render();
  };
  const select = (options, value, onChange) => {
    const s = el("select");
    options.forEach(([v, label]) => { const o = el("option", null, label); o.value = v; s.appendChild(o); });
    s.value = value;
    s.addEventListener("change", () => onChange(s.value));
    return s;
  };
  const method = u.method || defaultUpscaleMethod();
  // SeedVR2 stops at 2K (memory and time); the server makes a 4K choice 2K too.
  const target = method === "seedvr2" && u.target === "2160" ? "1440" : (u.target || "off");
  const methodSel = select(UPSCALE_METHODS, method, (v) =>
    set(v === "seedvr2" && target === "2160" ? { method: v, target: "1440" } : { method: v }));
  methodSel.disabled = target === "off";
  const targets = method === "seedvr2" ? UPSCALE_TARGETS.filter(([v]) => v !== "2160") : UPSCALE_TARGETS;
  const row = el("div", "field-row");
  row.append(field("Upscale the final video", select(targets, target, (v) => set({ target: v }))),
             field("Method", methodSel));
  const blend = Number.isFinite(Number(u.rawBlend)) ? Math.round(Number(u.rawBlend)) : RAW_BLEND_DEFAULT;
  if (method === "seedvr2" && target !== "off") {
    const choices = RAW_BLEND_CHOICES.some(([v]) => Number(v) === blend)
      ? RAW_BLEND_CHOICES : [...RAW_BLEND_CHOICES, [String(blend), `${blend}%`]];
    row.append(field("Mix in the raw render",
                     select(choices, String(blend), (v) => set({ rawBlend: Number(v) }))));
  }
  host.appendChild(row);
  const size = target !== "off" ? upscaleSize(Number(target)) : "";
  const tool = (state.info && (method === "seedvr2" ? state.info.seedvr2 : state.info.upscaler)) || {};
  let note;
  if (target === "off") {
    note = "Scenes render at 768p. Pick 1080p, 2K or 4K to upscale the finished video.";
  } else if (method === "ai") {
    note = `Each scene is upscaled 2× by Real-ESRGAN right after it renders (the Upscaling step in Output), ` +
      `and the cut is then scaled to ${size}. It takes about 3 seconds a frame at 1344×768, so a ` +
      `3-minute video adds roughly 3½ hours; scenes already rendered are upscaled when you assemble.`;
  } else if (method === "seedvr2") {
    note = `When you assemble, each scene is upscaled straight to ${size} by SeedVR2, a video model that ` +
      `keeps detail steady from frame to frame. It is slow: about 6 seconds a frame at 2K (12–15 minutes ` +
      `a scene, roughly 7½ hours for a 3-minute video the first time), and uses most of the Mac's memory ` +
      `while it runs. Later assemblies redo only scenes that were re-rendered.`;
    if (blend > 0) {
      note += ` Each upscaled scene then has ${blend}% of its own render mixed back in, which keeps ` +
        `faces from looking painted; it takes seconds a scene, and changing the amount needs no new upscale.`;
    }
  } else {
    note = `The joined cut is resized to ${size} (Lanczos): quick, but it adds no detail.`;
  }
  if (target !== "off") note += " Each result is also kept as final-<size>-<method>.mp4, so AI and resize can be compared.";
  host.appendChild(el("div", "field-note", note));
  if (target !== "off" && method !== "resize" && tool.ok === false) {
    host.appendChild(el("div", "field-warn", `⚠ ${tool.message}`));
  }
}

function frameSizeLabel(res, group) {
  const pixels = res.replace("x", " × ");
  if (group && group[0] === res && allResolutions().includes(res)) {
    return `${pixels}  · H3-Base 768p`;
  }
  if (allResolutions().includes(res)) return `${pixels}  · reduced`;
  return `${pixels}  · legacy custom`;
}

function aspectLabel(aspect) {
  return ({
    "21:9": "21:9 · ultrawide",
    "16:9": "16:9 · widescreen",
    "4:3": "4:3 · landscape",
    "1:1": "1:1 · square",
    "3:4": "3:4 · portrait",
    "9:16": "9:16 · vertical",
  })[aspect] || aspect;
}

/** Is this size one the selected model's own docs cite? */
function isTestedResolution(res) {
  const vids = state.models.filter((m) => m.available && m.kind === "video");
  if (!vids.length) return true;
  return vids.some((m) => (m.testedResolutions || []).includes(res));
}

/** Legal clip lengths for a model, as [frames, label] up to ~10s. */
function validLengths(cap) {
  const out = [];
  if (!cap) return out;
  const r = cap.frameRule;
  if (r.kind !== "affine") {
    for (const f of [24, 48, 72, 96, 120, 144, 192, 240]) {
      if (f >= r.minimum) out.push([f, `${fmtDur(f)} (${f}f)`]);
    }
    return out;
  }
  for (let n = 0; n < 40; n += 1) {
    const f = r.step * n + r.offset;
    if (f < r.minimum) continue;
    if (f > 250) break;
    out.push([f, `${fmtDur(f)} (${f}f)`]);
  }
  return out;
}

function fmtDur(frames, fps = 24) {
  return `${(frames / fps).toFixed(1)}s`;
}

/* ==========================================================================
   Length check (Parameters card)
   ========================================================================== */

// Estimates in flight, by shot id, so a re-render of the editor while the
// model is thinking still shows "Estimating…" instead of offering the button.
const lengthEstimating = new Set();

function lengthVerdict(est, frames) {
  if (frames < est.minFrames) return "short";
  if (frames < est.comfortableFrames) return "tight";
  return "ok";
}

function lengthEstimateStale(est, shot) {
  const basis = est.basis || {};
  return (basis.prompt || "") !== (shot.prompt || "").trim()
    || (basis.dialogueAt || 0) !== (shot.dialogueAt || 0)
    || (basis.dialogue || "") !== (shot.dialogue || "").trim();
}

/**
 * "Is this shot long enough?" — the prompt's action beats and the dialogue,
 * timed and snapped to lengths this model renders. A button beside the Duration
 * picker: pressed, it asks for the estimate and then shows it on the button
 * itself (coloured too short / tight / long enough). Clicking it opens a panel
 * with the detail and one-click "use minimum" / "use recommended", so changing
 * the duration is the user's choice. Repainted in place, so an estimate
 * landing while someone types in the prompt does not rebuild the editor.
 */
function lengthCheck(raw, cap, live) {
  const wrap = el("span", "length-check");
  const btn = el("button", "btn btn-sm length-btn");
  btn.type = "button";
  const pop = el("div", "length-pop");
  pop.hidden = true;
  wrap.append(btn, pop);

  const onDoc = (e) => {
    if (!wrap.isConnected || !wrap.contains(e.target)) close();
  };
  const onKey = (e) => { if (e.key === "Escape") close(); };
  function close() {
    pop.hidden = true;
    document.removeEventListener("click", onDoc, true);
    document.removeEventListener("keydown", onKey, true);
  }
  // Fixed under the button, so no panel or scroll area around it can clip it;
  // flipped above when it would run off the bottom of the window.
  function place() {
    const r = btn.getBoundingClientRect();
    const w = Math.min(380, window.innerWidth - 24);
    pop.style.width = `${w}px`;
    pop.style.left = `${Math.max(12, Math.min(r.left, window.innerWidth - w - 12))}px`;
    pop.style.top = `${r.bottom + 6}px`;
    if (r.bottom + 6 + pop.offsetHeight > window.innerHeight - 12) {
      pop.style.top = `${Math.max(12, r.top - 6 - pop.offsetHeight)}px`;
    }
  }
  function show() {
    pop.hidden = false;
    place();
    document.addEventListener("click", onDoc, true);
    document.addEventListener("keydown", onKey, true);
  }

  async function runEstimate() {
    const shot = live();
    const id = shot.id;
    lengthEstimating.add(id);
    paint();
    try {
      const result = await API.lengthEstimate(state.slug, id, {
        dialogueAt: shot.dialogueAt || 0,
        prompt: shot.prompt || "", dialogue: shot.dialogue || "", dialogueStyle: shot.dialogueStyle || "",
      });
      const target = shotById(id);
      if (target) {
        target.lengthEstimate = result;
        markDirty();
      }
    } catch (err) {
      toast(`Length check failed: ${err.message}`, "error");
    } finally {
      lengthEstimating.delete(id);
      if (wrap.isConnected) {
        paint();
        // The point of asking: show the answer, with the choice to act on it.
        if (live().lengthEstimate) show();
      }
    }
  }

  function paint() {
    const shot = live();
    const est = shot.lengthEstimate;
    const busy = lengthEstimating.has(shot.id);
    const frames = Number(shot.frames) || 0;
    const stale = !!(est && lengthEstimateStale(est, shot));
    const v = est ? lengthVerdict(est, frames) : "";

    btn.className = `btn btn-sm length-btn${est && !busy ? ` length-${v}` : ""}`;
    btn.textContent = busy ? "⏱ Estimating…"
      : est ? `⏱ ≈ ${fmtDur(est.comfortableFrames)}${stale ? " ⚠" : ""}`
      : "⏱ Check length";
    btn.disabled = busy || (!est && !(shot.prompt || "").trim());
    btn.title = busy ? "Asking the board's AI model to time each action in the prompt…"
      : est ? `Estimated ${fmtDur(est.comfortableFrames)} recommended (minimum ${fmtDur(est.minFrames)}). Click for details.`
      : (shot.prompt || "").trim()
        ? "Is this duration long enough for every action in the prompt and the dialogue? "
          + "Asks the board's AI model to time them. Takes about 15–60 seconds."
        : "Write a shot prompt first: the estimate is made from it.";

    pop.replaceChildren();
    if (!est) return;

    const summary = el("div", `length-summary length-${v}`);
    const say = {
      short: `Too short: ${fmtDur(frames)} is under the ${fmtDur(est.minFrames)} minimum`,
      tight: `Tight: ${fmtDur(frames)} fits, but ${fmtDur(est.comfortableFrames)} would feel unhurried`,
      ok: `Long enough: ${fmtDur(frames)} covers the ${fmtDur(est.comfortableFrames)} recommended`,
    }[v];
    summary.appendChild(el("div", null, say));
    summary.appendChild(el("div", "length-range",
      `Minimum ${fmtDur(est.minFrames)} (${est.minFrames}f) · recommended `
      + `${fmtDur(est.comfortableFrames)} (${est.comfortableFrames}f)`
      + (est.limitedBy === "dialogue" ? " · set by the dialogue" : "")));
    pop.appendChild(summary);

    const use = el("div", "length-actions");
    [["Use minimum", est.minFrames], ["Use recommended", est.comfortableFrames]].forEach(([label, f]) => {
      if (!f || f === frames) return;
      const b = el("button", "btn btn-sm", `${label} · ${fmtDur(f)}`);
      b.type = "button";
      b.addEventListener("click", () => {
        close();
        live().frames = f;
        markDirty();
        renderEditor();
        renderStrip();
      });
      use.appendChild(b);
    });
    if (use.children.length) pop.appendChild(use);
    else pop.appendChild(el("div", "field-note", "The duration already matches the estimate."));

    if (est.tooLongForOneShot) {
      pop.appendChild(el("div", "field-warn",
        "⚠ More than MiniMax H3's ~15 s per clip — consider splitting this into two shots."));
    }
    if (stale) {
      pop.appendChild(el("div", "field-warn",
        "⚠ The prompt or dialogue has changed since this estimate — re-estimate to update it."));
    }

    const details = el("details", "length-details");
    details.appendChild(el("summary", null,
      `${est.beats.length} action${est.beats.length === 1 ? "" : "s"}, `
      + `${est.actionSeconds.min}–${est.actionSeconds.comfortable}s`
      + (est.dialogueSeconds ? ` · dialogue ${est.dialogueSeconds}s` : "")));
    const list = el("ol", "length-beats");
    est.beats.forEach((b) => {
      const li = el("li");
      li.appendChild(el("span", "length-beat-time", `${b.min}–${b.comfortable}s`));
      li.appendChild(el("span", null, b.action));
      list.appendChild(li);
    });
    details.appendChild(list);
    if (est.dialogueSeconds) {
      details.appendChild(el("div", "field-note",
        `Dialogue: ${est.dialogueSeconds}s (${est.dialogueBasis}), plus a short beat before `
        + "and after. It runs during the action, so the longer of the two sets the minimum."));
    }
    if (est.note) details.appendChild(el("div", "field-note", est.note));
    details.appendChild(el("div", "field-note",
      `Timed by ${est.service || "the board's AI model"}. Action times are an estimate; `
      + "dialogue is measured from the take when one exists."));
    pop.appendChild(details);

    const again = el("button", "btn btn-ghost btn-sm length-again", "Re-estimate");
    again.type = "button";
    again.title = "Time the prompt again. Takes about 15–60 seconds.";
    again.addEventListener("click", () => { close(); runEstimate(); });
    pop.appendChild(again);
  }

  btn.addEventListener("click", () => {
    if (lengthEstimating.has(live().id)) return;
    if (!live().lengthEstimate) { runEstimate(); return; }
    if (pop.hidden) show(); else close();
  });
  paint();
  return wrap;
}

/**
 * Mirror of the backend's prompt assembly: scene, then this shot, then the
 * soundscape as a trailing clause — and no soundscape at all for a model with
 * no audio, where it would only compete with the visual description.
 */
function updateResolvedPreview() {
  // Only touches the DOM if the node is actually in the document — during a
  // render the element still lives in a detached subtree, which is why the
  // text is set directly there instead of through this function.
  if (state.tab === "resolved") paintResolvedPane();
}

/* Takes the node rather than looking it up: during renderEditor the pane is
   still in a detached subtree, so a document query would find nothing and the
   tab would paint blank. */
function paintResolvedInto(host, raw) {
  if (!host || !raw) return;
  host.innerHTML = "";

  const requestId = String((Number(host.dataset.requestId) || 0) + 1);
  host.dataset.requestId = requestId;
  host.appendChild(el("div", "hint", "Resolving render inputs…"));
  req("POST", "/api/render-preview", {board: state.board, shot: raw}).then((result) => {
    if (host.dataset.requestId !== requestId) return;
    host.innerHTML = "";
    host.appendChild(el("div", "seg-source", `${result.model} · ${result.dialogueSource}`));
    host.appendChild(el("div", "seg-text", result.prompt));
    for (const ref of result.references) host.appendChild(el("div", "hint", `${ref.token} · ${ref.tag ? "@" + ref.tag + " · " : ""}${ref.name} · ${ref.role}`));
    for (const warning of result.warnings) host.appendChild(el("div", "inline-warn", warning));
  }).catch((error) => {
    if (host.dataset.requestId === requestId) { host.innerHTML = ""; host.appendChild(el("div", "inline-warn", error.status === 404 ? "Restart the Storyboard server after the active render queue finishes to enable the updated render preview." : error.message)); }
  });
}

/** Repaint whatever is already on screen, for live edits after a render. */
function paintResolvedPane() {
  paintResolvedInto($("#resolvedPrompt"), selectedShot());
}

function frameHint(frames, cap) {
  if (!cap) return null;
  const r = cap.frameRule;
  if (r.kind === "any") return null;
  if (frames < r.minimum) return `⚠ needs ≥ ${r.minimum} — shorter will not decode`;
  if ((frames - r.offset) % r.step !== 0) {
    let snapped = frames;
    while ((snapped - r.offset) % r.step !== 0) snapped += 1;
    return `⚠ will be snapped up to ${snapped}`;
  }
  return `${r.step}n + ${r.offset} — ok`;
}

function alignUp(v, align) {
  if (!align || align <= 1) return v;
  return Math.ceil(v / align) * align;
}

// Mirrors the backend's _draft_geometry. A draft only shrinks the frame; the
// steps stay the shot's own.
/* A locked shot's frozen render record -- what its clip was actually
   rendered with -- or null. Locked shots report this, never the project's
   current size or steps (server/render_record.py fills it in). */
function lockedRecord(raw) {
  const r = raw && raw.locked && raw.renderedWith;
  return r && r.width && r.height ? r : null;
}

// Mirror server/h3_inputs.py for the next-render labels.
function nativeFrameConflict(raw) {
  const s = state.board.soundtrack;
  const line = !!raw.dialogue?.trim();
  const song = raw.muteAudio && s?.enabled && s.lipSync && s.source === "upload" &&
    state.board.assembly?.backgroundAudio?.path &&
    (line ? raw.dialogueSource !== "recording" : raw.songInstrumental || raw.songVocalBy?.trim());
  const speaker = state.board.characters?.find(c => c.id === raw.speakerId);
  const voice = line && raw.dialogueSource !== "recording" && (speaker ? speaker.voice?.path : shotClonesVoice(raw));
  return !!(song || voice || raw.startRef?.tag || raw.endRef?.tag || raw.referenceImages?.length ||
    (videoRecreationEnabled() && (raw.referenceVideos?.length || raw.recreationAdapter)) ||
    state.board.characters?.some(c => c.image && raw.characterIds?.includes(c.id)));
}

function hasVisualReference(raw) {
  return !!(raw.startRef || raw.endRef || raw.referenceImages?.length ||
    (videoRecreationEnabled() && raw.referenceVideos?.length) ||
    state.board.characters?.some(c => c.image && raw.characterIds?.includes(c.id)));
}

function h3Transformer(raw) {
  if (state.info?.backend?.id !== "h3c" || effectiveShotModel(raw) !== STORYBOARD_MODEL)
    return effectiveShotModel(raw);
  return !hasVisualReference(raw) || (raw.nativeFrames && !nativeFrameConflict(raw)) ? "fl2va" : "ref2va";
}

function turboDraft(raw) {
  const d = state.board.defaults || {};
  const backend = state.info?.backend;
  return !!d.draft && !d.sketch && h3Transformer(raw) === STORYBOARD_MODEL && !!backend?.turbo;
}

function turboDraftSteps() {
  const b = state.info?.backend;
  return (b?.id === "h3c" && state.board.defaults.detailedDraft && b.detailedSteps) || b?.turboSteps;
}

function halfTurboGeometry(w, h) {
  return [alignUp(w / 2, 32), alignUp(h / 2, 32)];
}

/* Same sums as detailed_size in h3c_backend.py: about 960x544, never larger than the project. */
function detailedGeometry(w, h) {
  const f = Math.min(1, Math.sqrt((960 * 544) / (w * h)));
  return f === 1 ? [alignUp(w, 32), alignUp(h, 32)] : [w, h].map(n => Math.floor(n * f / 32 + 0.5) * 32);
}

function previewGeometry(raw, w, h, cap) {
  const h3Turbo = state.info?.backend?.id === "h3c" && state.info.backend.turbo &&
    h3Transformer(raw) === STORYBOARD_MODEL && !state.board.defaults.sketch;
  if (h3Turbo) {
    const small = hasVisualReference(raw) && !(videoRecreationEnabled() && raw.recreationAdapter);
    return small && state.board.defaults.detailedDraft ? detailedGeometry(w, h)
      : small && state.board.defaults.halfTurbo ? halfTurboGeometry(w, h) : [w, h];
  }
  return turboDraft(raw) ? [w, h] : draftGeometry(w, h, cap ? cap.sizeAlign : 16);
}

function draftGeometry(w, h, align = 16) {
  const scale = Math.min(0.5, 384 / Math.max(w, h));
  return [
    alignUp(Math.max(align, Math.round(w * scale)), align),
    alignUp(Math.max(align, Math.round(h * scale)), align),
  ];
}

/* --- stage tiles ----------------------------------------------------------

   A plain-language view of what a render is actually doing, for someone who
   has never heard of "denoise" or "vae decode". The tile set and the phase
   mapping are grounded in server/backends/vpipe_backend.py's own
   PHASE_ORDER/PHASE_WEIGHTS (encoding references / denoise / vae decode) and
   the orchestrator's steps around them (build the spec, validate the
   result) — not invented busywork. "References" only appears for Ref2VA
   (FL2VA never has that phase), and "Voice" only for a shot whose dialogue
   still needs a separate TTS dub — see shotClonesVoice(). */

const STAGE_PHASE_KEY = {
  "encoding references": "refs",
  "denoise": "gen",
  "vae decode": "dev",
  "upscaling": "upscale",
};

function stageTiles(raw, shot) {
  const isRef2va = true;
  const needsDub = !!(raw.dialogue || "").trim() && !shotClonesVoice(raw);

  // icon ids match the <symbol>/<g> ids in index.html's stage-icon sprite —
  // see the comment there for why these are hand-drawn inline SVG rather
  // than an icon font or CDN.
  const tiles = [
    { key: "prep", label: "Preparing" },
    ...(isRef2va ? [{ key: "refs", label: "References" }] : []),
    { key: "gen", label: "Generating" },
    { key: "dev", label: "Developing" },
    ...(needsDub ? [{ key: "voice", label: "Voice" }] : []),
    { key: "upscale", label: "Upscaling" },
    { key: "done", label: "Done" },
  ];
  // Upscaling runs only for an AI-upscaled 768p board (Settings -> Frame
  // size -> Upscale); otherwise the tile stays, marked off.
  const upscaling = upscaleAI();
  const upTile = (t, st) => {
    if (t.key !== "upscale") return { ...t, state: st };
    if (!upscaling && upscaleSeedVR2() && shot.phase !== "upscaling" && shot.phase !== "upscale failed") {
      const fresh = st === "done" && raw.upscaled && String(raw.upscaled.file || "").includes("-seedvr2-");
      return { ...t, state: fresh ? "done" : "off", label: fresh ? "Upscaled" : "Upscale at assembly",
               title: "SeedVR2 upscales each scene when the cut is assembled" };
    }
    if (!upscaling && !upscaleSeedVR2()) {
      return { ...t, state: "off", label: "Upscale off",
               title: upscaleActive() ? "Simple resize: the cut is resized when it is assembled" : "Upscaling is off (Settings → Frame size)" };
    }
    const pct = shot.heartbeat && shot.heartbeat.phasePercent;
    if (st === "active") return { ...t, state: st, label: pct != null ? `Upscaling ${Math.round(pct)}%` : "Upscaling" };
    if (shot.phase === "upscale failed") return { ...t, state: "failed", label: "Upscale failed" };
    if (st === "done" && !(shot.phase === "upscaled" || raw.upscaled)) return { ...t, state: "pending" };
    return { ...t, state: st };
  };

  const status = shot.status;
  const order = tiles.map((t) => t.key);

  if (!status || status === "draft") {
    return tiles.map((t) => upTile(t, "pending"));
  }
  if (status === "queued") {
    return tiles.map((t, i) => upTile(t, i === 0 ? "active" : "pending"));
  }
  if (status === "running") {
    const activeKey = STAGE_PHASE_KEY[shot.phase] || "prep";
    const activeIdx = Math.max(0, order.indexOf(activeKey));
    return tiles.map((t, i) =>
      upTile(t, i < activeIdx ? "done" : i === activeIdx ? "active" : "pending"));
  }
  // A terminal status: done, failed, blocked, review, interrupted.
  return tiles.map((t) => {
    if (t.key === "voice") return { ...t, state: raw.dubUrl ? "done" : "pending" };
    if (t.key === "done") return { ...t, state: status === "done" ? "done" : "failed" };
    if (t.key === "upscale") return upTile(t, status === "done" || status === "review" ? "done" : "pending");
    return { ...t, state: "done" };
  });
}

const SVG_NS = "http://www.w3.org/2000/svg";

function stageIconSvg(key) {
  const svg = document.createElementNS(SVG_NS, "svg");
  svg.setAttribute("class", "stage-tile-icon");
  svg.setAttribute("viewBox", "0 0 24 24");
  svg.setAttribute("aria-hidden", "true");
  const use = document.createElementNS(SVG_NS, "use");
  use.setAttribute("href", `#stage-icon-${key}`);
  svg.appendChild(use);
  return svg;
}

function renderStageTiles(raw, shot) {
  const row = el("div", "stage-tiles");
  row.dataset.shotId = raw.id;
  stageTiles(raw, shot).forEach((t) => {
    const tile = el("div", "stage-tile");
    tile.dataset.state = t.state;
    tile.dataset.key = t.key;
    tile.title = t.title || t.label;
    tile.appendChild(stageIconSvg(t.key));
    tile.appendChild(el("span", "stage-tile-label", t.label));
    row.appendChild(tile);
  });
  return row;
}

/* The poll's path: states patched in place on the existing tiles, never
   rebuilt — so the active tile's pulse animation is not restarted every
   second the way a fresh element would restart it. Only rebuilds if the
   tile *set* itself changed (dialogue added/removed mid-session). */
function paintStageTiles(raw, shot) {
  const row = document.querySelector(`.stage-tiles[data-shot-id="${raw.id}"]`);
  if (!row) return;
  const states = stageTiles(raw, shot);
  const nodes = row.querySelectorAll(".stage-tile");
  if (nodes.length !== states.length) {
    row.replaceWith(renderStageTiles(raw, shot));
    return;
  }
  nodes.forEach((node, i) => {
    if (node.dataset.state !== states[i].state) node.dataset.state = states[i].state;
    const label = node.querySelector(".stage-tile-label");
    if (label && label.textContent !== states[i].label) label.textContent = states[i].label;
  });
}

/* --- stills ---------------------------------------------------------------- */

// One still (the opening frame). Boards from before may also hold an "end"
// still; it is simply not shown.
const STILL_PHASE_LABELS = { start: "Opening frame" };
const STILL_PHASE_ORDER = ["start"];

/* A generic full-size viewer, built on demand rather than living in
   index.html, since nothing about it is specific to any one dialog. */
/* large: show the picture at 800x800 or more (style references). */
function openLightbox(src, alt, large) {
  const overlay = el("div", large ? "lightbox-overlay lightbox-large" : "lightbox-overlay");
  const img = el("img", "lightbox-img");
  img.src = src;
  img.alt = alt || "";
  overlay.appendChild(img);
  const onKey = (e) => {
    if (e.key === "Escape") close();
  };
  const close = () => {
    overlay.remove();
    document.removeEventListener("keydown", onKey);
  };
  overlay.addEventListener("click", close);
  document.addEventListener("keydown", onKey);
  document.body.appendChild(overlay);
}

function renderStillsPane(raw) {
  const wrap = el("div", "stills-pane");
  const st0 = state.status && state.status.stills;
  const st = st0 && st0.kind !== "reference" ? st0 : null;
  const runningHere = !!(st && st.busy && st.shotId === raw.id);
  const failedHere = !!(st && st.error && st.shotId === raw.id && !st.busy);

  if (runningHere) {
    wrap.appendChild(el("div", "stills-status", "Generating still…"));
  } else if (failedHere) {
    wrap.appendChild(el("div", "stills-status stills-error", `Image failed: ${st.error}`));
  }

  // While a job for this shot is running (or just failed), the live
  // state.status.stills.results wins over the board's own copy, which is
  // only refetched once the job ends.
  const live = (runningHere || failedHere) && st.results ? st.results : null;
  const stills = live || raw.stills;

  if (!stills || !stills.start) {
    if (!runningHere) {
      wrap.appendChild(
        el("div", "empty-state",
           "No image yet — “Create Image” creates a storyboard image of " +
           "this shot's opening frame from the scene prompt.")
      );
    }
    return wrap;
  }

  const grid = el("div", "stills-grid");
  STILL_PHASE_ORDER.forEach((key) => {
    const cell = el("div", "stills-cell");
    const s = stills[key];
    if (s && s.url) {
      const img = el("img", "stills-thumb stills-thumb-clickable");
      img.src = s.url;
      img.alt = `${STILL_PHASE_LABELS[key]} still`;
      img.title = "Click to view full size";
      img.addEventListener("click", () => openLightbox(s.url, img.alt));
      cell.appendChild(img);
    } else if (runningHere && key === st.phase) {
      cell.appendChild(el("div", "stills-thumb stills-pending"));
    } else {
      cell.appendChild(el("div", "stills-thumb stills-missing"));
    }
    cell.appendChild(el("div", "stills-label", STILL_PHASE_LABELS[key]));
    grid.appendChild(cell);
  });
  wrap.appendChild(grid);
  return wrap;
}

/* --- preview ------------------------------------------------------------- */

// Media URLs that failed to load, so a missing clip shows its placeholder at
// once on the next repaint instead of retrying (and flashing) every poll. A
// fresh render gets a new URL (its ?t= stamp changes), so it is tried again.
const missingMedia = new Set();

function stagePlaceholder(stage, icon, text) {
  const ph = el("img", "preview-placeholder");
  ph.src = "assets/shot-placeholder.png";
  ph.alt = "";
  stage.appendChild(ph);
  const e = el("div", "preview-empty");
  e.appendChild(el("span", "big", icon));
  e.appendChild(el("span", null, text));
  stage.appendChild(e);
}

function renderPreview() {
  const host = $("#preview");

  // Rebuilding a <video> reloads the file and restarts playback, and
  // rebuilding an <img> re-decodes it — both read as a flash. When the source
  // has not changed, carry the existing element across instead.
  const prev = host.querySelector(".preview-stage > video, .preview-stage > img");
  const prevSrc = prev ? prev.getAttribute("src") : null;
  const reuse = (want, make) => {
    if (prev && prevSrc === want) return prev;
    return make();
  };

  host.innerHTML = "";
  const raw = selectedShot();
  if (!raw) return;
  const shot = view(raw);

  // Two cards, like the rail and the shot column: the output itself (clip,
  // final video or stills, plus what the render is doing), then its
  // Details / Backend output.
  const outputCard = el("div", "panel output-card");
  const detailCard = el("div", "panel output-card");
  host.append(outputCard, detailCard);

  outputCard.appendChild(cardHeading("Output"));

  // Stills are a second view of the same output card, on equal footing with
  // the rendered clip — not a debug/detail tab, so this toggle lives right
  // at the top rather than down with Details / Backend output.
  const mainTabs = el("div", "tabs");
  mainTabs.classList.add("output-tabs");
  const activeMainTab = state.previewMainTab || "clip";
  [
    { id: "stills", label: "Image" },
    { id: "clip", label: "Scene Clip" },
    { id: "final", label: "Final Video" },
  ].forEach((t) => {
    const b = el("button", "tab");
    b.dataset.tab = t.id;
    b.dataset.on = String(t.id === activeMainTab);
    b.appendChild(el("span", null, t.label));
    b.addEventListener("click", () => {
      state.previewMainTab = t.id;
      renderPreview();
    });
    mainTabs.appendChild(b);
  });
  const mute = el("button", "btn btn-ghost btn-sm output-mute");
  mute.type = "button";
  paintOutputMute(mute);
  mute.addEventListener("click", () => applyOutputMute(!outputMuted()));
  mainTabs.appendChild(mute);
  outputCard.appendChild(mainTabs);

  if (activeMainTab === "stills") {
    outputCard.appendChild(renderStillsPane(raw));
  } else if (activeMainTab === "final") {
    outputCard.appendChild(renderFinalPane());
  } else {
    const stage = el("div", "preview-stage");
    // A native H3 render already contains the cloned character voice.  A
    // clip-dubbed URL can survive from an older recording-mode take (for
    // example when the server is restarted just as a render finishes), and
    // must not replace that native soundtrack in the preview.
    const video = (raw.renderedDialogueSource !== "native" && raw.dubUrl) ||
      (shot.outputs || []).find((u) => hasExt(u, "mp4"));
    const image = (shot.outputs || []).find((u) => hasExt(u, "jpe?g|png|webp"));
    const rendering = shot.status === "running"
      ? `Rendering — ${Math.round(shot.progress)}%${shot.phase ? ` (${shot.phase})` : ""}${etaSuffix(shot)}`
      : "";
    // A clip or image the board points at but that won't load (deleted,
    // moved with the data folder) shows the placeholder, not a broken player.
    const showMissing = () => {
      stage.textContent = "";
      stagePlaceholder(stage, rendering ? "◐" : "▦", rendering || "Scene clip file is missing");
      outputCard.querySelector(".preview-actions")?.remove();
    };
    const media = (url, make) => {
      if (missingMedia.has(url)) return null;
      const node = reuse(url, make);
      // The element is carried across repaints, so watch it only once.
      if (!node.dataset.watched) {
        node.dataset.watched = "1";
        node.addEventListener("error", () => {
          missingMedia.add(url);
          showMissing();
        }, { once: true });
      }
      return node;
    };
    const shown = video
      ? media(video, () => {
          const v = el("video");
          v.src = video;
          v.controls = true;
          v.loop = true;
          v.muted = outputMuted();
          return v;
        })
      : image
      ? media(image, () => {
          const img = el("img");
          img.src = image;
          return img;
        })
      : raw.thumb
      ? media(raw.thumb, () => {
          const img = el("img");
          img.src = raw.thumb;
          return img;
        })
      : undefined;
    if (shown) {
      stage.appendChild(shown);
    } else if (shown === null) {
      stagePlaceholder(stage, rendering ? "◐" : "▦", rendering || "Scene clip file is missing");
    } else {
      stagePlaceholder(stage, rendering ? "◐" : "▦", rendering || "Not rendered yet");
    }
    outputCard.appendChild(stage);

    const kept = ((state.stale || {}).versions || {})[raw.id] || 0;
    if ((video && shown) || kept) {
      const actions = el("div", "preview-actions clip-actions");
      if (video && shown) {
        actions.appendChild(playbackTimecode(shown, "Clip"));
        const preview = el("button", "btn btn-sm", "Preview composite frame");
        preview.onclick = () => previewCompositeFrame(shown, raw);
        actions.appendChild(preview);
      }
      if (kept) {
        const versions = el("button", "btn btn-sm", `Versions (${kept + (video ? 1 : 0)})`);
        versions.type = "button";
        versions.title = "Compare this clip with the ones kept from other render settings";
        versions.addEventListener("click", () => openVersionsDialog(raw.id));
        actions.appendChild(versions);
      }
      if (video && shown) {
        const download = el("a", "btn btn-sm btn-primary clip-download", "Download clip");
        download.href = video;
        download.download = sceneClipDownloadName(raw, video);
        download.title = "Download this scene clip";
        actions.appendChild(download);
      }
      outputCard.appendChild(actions);
    }
  }

  // A plain-language read of what the render is doing, always in view —
  // the technical log below is the detail view for whoever wants it.
  outputCard.appendChild(renderStageTiles(raw, shot));

  staleNotes(raw, shot.status).forEach((n) => outputCard.appendChild(n));

  const diag = diagnostic(raw, shot);
  if (diag) outputCard.appendChild(diag);

  // Details / Backend output share a small tab strip of their own — the raw
  // log is the least-needed-by-default part of this panel, so it is one
  // click away rather than always taking up space under every shot.
  const detailTabs = el("div", "tabs");
  const detailPanes = el("div", "tab-panes");
  const detailTabDefs = [
    { id: "details", label: "Details" },
    { id: "log", label: "Backend output" },
  ];
  let activeDetailTab = state.previewDetailTab || "details";
  const showDetailTab = (id) => {
    activeDetailTab = id;
    state.previewDetailTab = id;
    [...detailTabs.children].forEach((b) => (b.dataset.on = String(b.dataset.tab === id)));
    [...detailPanes.children].forEach((p) => (p.hidden = p.dataset.tab !== id));
  };
  detailTabDefs.forEach((t) => {
    const b = el("button", "tab");
    b.dataset.tab = t.id;
    b.appendChild(el("span", null, t.label));
    b.addEventListener("click", () => showDetailTab(t.id));
    detailTabs.appendChild(b);
  });
  detailCard.append(detailTabs, detailPanes);

  const detailsPane = el("div", "tab-pane");
  detailsPane.dataset.tab = "details";
  const stats = el("dl", "stat-grid");
  // Details for the Final Video tab describes the whole cut, not one shot.
  const finalStatRows = () => {
    const f = state.board.finalVideo;
    const est = estimatedFinalStats();
    const rows = [
      ["Shots in cut", String(est.clips)],
      ["Estimated length", est.clips ? dur(est.seconds) : "—"],
      ["Estimated frames", est.clips ? `${est.frames} @ 24fps` : "—"],
    ];
    if (f && f.url) {
      rows.push(
        ["Assembled length", dur(f.seconds)],
        ["Assembled frames", `${Math.round((f.seconds || 0) * 24)} @ 24fps`],
        ["File", f.url.split("/").pop()],
      );
    }
    return rows;
  };
  (activeMainTab === "final" ? finalStatRows() : [
    ["Status", STATUS_LABELS[shot.status] || shot.status],
    ["Model", modelCap(raw.renderedWith?.model || h3Transformer(raw))?.label || effectiveShotModel(raw)],
    ["Runtime", dur(shot.runtimeSeconds)],
    ["Rendered", raw.renderedAs === "draft" ? "draft (" + clipRenderSpec(raw).res + ")"
                 : raw.renderedAs === "final" ? "final" : "—"],
    ["Outputs", (shot.outputs || []).length
      ? (shot.outputs || []).map((u) => u.split("/").pop()).join(", ")
      : "—"],
  ]).forEach(([k, v]) => {
    stats.appendChild(el("dt", null, k));
    stats.appendChild(el("dd", null, v));
  });
  // Already inside the Details card, so no second panel border around it.
  const sp = el("div", "details-stats");
  sp.append(stats, systemLoadGrid());
  detailsPane.appendChild(sp);
  detailsPane.appendChild(forumSummaryBox(activeMainTab === "final" ? null : raw));

  const logPane = el("div", "tab-pane");
  logPane.dataset.tab = "log";
  const lbl = cardHeading("Backend output", "newest first; stills, the render, and any spoken line");
  logPane.appendChild(lbl);

  /* One window, two producers. They go into separate containers inside it so
     each can be filled independently — the render log arrives live or as a
     fetch of run.log, the speech log the same way — while the order on screen
     stays fixed and the render poll's append (which counts lines) only ever
     touches its own. */
  const box = el("div", "log");
  const stillsPart = el("div", "log-part");
  stillsPart.dataset.part = "stills";
  const renderPart = el("div", "log-part");
  renderPart.dataset.part = "render";
  const speechPart = el("div", "log-part");
  speechPart.dataset.part = "speech";
  box.append(stillsPart, renderPart, speechPart);

  // "Create Stills" runs outside the normal render queue, so its log lives
  // on state.status.stills rather than on this shot's own run — shown here,
  // not just as a phase label in the Image tab, so the same vpipe detail
  // is one click away for a still as it is for a full render.
  const st = state.status && state.status.stills;
  if (st && st.shotId === raw.id && st.log && st.log.length) {
    stillsPart.appendChild(logLine("# stills preview"));
    st.log.slice(-LOG_WINDOW).reverse().forEach((e) => stillsPart.appendChild(logLine(e)));
    stillsPart.dataset.count = String(st.log.length);
  }

  const speech = state.speechLog[raw.id];
  const haveSpeech = !!(speech || raw.speechLogUrl);

  const lines = shot.log;
  if (!lines || !lines.length) {
    // No live log — the batch may have finished in an earlier server session,
    // so fall back to the run.log written next to the outputs.
    if (raw.logUrl) {
      renderPart.appendChild(el("span", "log-empty", "loading saved log…"));
      fetch(raw.logUrl)
        .then((r) => (r.ok ? r.text() : Promise.reject()))
        .then((text) => {
          renderPart.innerHTML = "";
          text.trimEnd().split("\n").slice(-LOG_WINDOW).reverse()
            .forEach((t) => renderPart.appendChild(logLine(t)));
          box.scrollTop = 0;
        })
        .catch(() => {
          renderPart.innerHTML = "";
          renderPart.appendChild(el("span", "log-empty", "No saved log for this run."));
        });
    } else if (!haveSpeech) {
      renderPart.appendChild(el("span", "log-empty", "No run yet."));
    } else {
      // Speech but no render: say so quietly rather than "No run yet." above
      // output that plainly exists.
      renderPart.appendChild(logLine("# not rendered yet"));
    }
  } else {
    lines.slice(-LOG_WINDOW).reverse().forEach((e) => renderPart.appendChild(logLine(e)));
    // paintLog appends from here rather than rebuilding, so it needs to know
    // how much of the log is already on screen.
    renderPart.dataset.count = String(lines.length);
  }

  if (haveSpeech) {
    if (speech) {
      // A session run has no saved header, so it gets one: which process this
      // came from should be readable without inferring it from content.
      speechPart.appendChild(logLine("# spoken line"));
      speech.slice(-LOG_WINDOW).reverse().forEach((t) => speechPart.appendChild(logLine(t)));
    } else {
      speechPart.appendChild(el("span", "log-empty", "loading speech log…"));
      fetch(raw.speechLogUrl)
        .then((r) => (r.ok ? r.text() : Promise.reject()))
        .then((text) => {
          speechPart.innerHTML = "";
          text.trimEnd().split("\n").slice(-LOG_WINDOW).reverse()
            .forEach((t) => speechPart.appendChild(logLine(t)));
          box.scrollTop = 0;
        })
        .catch(() => {
          speechPart.innerHTML = "";
          speechPart.appendChild(el("span", "log-empty", "No saved speech log."));
        });
    }
  }

  logPane.appendChild(box);
  detailPanes.append(detailsPane, logPane);
  showDetailTab(activeDetailTab);
  box.scrollTop = 0;
}

/* What a clip was (or will be) rendered at. A rendered clip reports what it
   actually rendered as — a draft take is draft-sized whatever the
   project says now; an unrendered one follows the current draft toggle, the
   same way the shot card's subtitle does. */
function clipRenderSpec(raw) {
  const cap = modelCap(raw.renderedWith?.model || h3Transformer(raw));
  const d = state.board.defaults || {};
  const draft = raw.renderedAs ? raw.renderedAs === "draft" : !!d.draft;
  const [w, h] = projectResolution().split("x").map(Number);
  const made = raw.renderedAs && raw.renderedWith;
  const [rw, rh] = made?.width && made.height ? [made.width, made.height]
    : draft ? previewGeometry(raw, w, h, cap) : [w, h];
  // A rendered clip reports the engine and step count that actually ran
  // (recorded by the orchestrator); the current label and the shot's own
  // steps describe the next render, which may differ.
  const done = raw.renderedWith;
  const ENGINE_NAMES = { h3c: "h3.c, BF16", vpipe: "vpipe, 8-bit" };
  let model = (cap || {}).label || effectiveShotModel(raw);
  if (done && done.engine && cap && cap.kind === "video") {
    const base = model.split("—")[0].replace(/\s*\(h3\.c\)/, "").trim();
    model = `${base} · ${ENGINE_NAMES[done.engine] || done.engine}` +
      (done.turbo ? " · Turbo LoRA" : "");
  }
  return {
    model,
    still: !!cap && cap.kind === "image",
    res: `${rw}×${rh}`,
    mode: draft ? (d.sketch && !raw.renderedAs ? "sketch" : "draft") : "",
    steps: done?.steps || (turboDraft(raw) ? turboDraftSteps() : sceneSteps(raw)),
  };
}

/* Plain text for pasting into a forum post: the machine, then the numbers
   people compare renders by — for one clip, or (shot = null) for the whole
   cut. */
function forumSummaryText(shot) {
  const saved = state.board.finalVideo?.sharingSummary;
  if (!shot && saved) return saved;
  const hw = (state.info && state.info.hardware) || {};
  const hwLine = [
    hw.chip,
    hw.gpuCores ? `${hw.gpuCores}-core GPU` : "",
    hw.cpuCores ? `${hw.cpuCores}-core CPU` : "",
    hw.memoryGB ? `${hw.memoryGB} GB RAM` : "",
    hw.osVersion ? `macOS ${hw.osVersion}` : "",
  ].filter(Boolean).join(" · ") || hw.summary || "unknown";
  const lines = [`Storyboard: ${state.board.name || state.slug || "Untitled"}`, `Hardware: ${hwLine}`];

  if (shot) {
    const spec = clipRenderSpec(shot);
    lines.push(
      `Clip: ${shotIndex(shot.id) + 1}. ${shot.title || "Untitled"}`,
      `Model: ${spec.model}`,
      `Resolution: ${spec.res}${spec.mode ? ` (${spec.mode})` : ""}`,
      spec.still ? "Frames: still image" : `Frames: ${shot.frames} @ 24fps`,
      ...(spec.still ? [] : [`Duration: ${fmtDur(shot.frames)}`]),
      `Diffusion steps: ${spec.steps}`,
      `Render time: ${shot.runtimeSeconds ? dur(shot.runtimeSeconds) : "not rendered"}`,
    );
    return lines.join("\n");
  }

  // Whole video: one value where every clip agrees, the set where they don't.
  const uniq = (xs) => [...new Set(xs)].join(" / ");
  const specs = shots().map(clipRenderSpec);
  const videoSpecs = specs.filter((s) => !s.still);
  const f = state.board.finalVideo;
  const est = estimatedFinalStats();
  const seconds = f && f.url ? f.seconds || 0 : est.seconds;
  const renderSecs = shots().reduce((a, raw) => a + (raw.runtimeSeconds || 0), 0);
  const unrendered = shots().filter((raw) => !raw.runtimeSeconds).length;
  lines.push(
    `Model: ${uniq(specs.map((s) => s.model)) || "—"}`,
    `Resolution: ${uniq(videoSpecs.map((s) => s.res + (s.mode ? ` (${s.mode})` : ""))) || projectResolution()}`,
    `Clips: ${est.clips}`,
    `Frames: ${Math.round(seconds * 24)} @ 24fps`,
    `Duration: ${seconds.toFixed(1)}s${seconds >= 60 ? ` (${dur(seconds)})` : ""}${f && f.url ? "" : " (estimated)"}`,
    `Diffusion steps per clip: ${uniq(videoSpecs.map((s) => s.steps)) || "—"}`,
    `Total render time: ${renderSecs ? dur(renderSecs) : "not rendered"}` +
      (renderSecs && unrendered ? ` (${unrendered} clip${unrendered === 1 ? "" : "s"} not rendered)` : ""),
  );
  return lines.join("\n");
}

/* ==========================================================================
   Troubleshooting — seed comparison
   ========================================================================== */

/* --- the Troubleshooting dialog ------------------------------------------ */

function troubleshootButton(raw) {
  const b = el("button", "btn btn-sm", "🔧 Troubleshoot");
  b.type = "button";
  // Comparing takes is reading, not editing, so it stays usable on a locked shot.
  b.dataset.lockExempt = "";
  b.title = "Is the problem the prompt, or just this seed? Render the shot at other seeds and compare.";
  b.addEventListener("click", () => openTroubleshooting(raw.id));
  return b;
}

function openTroubleshooting(shotId) {
  state.troubleShotId = shotId;
  paintTroubleshooting();
}

function closeTroubleshooting() {
  state.troubleShotId = null;
  $("#troubleDialog").hidden = true;
}

/* Rebuilt on every editor repaint while open, so takes arriving and the sweep's
   progress show without closing and reopening it. */
function paintTroubleshooting() {
  const dlg = $("#troubleDialog");
  const raw = state.troubleShotId ? shotById(state.troubleShotId) : null;
  if (!raw) {
    if (!dlg.hidden) closeTroubleshooting();
    return;
  }
  const n = shotIndex(raw.id) + 1;
  $("#troubleSub").textContent = `— shot ${n}${raw.title ? ` · ${raw.title}` : ""}: is the problem the prompt, or just this seed?`;
  $("#troubleBody").replaceChildren(troubleshootingPanel(raw));
  dlg.hidden = false;
}

/* The seed sweep running now, if it is this shot's: {seeds, runs: [[seed, run]]}. */
function seedSweepFor(shotId) {
  const st = state.status;
  const sw = st && st.seedSweep;
  if (!sw || sw.shotId !== shotId || sw.slug !== state.slug || st.operation !== "seeds") return null;
  const runs = sw.seeds.map((n) => [n, (st.runs || {})[`${shotId}:seed:${n}`] || { status: "queued" }]);
  return { seeds: sw.seeds, runs, busy: !!st.busy };
}

function seedTakesCached(shotId) {
  const cache = (state.seedTakes = state.seedTakes || {});
  if (!(shotId in cache)) {
    cache[shotId] = null;   // in flight
    API.seedTakes(state.slug, shotId)
      .then((r) => { cache[shotId] = r.takes || []; renderEditor(); })
      .catch(() => { cache[shotId] = []; });
  }
  return cache[shotId] || [];
}

async function reloadSeedTakes(shotId) {
  const r = await API.seedTakes(state.slug, shotId);
  (state.seedTakes = state.seedTakes || {})[shotId] = r.takes || [];
  return state.seedTakes[shotId];
}

/* The seed-comparison controls. Shown in the Troubleshooting dialog, opened by the
   button beside the shot prompt's Rewrite — not a panel at the foot of the editor. */
function troubleshootingPanel(raw) {
  const panel = el("div", "panel");

  const takes = seedTakesCached(raw.id);
  const sweep = seedSweepFor(raw.id);
  const busy = !!(state.status && state.status.busy);
  const stillsBusy = !!(state.status && state.status.stills && state.status.stills.busy);
  const count = state.seedCount || 4;

  const row = el("div", "seed-row");
  const pick = select([2, 3, 4, 6, 8].map((n) => [String(n), `${n} seeds`]), String(count), (v) => {
    state.seedCount = Number(v);
    go.textContent = `Render ${v} seeds`;
  });
  const go = el("button", "btn btn-sm", `Render ${count} seeds`);
  go.disabled = busy || stillsBusy || !state.info.backend.healthy || !!raw.locked;
  go.addEventListener("click", () => startSeedSweep(raw));
  row.append(pick, go);
  if (takes.length || sweep) {
    const view = el("button", "btn btn-sm btn-primary",
      `Compare takes${takes.length ? ` (${takes.length})` : ""}`);
    view.addEventListener("click", () => openSeedDialog(raw.id));
    row.appendChild(view);
  }

  const mins = raw.runtimeSeconds ? Math.round(raw.runtimeSeconds / 60) : 0;
  panel.appendChild(field("Compare seeds", row,
    null,
    `Renders this shot again at other seeds, changing nothing else (its own seed is ${raw.seed || 0}). ` +
    `If most takes show the problem, fix the prompt; if only some do, pick a good take. ` +
    (mins ? `Each take takes about as long as a normal render (~${mins} min). ` : "") +
    `Takes are kept beside the shot — its own clip is not touched until you pick one.`));

  if (sweep) {
    const i = sweep.runs.findIndex(([, r]) => r.status === "running");
    const done = sweep.runs.filter(([, r]) => !["queued", "running"].includes(r.status)).length;
    const line = el("div", "field-note seed-progress");
    line.dataset.shot = raw.id;
    line.textContent = seedProgressText(sweep, i, done);
    panel.appendChild(line);
  }
  return panel;
}

function seedProgressText(sweep, i, done) {
  if (!sweep.busy) return `Seed comparison finished — ${done} of ${sweep.seeds.length} takes.`;
  if (i < 0) return `Seed comparison starting — ${sweep.seeds.length} takes queued.`;
  const [n, r] = sweep.runs[i];
  return `Rendering seed ${n} (${i + 1} of ${sweep.seeds.length}) — ${Math.round(r.progress || 0)}%` +
    (r.phase ? ` · ${r.phase}` : "");
}

async function startSeedSweep(raw) {
  const issue = dialogueReadiness(raw);
  try {
    if (issue && issue.blocking !== false) {
      if (!canAutoPrepareDialogue(raw)) {
        showRenderDialogueBlocker([{ raw, issue }]);
        return;
      }
      await prepareDialogueRecordings([{ raw, issue }]);
    }
    snapshotRenderedPrompts([raw]);
    await saveNow();
    state.status = await API.renderSeeds(state.slug, raw.id, state.seedCount || 4, state.board);
    state.seedSweepWatch = raw.id;
    startPolling();
    render();
    openSeedDialog(raw.id);
  } catch (err) {
    toast(err.message, "error");
  }
}

async function openSeedDialog(shotId) {
  state.seedDialogShot = shotId;
  $("#seedDialog").hidden = false;
  try { await reloadSeedTakes(shotId); } catch (err) { toast(err.message, "error"); }
  paintSeedDialog(true);
}

function closeSeedDialog() {
  $("#seedDialog").hidden = true;
  $("#seedGrid").querySelectorAll("video").forEach((v) => v.pause());
  state.seedDialogShot = null;
}

/* One clip in a comparison grid (seed takes, scene versions), and its player. */
function takeTile(title, status) {
  const t = el("div", "seed-tile");
  const head = el("div", "seed-tile-head");
  head.appendChild(el("span", null, title));
  if (status) {
    const chip = el("span", "chip", STATUS_LABELS[status] || status);
    chip.dataset.status = status;
    head.appendChild(chip);
  }
  t.appendChild(head);
  return t;
}

function takePlayer(grid, t, url, poster) {
  const v = el("video");
  v.src = url;
  if (poster) v.poster = poster;
  v.controls = true;
  v.loop = true;
  v.muted = true;
  v.playsInline = true;
  v.preload = "metadata";
  t.appendChild(v);
  const listen = el("button", "btn btn-sm btn-ghost", "🔈 Listen");
  listen.title = "Hear this take; every other take is muted";
  listen.addEventListener("click", () => {
    grid.querySelectorAll(".seed-tile").forEach((other) => {
      const ov = other.querySelector("video");
      const on = other === t && (ov.muted || other.dataset.listening !== "true");
      if (ov) ov.muted = !on;
      other.dataset.listening = String(on);
    });
    if (!v.muted && v.paused) v.play().catch(() => {});
  });
  return listen;
}

/* Rebuild the grid when the set of takes or a take's status moved; otherwise
   only the progress text changes, so a playing video is left alone. */
function paintSeedDialog(force) {
  const shotId = state.seedDialogShot;
  if (!shotId || $("#seedDialog").hidden) return;
  const raw = shotById(shotId);
  if (!raw) return closeSeedDialog();
  const takes = (state.seedTakes || {})[shotId] || [];
  const sweep = seedSweepFor(shotId);
  const pending = sweep
    ? sweep.runs.filter(([n, r]) => ["queued", "running"].includes(r.status) ||
        !takes.some((t) => t.seed === n) && sweep.busy)
    : [];
  const sig = JSON.stringify([raw.seed, (raw.outputs || []).join("|"),
    takes.map((t) => [t.seed, t.status, t.clipUrl, t.current]), pending.map(([n, r]) => [n, r.status])]);
  const grid = $("#seedGrid");
  const idx = shots().indexOf(raw);
  $("#seedDialogTitle").textContent = `Seed comparison — Shot ${idx + 1}${raw.title ? `: ${raw.title}` : ""}`;
  $("#seedDelete").disabled = !takes.length || !!(sweep && sweep.busy);
  const stopBtn = $("#seedStop");
  const stopping = !!(state.status && state.status.cancelRequested);
  stopBtn.hidden = !(sweep && sweep.busy);
  stopBtn.disabled = stopping;
  stopBtn.textContent = stopping ? "Stopping…" : "■ Stop rendering";
  if (!force && grid.dataset.sig === sig) {
    pending.forEach(([n, r]) => {
      const p = grid.querySelector(`[data-pending-seed="${n}"]`);
      if (p) p.textContent = r.status === "running"
        ? `Rendering — ${Math.round(r.progress || 0)}%${r.phase ? ` · ${r.phase}` : ""}`
        : "Queued";
    });
    return;
  }
  grid.dataset.sig = sig;
  grid.querySelectorAll("video").forEach((v) => v.pause());
  grid.textContent = "";
  const busy = !!(state.status && state.status.busy);

  const tile = takeTile;
  const player = (t, url, poster) => takePlayer(grid, t, url, poster);

  const currentVideo = (raw.renderedDialogueSource !== "native" && raw.dubUrl) ||
    (raw.outputs || []).find((u) => hasExt(u, "mp4"));
  if (currentVideo) {
    const t = tile(`Current clip · seed ${raw.seed || 0}`, raw.status);
    const actions = el("div", "seed-tile-actions");
    actions.appendChild(player(t, currentVideo, raw.thumb));
    actions.appendChild(el("span", "field-note", "the shot's own clip"));
    t.appendChild(actions);
    grid.appendChild(t);
  }

  takes.forEach((take) => {
    const t = tile(`Seed ${take.seed}`, take.status);
    if (take.clipUrl) {
      const actions = el("div", "seed-tile-actions");
      actions.appendChild(player(t, take.clipUrl, take.thumbUrl));
      const use = el("button", "btn btn-sm btn-primary", "Use this take");
      use.disabled = busy || !["done", "review"].includes(take.status);
      use.title = "Make this the shot's clip and seed — no re-render";
      use.addEventListener("click", () => adoptSeedTake(raw.id, take.seed, use));
      actions.appendChild(use);
      if (take.logUrl) {
        const log = el("a", "btn btn-sm btn-ghost", "Log");
        log.href = take.logUrl;
        log.target = "_blank";
        actions.appendChild(log);
      }
      t.appendChild(actions);
    } else {
      const ph = el("div", "seed-placeholder", take.reason || "No clip");
      t.appendChild(ph);
    }
    if (!take.current) {
      t.appendChild(el("div", "seed-tile-note",
        "⚠ Rendered from older settings — the prompt or references have changed since."));
    }
    if (take.renderedAs === "draft") {
      t.appendChild(el("div", "seed-tile-note", "Draft render — a draft's seed does not carry over to a final render."));
    }
    grid.appendChild(t);
  });

  pending.forEach(([n, r]) => {
    const t = tile(`Seed ${n}`, r.status);
    const ph = el("div", "seed-placeholder", r.status === "running"
      ? `Rendering — ${Math.round(r.progress || 0)}%` : "Queued");
    ph.dataset.pendingSeed = String(n);
    t.appendChild(ph);
    grid.appendChild(t);
  });

  if (!grid.children.length) {
    grid.appendChild(el("div", "field-note", "No takes yet — use Render seeds in Troubleshoot (beside Rewrite)."));
  }
}

async function adoptSeedTake(shotId, seed, button) {
  button.disabled = true;
  try {
    await saveNow();
    const res = await API.adoptSeedTake(state.slug, shotId, seed);
    takeStale(res);
    state.board = res.board;
    toast(`Seed ${seed} is now this shot's clip. Shots that continue from it will need re-rendering.`, "info");
    render();
    paintSeedDialog(true);
  } catch (err) {
    button.disabled = false;
    toast(err.message, "error");
  }
}

async function deleteSeedTakes() {
  const shotId = state.seedDialogShot;
  if (!shotId) return;
  if (!window.confirm("Delete this shot's seed takes? The shot's own clip is kept.")) return;
  try {
    await API.deleteSeedTakes(state.slug, shotId);
    await reloadSeedTakes(shotId);
    paintSeedDialog(true);
    renderEditor();
  } catch (err) {
    toast(err.message, "error");
  }
}

/* --- scene versions ------------------------------------------------------ */

/* Scenes the server gave another clip, as part of a save or "Use this version".
   The page keeps its own board object, so only those fields are taken. */
function takeSwitched(switched) {
  const ids = Object.keys(switched || {}).filter((id) => shotById(id));
  ids.forEach((id) => {
    Object.assign(shotById(id), switched[id]);
    // The last batch's result no longer describes this scene's clip.
    if (state.status && state.status.runs && !state.status.busy) delete state.status.runs[id];
  });
  return ids;
}

const versionSize = (made, options) =>
  (made && made.width ? `${made.width}×${made.height}` : String((options || {}).resolution || "").replace("x", "×"));

function clipVersionLabel(made, options, renderedAs) {
  const o = options || {};
  const steps = made?.steps || o.steps;
  const model = made?.model || o.model;
  return [model && modelLabel(model), versionSize(made, o), steps ? `${steps} steps` : "", made && made.turbo ? "Turbo" : "", renderedAs === "draft" ? (o.sketch ? "sketch" : "draft") : "",
    o.seed != null ? `seed ${o.seed}` : ""].filter(Boolean).join(" · ") || "Earlier clip";
}

function switchedNote(ids) {
  if (ids.length === 1) {
    const raw = shotById(ids[0]);
    return raw.outputs?.length
      ? `Restored scene ${shotIndex(raw.id) + 1} (${clipVersionLabel(raw.renderedWith, raw.renderedOptions, raw.renderedAs)}).`
      : `Previous clip saved in Versions. Scene ${shotIndex(raw.id) + 1} has no render for this model yet.`;
  }
  return `Updated clip selection for ${ids.length} scenes.`;
}

async function openVersionsDialog(shotId) {
  state.versionsShot = shotId;
  $("#versionsGrid").textContent = "";
  $("#versionsDialog").hidden = false;
  await paintVersionsDialog();
}

function closeVersionsDialog() {
  $("#versionsDialog").hidden = true;
  $("#versionsGrid").querySelectorAll("video").forEach((v) => v.pause());
  state.versionsShot = null;
}

async function paintVersionsDialog() {
  const shotId = state.versionsShot;
  const raw = shotById(shotId);
  if (!raw) return closeVersionsDialog();
  let res;
  try {
    res = await API.sceneVersions(state.slug, shotId);
  } catch (err) {
    closeVersionsDialog();
    return toast(err.message, "error");
  }
  if (state.versionsShot !== shotId) return;
  const grid = $("#versionsGrid");
  grid.querySelectorAll("video").forEach((v) => v.pause());
  grid.textContent = "";
  $("#versionsTitle").textContent = `Versions — Scene ${shotIndex(shotId) + 1}${raw.title ? `: ${raw.title}` : ""}`;
  const busy = !!(state.status && state.status.busy);

  const now = (raw.renderedDialogueSource !== "native" && raw.dubUrl) || (raw.outputs || []).find((u) => hasExt(u, "mp4"));
  if (now) {
    const t = takeTile(clipVersionLabel(raw.renderedWith, res.current, raw.renderedAs), raw.status);
    const actions = el("div", "seed-tile-actions");
    actions.append(takePlayer(grid, t, now, raw.thumb), el("span", "field-note", "in use now"));
    t.appendChild(actions);
    grid.appendChild(t);
  }
  res.versions.forEach((v) => {
    const t = takeTile(clipVersionLabel(v.renderedWith, v.options, v.renderedAs), v.status);
    const actions = el("div", "seed-tile-actions");
    if (v.clipUrl) actions.appendChild(takePlayer(grid, t, v.clipUrl, v.thumbUrl));
    else t.appendChild(el("div", "seed-placeholder", "The clip file is missing"));
    const needs = [
      v.needs.model ? modelLabel(v.needs.model) : "",
      v.needs.resolution ? `frame size ${v.needs.resolution.replace("x", "×")}` : "",
      v.needs.draft != null ? `draft mode ${v.needs.draft ? "on" : "off"}` : "",
      v.needs.halfTurbo != null && v.needs.draft !== false ? `Rough draft quality ${v.needs.halfTurbo ? "on" : "off"}` : "",
      v.needs.detailedDraft != null && v.needs.draft !== false ? `Detailed draft quality ${v.needs.detailedDraft ? "on" : "off"}` : "",
      v.needs.sketch != null && v.needs.draft == null ? `sketch ${v.needs.sketch ? "on" : "off"}` : "",
    ].filter(Boolean).join(" and ");
    const why = !v.sameContent ? "From before this scene's prompt, cast, references or length changed. Undo that change to use it."
      : needs ? `To use it, set the project back to ${needs}.`
      : v.otherStartFrame ? "Starts from another last frame of the scene it is linked to. It comes back when that scene's clip does."
      : raw.locked ? "This scene is locked." : "";
    if (!why) {
      const use = el("button", "btn btn-sm btn-primary", "Use this version");
      use.disabled = busy || !v.clipUrl;
      use.title = busy ? "Wait for the render to finish" : "Make this the scene's clip, with its steps and seed. Nothing is rendered.";
      use.addEventListener("click", () => useSceneVersion(shotId, v.key, use));
      actions.appendChild(use);
    }
    const del = el("button", "btn btn-sm btn-ghost", `Delete (${Math.max(1, Math.round(v.bytes / 1e6))} MB)`);
    del.disabled = busy;
    del.addEventListener("click", () => deleteSceneVersion(shotId, v.key, del));
    actions.appendChild(del);
    t.appendChild(actions);
    if (why) t.appendChild(el("div", "seed-tile-note", why));
    grid.appendChild(t);
  });
  if (!res.versions.length) {
    grid.appendChild(el("div", "field-note", "Earlier clips appear here when you switch models or render with different settings."));
  }
}

async function useSceneVersion(shotId, key, button) {
  button.disabled = true;
  try {
    await Promise.allSettled([...state.pendingSaves]);
    await saveNow();
    const res = await API.useSceneVersion(state.slug, shotId, key);
    takeStale(res);
    takeSwitched(res.switched);
    render();
    await paintVersionsDialog();
  } catch (err) {
    button.disabled = false;
    toast(err.message, "error");
  }
}

async function deleteSceneVersion(shotId, key, button) {
  if (!window.confirm("Delete this version? Getting it back would take another render.")) return;
  button.disabled = true;
  try {
    await API.deleteSceneVersion(state.slug, shotId, key);
    const left = (state.stale.versions || {})[shotId] - 1;
    if (state.stale.versions) state.stale.versions[shotId] = left;
    renderPreview();
    await paintVersionsDialog();
  } catch (err) {
    button.disabled = false;
    toast(err.message, "error");
  }
}

function forumSummaryBox(shot) {
  const wrap = el("div", "forum-summary");
  const head = el("div", "forum-summary-head");
  head.appendChild(el("span", null, shot ? "Clip summary for sharing" : "Video summary for sharing"));
  const copy = el("button", "btn btn-sm btn-ghost", "Copy");
  head.appendChild(copy);
  const text = forumSummaryText(shot);
  const box = el("textarea");
  box.readOnly = true;
  box.value = text;
  box.rows = Math.min(12, text.split("\n").length);
  box.addEventListener("focus", () => box.select());
  copy.addEventListener("click", async () => {
    try {
      await navigator.clipboard.writeText(box.value);
      copy.textContent = "Copied";
    } catch {
      box.select();  // clipboard API blocked (plain http on a LAN address) — leave it selected for ⌘C
      copy.textContent = "Press ⌘C";
    }
    window.setTimeout(() => { copy.textContent = "Copy"; }, 1600);
  });
  wrap.append(head, box);
  return wrap;
}

/* Two shapes reach here: live lines arrive as {level, text} from the
   orchestrator, saved run.log lines as raw strings with a bracketed level. */
function logLine(entry) {
  let level = "INFO";
  let text = "";
  let time = "";
  if (entry && typeof entry === "object") {
    level = entry.level || "INFO";
    text = entry.text || "";
    time = entry.time || "";
  } else {
    const raw = String(entry);
    // A saved log's "# ..." header is metadata, not a log line at INFO; it was
    // being stamped [INFO] and reading as though the engine had said it.
    if (raw.startsWith("#")) {
      const line = el("div", "log-line");
      line.dataset.lvl = "META";
      line.appendChild(el("span", null, raw.replace(/^#\s*/, "")));
      return line;
    }
    // A saved run.log line: "HH:MM:SS [LEVEL] text" (older logs have no time).
    const m = raw.match(/^(?:(\d{2}:\d{2}:\d{2}) )?\[([A-Z]+)\]\s*(.*)$/);
    time = m && m[1] ? m[1] : "";
    level = m ? m[2] : "INFO";
    text = m ? m[3] : raw;
  }
  const line = el("div", "log-line");
  line.dataset.lvl = level;
  if (time) line.appendChild(el("span", "log-time", `${time} `));
  line.appendChild(el("span", "lvl", `[${level}] `));
  line.appendChild(el("span", null, text));
  return line;
}

/* The two ways a finished clip can be wrong without being broken: it is not a
   render of what the board says now, or the line someone speaks in it never
   got mixed in. Built here rather than inline so the save path can put them
   on screen without rebuilding the pane and taking the caret with it. */
function staleNotes(raw, status) {
  const out = [];

  const why = staleWhy(raw.id);
  if (why && status !== "running") {
    // The shot-strip's CHANGED tag already says this clip is out of date —
    // no need to say it again here. What the tag can't do is let the user
    // dismiss it, so that action (only) still lives in this panel.
    const note = el("div", "stale-note stale-note-compact");
    note.dataset.note = "stale";
    note.title = why;
    // The judgement is sometimes the user's: a board that predates change
    // tracking cannot be *shown* to match, but they may know that it does,
    // and half an hour of GPU time to prove it is a poor trade. That is an
    // assertion, so it is theirs to make rather than ours to infer.
    const keep = el("button", "btn btn-sm btn-ghost", "Keep this take");
    keep.title =
      `${why}. Keeping it records this clip as a render of what the board ` +
      "says now, without re-rendering it — use it when you know the clip " +
      "is still current.";
    keep.addEventListener("click", async () => {
      keep.disabled = true;
      try {
        const r = await API.accept(state.slug, raw.id);
        takeStale(r);
        const live = shotById(raw.id);
        if (live) live.renderFingerprint = r.renderFingerprint;
        render();
      } catch (err) {
        toast(err.message, "error");
        keep.disabled = false;
      }
    });
    note.appendChild(keep);
    out.push(note);
  }

  const dWhy = dialogueWhy(raw.id);
  if (dWhy) {
    const note = el("div", "stale-note");
    note.dataset.note = "dialogue";
    note.append(
      el("strong", null, "The spoken line is not on this clip. "),
      el("span", null, `It was ${dWhy}.`)
    );
    out.push(note);
  }
  return out;
}

/* Staleness moves on every save — you rewrite a prompt and the clip you have
   stops matching it — and a save lands 700ms after you stop typing, while the
   caret is still in the box. So the marks are painted in place rather than by
   rebuilding: a full render() here would destroy the field being edited. */
function paintStale() {
  if (!state.board) return;
  shots().forEach((raw) => {
    const status = view(raw).status;
    const why = status === "running" ? "" : staleWhy(raw.id);

    const thumb = document.querySelector(`.shot-card[data-id="${raw.id}"] .shot-thumb`);
    if (thumb) {
      const have = thumb.querySelector(".stale-badge");
      if (why && !have) {
        const b = el("span", "stale-badge", "CHANGED");
        b.title = why;
        thumb.appendChild(b);
      } else if (why && have) {
        have.title = why;
      } else if (!why && have) {
        have.remove();
      }
    }
  });

  const host = $("#preview");
  const stage = host.querySelector(".preview-stage");
  const raw = selectedShot();
  host.querySelectorAll(".stale-note").forEach((n) => n.remove());
  if (raw && stage) {
    const notes = staleNotes(raw, view(raw).status);
    let after = host.querySelector(".preview-actions") || stage;
    notes.forEach((n) => {
      after.after(n);
      after = n;
    });
  }

  const finalPane = document.querySelector("#preview .final-video-content");
  if (finalPane) renderFinal(finalPane);
  paintMeta();
  paintRenderHint();
}

function diagnosticGuidance(reason) {
  const text = (reason || "").toLowerCase();
  if (text.includes("separate recording") || text.includes("dialogue take exists") ||
      text.includes("dialogue-window recording")) {
    return "This line is using the separate-recording path. Choose a healthy Speech engine, press Generate in the Dialogue panel, preview the take, and then render again.";
  }
  if (text.includes("recording is out of date")) {
    return "The dialogue text or voice direction changed after the last take. Press Generate in the Dialogue panel to replace it, then render again.";
  }
  if (text.includes("requires minimax h3 ref2va") || text.includes("generates silent video")) {
    return "H3-native speech needs the project's video engine to be Automatic (MiniMax H3), not an explicit engine that generates silent video. Otherwise choose the separate-recording path.";
  }
  return "Check the details above, correct the shot settings, and re-run this shot.";
}

function diagnostic(raw, shot) {
  if (!["failed", "blocked", "review", "interrupted"].includes(shot.status)) {
    return null;
  }
  const d = el("div", "diag");
  d.dataset.kind = shot.status;
  const titles = {
    failed: "Run failed",
    blocked: "Blocked by dependency",
    review: "Flagged for review",
    interrupted: "Interrupted",
  };
  const head = el("div", "diag-head");
  head.append(chip(shot.status), el("span", null, titles[shot.status]));
  d.appendChild(head);

  // A non-blocking issue (e.g. "no cast speaker assigned" — H3 will just
  // improvise a voice) is informational, not why this shot actually failed
  // or is blocked; only a genuine blocker should override the backend's own
  // reason here.
  const setupIssue = dialogueReadiness(raw);
  const blockingIssue = setupIssue && setupIssue.blocking !== false ? setupIssue : null;
  const reason =
    shot.reason || (shot.validation && shot.validation.reason) ||
    (blockingIssue ? `${blockingIssue.title}. ${blockingIssue.body}` : "");
  if (reason) d.appendChild(el("div", "diag-body", reason));
  if (shot.status === "failed" || shot.status === "blocked") {
    const next = el("div", "diag-next");
    next.appendChild(el("strong", null, "Next step: "));
    next.appendChild(el("span", null, blockingIssue ? blockingIssue.action : diagnosticGuidance(reason)));
    d.appendChild(next);
  }

  const checks = shot.validation && shot.validation.checks;
  if (checks && checks.length) {
    const ul = el("ul", "diag-checks");
    checks.forEach((c) => {
      const li = el("li");
      const m = el("span", "mark", c.passed === true ? "✓" : c.passed === false ? "✕" : "–");
      m.dataset.pass = String(c.passed);
      li.append(m, el("span", null, `${c.name}${c.detail ? " — " + c.detail : ""}`));
      ul.appendChild(li);
    });
    d.appendChild(ul);
  }

  const actions = el("div", "diag-actions");
  const busy = !!(state.status && state.status.busy);
  const again = el("button", "btn btn-sm", "Re-run this shot");
  again.disabled = busy;
  again.addEventListener("click", async () => {
    snapshotRenderedPrompts([shotById(raw.id) || raw]);
    await saveNow();
    try {
      state.status = await API.render(state.slug, [raw.id], state.board);
      state.awaitingBatch = true;
      state.followRender = true;
      startPolling();
      render();
    } catch (err) {
      toast(err.message, "error");
    }
  });
  actions.appendChild(again);

  if (shot.status === "review") {
    const accept = el("button", "btn btn-sm btn-ghost", "Accept anyway");
    accept.addEventListener("click", async () => {
      // Server-side, not a local status edit: the live run state is laid
      // over the board's (view()), and a shot chained from this one is gated
      // on that live state, so both have to change together.
      accept.disabled = true;
      try {
        await saveNow();
        state.status = await API.acceptReview(state.slug, raw.id);
        const res = await API.getBoard(state.slug);
        takeStale(res);
        state.board = res.board;
        toast("Accepted — shots that continue from this one can render now.", "info");
      } catch (err) {
        toast(err.message, "error");
        accept.disabled = false;
      }
      render();
    });
    actions.appendChild(accept);
  }
  d.appendChild(actions);
  return d;
}

/* --- prompt rewriting ---------------------------------------------------- */

/* The one way to build a card heading in JS — see .card-heading in app.css.
   Renders "HEADING — description"; the dash is added by CSS. */
function cardHeading(title, description) {
  const h = el("div", "card-heading");
  h.appendChild(el("span", "card-heading-title", title));
  if (description) h.appendChild(el("span", "card-heading-desc", description));
  return h;
}

function paneHint(text, description) {
  if (description === undefined) {
    // Legacy single-line hint: plain small text, no heading styling.
    const h = el("div", "pane-head");
    h.appendChild(el("span", "pane-hint", text));
    return h;
  }
  // A card heading ("HEADING — description") in a row, so an action button
  // appended after (see dialogueHead) sits to its right. Pass `null` for
  // description to get a bare heading.
  const h = el("div", "pane-head pane-head-with-note");
  h.appendChild(cardHeading(text, description));
  return h;
}

/** Refresh the "this tab has content" markers without rebuilding the editor. */
function syncTabDots() {
  const raw = selectedShot();
  if (!raw) return;
  const has = {
    prompt: (raw.prompt || "").trim(),
    dialogue: (raw.dialogue || "").trim(),
    sound: (raw.soundNote || "").trim(),
    sfx: (raw.soundEffects || []).length,
  };
  document.querySelectorAll("#editor .tab").forEach((b) => {
    const want = !!has[b.dataset.tab];
    const dot = b.querySelector(".tab-dot");
    if (want && !dot) b.appendChild(el("span", "tab-dot"));
    if (!want && dot) dot.remove();
  });
}

/* A rewrite is a proposal, never an edit. The text being rewritten is the
   user's authorship and it took thought to write, so the model's version
   appears alongside it with an explicit Use this — replacing the text
   outright would destroy work with no way back.

   Generic across every rewritable field (a shot prompt, the scene
   description, the background sound): the caller supplies the tooltip, where
   the proposal slot lives, how to ask for the rewrite, and what to do with
   the result. */
function setRewriteButtonBusy(btn, busy) {
  btn.disabled = busy;
  btn.classList.toggle("busy", busy);
  btn.lastChild.textContent = busy ? "rewriting…" : "Rewrite";
}

function wandButton({ title, slot, rewrite, onUse, disabledReason = "" }) {
  const svc = currentLLM();
  const btn = el("button", "btn btn-sm wand");
  const icon = stageIconSvg("rewrite");
  icon.classList.add("rewrite-icon");
  btn.append(icon, el("span", null, "Rewrite"));

  if (disabledReason) {
    btn.disabled = true;
    btn.title = disabledReason;
    return btn;
  }

  if (!svc || svc.id === "none") {
    btn.disabled = true;
    btn.title =
      "No language model is configured. Pick one in ⚙ Settings, or add it to " +
      "llm-services.json.";
    return btn;
  }
  if (!svc.healthy) {
    btn.disabled = true;
    btn.title = svc.message || `${svc.label} is not reachable`;
    return btn;
  }
  btn.title = title(svc);

  btn.addEventListener("click", async () => {
    const slotEl = slot();
    slotEl.innerHTML = "";
    setRewriteButtonBusy(btn, true);
    try {
      const r = await rewrite();
      slotEl.appendChild(proposalBox(r, onUse, slotEl));
    } catch (err) {
      slotEl.appendChild(el("div", "inline-warn", `⚠ Rewrite failed: ${err.message}`));
    } finally {
      setRewriteButtonBusy(btn, false);
    }
  });
  return btn;
}

function proposalBox(r, onUse, slot) {
  const box = el("div", "proposal");
  const head = el("div", "proposal-head");
  head.appendChild(el("strong", null, "Proposed rewrite"));
  const research = r.research && r.research.attempted
    ? ` · researched ${r.research.sources} source${r.research.sources === 1 ? "" : "s"}`
    : "";
  head.appendChild(el("span", "hint", `— ${r.service}${r.model ? ` · ${r.model}` : ""}${research}`));
  box.appendChild(head);

  const body = el("div", "proposal-body mono", r.text);
  box.appendChild(body);

  const acts = el("div", "proposal-acts");
  const use = el("button", "btn btn-sm btn-primary", "Use this");
  use.addEventListener("click", () => {
    onUse(r.text);
    slot.innerHTML = "";
  });
  const drop = el("button", "btn btn-sm btn-ghost", "Discard");
  drop.addEventListener("click", () => (slot.innerHTML = ""));
  acts.append(use, drop);
  box.appendChild(acts);
  return box;
}

/* --- field versions ------------------------------------------------------

   A prompt that is nearly right gets tweaked, the render comes back worse,
   and the good words are gone. Versions keep them: an ordered list on the
   owning object (a shot today), saved in the board like any other field.

   Generic over the owner and its fields so the scene description, render
   style, background sound, or dialogue + voice direction (two fields, one
   version) can take the same control later. Only `values` is ever written
   back; a version never touches anything else on the owner. */
const VERSION_CAP = 30;

function versionValues(owner, fields) {
  return Object.fromEntries(fields.map((f) => [f, owner[f] || ""]));
}

function versionMatches(version, values, fields) {
  return fields.every((f) =>
    ((version.values || {})[f] || "").trim() === (values[f] || "").trim());
}

/** The version whose words are on screen now, or null for unsaved edits. */
function currentVersion(owner, key, fields) {
  const values = versionValues(owner, fields);
  return (owner[key] || []).find((v) => versionMatches(v, values, fields)) || null;
}

/* Keep what is on the owner now as a version, unless it is empty or already
   kept. Returns the version that holds it. Over the cap, the oldest unrated
   version goes first — a starred one is only dropped once every version is
   starred, and then the lowest-rated, oldest one. */
function snapshotVersion(owner, key, fields, { rendered = false } = {}) {
  const values = versionValues(owner, fields);
  if (!fields.some((f) => values[f].trim())) return null;
  if (!Array.isArray(owner[key])) owner[key] = [];
  const list = owner[key];
  let v = list.find((x) => versionMatches(x, values, fields));
  if (!v) {
    v = { id: `v${Date.now().toString(36)}${Math.random().toString(36).slice(2, 6)}`,
          at: Date.now(), rating: 0, values };
    list.push(v);
    while (list.length > VERSION_CAP) {
      // Never the one just kept — it is the reason for the snapshot.
      const victim = list.slice(0, -1).reduce((worst, x, i) =>
        (x.rating || 0) < (list[worst].rating || 0) ? i : worst, 0);
      list.splice(victim, 1);
    }
  }
  if (rendered) v.renderedAt = Date.now();
  return v;
}

/** Every render keeps the shot prompt it was given, so a good clip can
    always be traced back to its words. */
function snapshotRenderedPrompts(list) {
  for (const raw of list) snapshotVersion(raw, "promptVersions", ["prompt"], { rendered: true });
}

function stars(n) {
  return "★".repeat(n) + "☆".repeat(3 - n);
}

function versionLabel(v, fields) {
  const when = new Date(v.at).toLocaleString(undefined, {
    day: "numeric", month: "short", hour: "2-digit", minute: "2-digit",
  });
  const text = fields.map((f) => (v.values || {})[f] || "").join(" · ")
    .replace(/\s+/g, " ").trim();
  const gist = text.length > 60 ? `${text.slice(0, 60)}…` : text;
  return `${stars(v.rating || 0)}  ${when}${v.renderedAt ? " ▶" : ""} — ${gist}`;
}

/* The control: a dropdown of versions, newest first, three stars that rate
   the version on screen, Save version, and delete. Picking a version never
   loses unsaved words — they are kept as a version of their own first.

   owner()  -> the live object holding the fields (re-read every time, since
               the board object can be replaced under the editor)
   apply(values) -> put restored values into the owner AND its inputs */
function versionBar({ owner, key, fields, apply, noun = "prompt" }) {
  const bar = el("div", "version-bar");
  const pick = el("select", "version-pick");
  pick.setAttribute("aria-label", `Saved ${noun} versions`);
  const rate = el("div", "version-stars");
  rate.setAttribute("role", "group");
  rate.setAttribute("aria-label", "Rate this version");
  const save = el("button", "btn btn-sm", "Save version");
  const saveTitle = `Keep the ${noun} as it is now, so you can come back to it. ` +
    `Every render also keeps the ${noun} it rendered (marked ▶).`;
  const del = el("button", "btn btn-sm btn-ghost version-del", "✕");

  const refresh = () => {
    const o = owner();
    const list = o[key] || [];
    const cur = currentVersion(o, key, fields);
    pick.innerHTML = "";
    if (!cur) {
      const opt = el("option", null,
        list.length ? "Unsaved edits — not a saved version" : "No saved versions yet");
      opt.value = "";
      pick.appendChild(opt);
    }
    [...list].reverse().forEach((v) => {
      const opt = el("option", null, versionLabel(v, fields));
      opt.value = v.id;
      pick.appendChild(opt);
    });
    pick.value = cur ? cur.id : "";
    pick.disabled = !list.length;
    pick.title = list.length
      ? `${list.length} saved version${list.length === 1 ? "" : "s"} (up to ${VERSION_CAP}; ` +
        "the oldest unstarred goes first). ▶ = rendered."
      : `Save a version, or render, to start a history of this ${noun}.`;

    rate.innerHTML = "";
    for (let n = 1; n <= 3; n++) {
      const s = el("button", "version-star", (cur && cur.rating >= n) ? "★" : "☆");
      s.type = "button";
      s.disabled = !cur;
      s.dataset.on = String(!!cur && cur.rating >= n);
      s.title = cur
        ? (cur.rating === n ? "Clear the rating" : `Rate ${n} of 3`)
        : "Save this as a version to rate it";
      s.addEventListener("click", () => {
        const v = currentVersion(owner(), key, fields);
        if (!v) return;
        v.rating = v.rating === n ? 0 : n;
        markDirty();
        refresh();
      });
      rate.appendChild(s);
    }
    save.disabled = !!cur || !fields.some((f) => (o[f] || "").trim());
    // A greyed-out "Save version" reads as broken; say why there is nothing to save.
    save.textContent = cur ? "Saved ✓" : "Save version";
    save.title = cur
      ? `This ${noun} is already a saved version` +
        (cur.renderedAt ? " (kept automatically when it rendered)." : ".")
      : saveTitle;
    del.disabled = !cur;
    del.title = cur ? "Delete this saved version (the text stays in the box)" : "";
  };

  pick.addEventListener("change", () => {
    const o = owner();
    const v = (o[key] || []).find((x) => x.id === pick.value);
    if (!v) return refresh();
    snapshotVersion(o, key, fields);   // unsaved words survive the switch
    apply({ ...versionValues(o, fields), ...v.values });
    markDirty();
    refresh();
    toast(`Restored the ${noun} from ${new Date(v.at).toLocaleString()}.`);
  });
  save.addEventListener("click", () => {
    snapshotVersion(owner(), key, fields);
    markDirty();
    refresh();
    toast(`${noun[0].toUpperCase()}${noun.slice(1)} saved as a version.`);
  });
  del.addEventListener("click", async () => {
    const o = owner();
    const v = currentVersion(o, key, fields);
    if (!v) return;
    if (v.rating && !(await ask({ title: "Delete version", danger: true, okLabel: "Delete",
                                  message: `Delete this ${stars(v.rating)} version?` }))) return;
    o[key] = (o[key] || []).filter((x) => x !== v);
    markDirty();
    refresh();
  });

  bar.append(pick, rate, save, del);
  bar.refresh = refresh;
  refresh();
  return bar;
}

function currentLLM() {
  const want = (state.board && state.board.defaults && state.board.defaults.llm) ||
    (state.info && state.info.llm && state.info.llm.default);
  const all = (state.info && state.info.llm && state.info.llm.services) || [];
  return all.find((s) => s.id === want) || all.find((s) => s.id !== "none") || null;
}

function modelLabel(id) {
  const c = modelCap(id);
  return c ? c.label.split("·")[0].trim() : id;
}

/* --- small controls ------------------------------------------------------ */

/* The Duration picker with its length-check button on the same line. */
function durationControl(selectEl, checkEl) {
  const wrap = el("div", "duration-control");
  wrap.append(selectEl, checkEl);
  return wrap;
}

function field(label, control, hint, warn) {
  const f = el("div", "field");
  const l = el("label", null, label);
  if (hint) {
    const s = el("span", "hint-inline", "  " + hint);
    l.appendChild(s);
  }
  // A stable handle for focusRestore: the editor's controls have no ids, so
  // the label they sit under names them.
  const ctl = /^(INPUT|TEXTAREA|SELECT)$/.test(control.tagName)
    ? control
    : control.querySelector && control.querySelector("input, textarea, select");
  if (ctl && !ctl.dataset.fkey) {
    ctl.dataset.fkey = String(label).toLowerCase().replace(/[^a-z0-9]+/g, "-");
  }

  f.append(l, control);
  if (warn) {
    const w = el("div", warn.startsWith("⚠") ? "field-warn" : "field-note", warn);
    f.appendChild(w);
  }
  return f;
}

function input(type, value, onChange) {
  const i = el("input");
  i.type = type;
  i.value = value;
  i.addEventListener("input", () => onChange(i.value));
  return i;
}

function readOnly(text) {
  return el("div", "readonly", text);
}

function select(options, value, onChange) {
  const s = el("select");
  options.forEach(([v, label]) => {
    const o = el("option", null, label);
    o.value = v;
    if (v === value) o.selected = true;
    s.appendChild(o);
  });
  s.addEventListener("change", () => onChange(s.value));
  return s;
}

// Match the library picker: a small trash icon, with the image opening replacement.
function referenceActions(slot, label, replace, remove) {
  slot.title = `Click to replace ${label}`;
  slot.addEventListener("click", async () => {
    try {
      await replace();
    } catch (err) {
      toast(`Could not update reference: ${err.message}`, "error");
    }
  });
  const actions = el("div", "ref-actions");
  actions.addEventListener("click", (event) => event.stopPropagation());
  const button = el("button", "pick-delete", "🗑");
  button.type = "button";
  button.title = `Remove ${label}`;
  button.setAttribute("aria-label", button.title);
  button.addEventListener("click", async (event) => {
    event.stopPropagation();
    button.disabled = true;
    try {
      await remove();
    } catch (err) {
      toast(`Could not update reference: ${err.message}`, "error");
    } finally {
      button.disabled = false;
    }
  });
  actions.appendChild(button);
  return actions;
}

function imageDrop(slot, upload) {
  slot.ondragover = (event) => {
    event.preventDefault();
    slot.classList.add("dropping");
  };
  slot.ondragleave = () => slot.classList.remove("dropping");
  slot.ondrop = async (event) => {
    event.preventDefault();
    event.stopPropagation();
    slot.classList.remove("dropping");
    const file = [...(event.dataTransfer.files || [])].find((f) => f.type.startsWith("image/"));
    if (!file) return;
    try {
      await upload(file);
    } catch (err) {
      toast(`Upload failed: ${err.message}`, "error");
    }
  };
}

function refSlot(label, shot, key, pickerTitle = null) {
  const ref = shot[key];
  const slot = el("div", "ref-slot");
  if (ref) {
    slot.classList.add("filled");
    if (ref.kind === "chain") {
      // Only a chain ref has no user-picked image of its own to protect —
      // it is resolved server-side from the source shot's own last render,
      // so once that exists this is the one slot safe to preview.
      if (ref.resolved) {
        const img = el("img");
        img.src = "/media/" + ref.resolved;
        slot.appendChild(img);
        const chainTag = el("span", "chain-badge");
        chainTag.append(el("span", null, "⛓"), el("span", null, chainLabel(ref)));
        slot.appendChild(chainTag);
      } else {
        const l = el("div", "ref-slot-label");
        l.append(el("strong", null, "⛓ chained"), el("span", null, chainLabel(ref)));
        slot.appendChild(l);
      }
      const srcWhy = staleWhy(ref.from);
      if (srcWhy) {
        const b = el("span", "stale-badge", "CHANGED");
        const srcIdx = shots().findIndex((s) => s.id === ref.from);
        b.title = srcIdx >= 0
          ? `Shot ${srcIdx + 1}: ${srcWhy}`
          : srcWhy;
        slot.appendChild(b);
      }
    } else {
      const img = el("img");
      img.src = ref.url || ref.path;
      slot.appendChild(img);
    }
    slot.appendChild(referenceActions(slot, label,
      () => pickRef(shot, key, pickerTitle),
      async () => {
        const current = shotById(shot.id);
        if (!current) return;
        current[key] = null;
        markDirty();
        render();
        await saveNow();
      }));
  } else {
    const l = el("div", "ref-slot-label");
    l.append(el("strong", null, label), el("span", null, "click to choose · or drop an image"));
    slot.appendChild(l);
    slot.addEventListener("click", () => pickRef(shot, key, pickerTitle));
  }
  imageDrop(slot, async (file) => {
    const slug = state.slug;
    const chosen = await API.uploadRef(slug, file);
    if (state.slug !== slug) return;
    const current = shotById(shot.id);
    if (!current) return;
    current[key] = chosen;
    markDirty();
    render();
    await saveNow();
  });
  return slot;
}

/* Start a reference-image job and wait for it: resolves with the new ref
   ({path, url, label}), filed in refs/ by the server. kind: "character",
   "prop" or "location". */
async function generateReferenceImage({ name, description, kind }, onProgress) {
  state.status = await API.characterImage(state.slug, { name, description, kind });
  startPolling();
  let st = state.status.stills || {};
  while (st.busy) {
    await new Promise((r) => setTimeout(r, 1500));
    st = (await API.status()).stills || {};
    if (st.busy && st.progress && onProgress) onProgress(Math.round(st.progress));
  }
  if (st.kind !== "reference" || !(st.results && st.results.image)) {
    throw new Error(st.error || "no image came back");
  }
  return st.results.image;
}

const CAST_IDENTITY_OPTIONS = [
  ["face", "Face"], ["hair", "Hair"], ["head", "Head shape"], ["body", "Body"],
  ["clothing", "Clothing"], ["jewellery", "Jewellery"], ["makeup", "Makeup"],
];

function selectedCastIdentityParts(shot) {
  const chosen = Array.isArray(shot.castIdentityParts) ? shot.castIdentityParts
    : shot.castIdentityScope === "head" ? ["face", "hair", "head"] : CAST_IDENTITY_OPTIONS.map(([key]) => key);
  return CAST_IDENTITY_OPTIONS.map(([key]) => key).filter(key => chosen.includes(key));
}

function castIdentityControls(shot) {
  const fieldset = el("fieldset", "cast-identity");
  fieldset.appendChild(el("legend", null, "Cast identity scope — use from Cast"));
  const options = el("div", "cast-identity-options");
  for (const [key, label] of CAST_IDENTITY_OPTIONS) {
    const row = el("label", "cast-identity-option");
    const input = el("input"); input.type = "checkbox";
    input.checked = selectedCastIdentityParts(shot).includes(key);
    input.setAttribute("aria-label", `Use Cast ${label}`);
    input.onchange = () => {
      const current = shotById(shot.id);
      if (!current) return;
      const chosen = new Set(selectedCastIdentityParts(current));
      if (input.checked) chosen.add(key); else chosen.delete(key);
      current.castIdentityParts = CAST_IDENTITY_OPTIONS.map(([part]) => part).filter(part => chosen.has(part));
      markDirty(); updateResolvedPreview();
    };
    row.append(input, el("span", null, label)); options.appendChild(row);
  }
  fieldset.append(options, el("div", "field-note", "Checked details come from Cast; unchecked details follow the reference performer. These choices guide H3 and do not lock or track identity."));
  return fieldset;
}

function isVideoReference(ref) {
  const name = typeof ref === "string" ? ref : ref?.path || ref?.url || ref?.name || "";
  return /\.(mp4|mov|webm|mkv|m4v)(?:[?#].*)?$/i.test(name);
}

function videoThumbnailUrl(ref) {
  return ref.thumbnailUrl || `/api/video-thumbnail?path=${encodeURIComponent(ref.path || referenceKey(ref).split("?")[0])}`;
}

/* Pictures in the project's refs/ folder that the Style references list does
   not hold (copied in by hand or by a script, or attached to a scene only):
   shown faded after the list, each with a + that adds it. The folder is
   read when the board opens and again at most every REFS_FOLDER_TTL ms
   while the panel redraws, so a file dropped into refs/ turns up without
   an upload. */
const REFS_FOLDER_TTL = 10000;
let refsFolder = { slug: null, at: 0, files: [], loading: false };

async function loadRefsFolder(slug) {
  refsFolder.loading = true;
  try {
    const { files } = await API.refsFolder(slug);
    refsFolder = { slug, at: Date.now(), files, loading: false };
  } catch (err) {
    refsFolder = { slug, at: Date.now(), files: [], loading: false };
    return;
  }
  if (state.slug === slug && state.board) renderRail();
}

function renderUnlistedRefs(wrap) {
  const slug = state.slug;
  if (!slug) return;
  if (!refsFolder.loading && (refsFolder.slug !== slug || Date.now() - refsFolder.at > REFS_FOLDER_TTL)) {
    loadRefsFolder(slug);
  }
  if (refsFolder.slug !== slug) return;
  const listed = new Set((state.board.styleRefs || []).map((r) => r && (r.path || r)));
  const unlisted = refsFolder.files.filter((f) => !listed.has(f.path)
    && (f.kind !== "video" || videoRecreationEnabled()));
  if (!unlisted.length) return;
  wrap.appendChild(el("div", "style-refs-unlisted-note",
    `In this project's refs/ folder but not listed (${unlisted.length}) — + adds one`));
  unlisted.forEach((f) => {
    const d = el("div", "style-ref unlisted");
    d.title = `${f.label} — in refs/, not in the list. Click + to add it.`;
    const media = el(f.kind === "video" ? "video" : "img");
    media.src = f.url;
    if (f.kind === "video") {
      media.muted = true;
      media.preload = "metadata";
      media.poster = videoThumbnailUrl(f);
    } else {
      media.alt = f.label;
      media.addEventListener("click", () => openLightbox(media.src, media.alt, true));
    }
    d.appendChild(media);
    const plus = el("button", "add-ref", "+");
    plus.title = `Add ${f.label} to Style references`;
    plus.addEventListener("click", async () => {
      (state.board.styleRefs ||= []).push({ path: f.path, url: f.url, label: f.label });
      markDirty();
      await saveNow();
      render();
    });
    d.appendChild(plus);
    wrap.appendChild(d);
  });
}

async function addStyleReferences() {
  const slug = state.slug;
  const chosen = await chooseMedia(videoRecreationEnabled() ? "Reference images and videos" : "Reference images", videoRecreationEnabled() ? "visual" : "image", "", {multi: true, generate: true});
  if (!chosen?.length || state.slug !== slug) return;
  (state.board.styleRefs ||= []).push(...chosen);
  markDirty();
  await saveNow();
  render();
}

function shotReferenceVideos(shot) {
  const wrap = el("div", "reference-videos");
  if (shot.sourceVideo?.fps === 24) {
    wrap.appendChild(el("div", "field-note", `Imported from ${videoImportTime(shot.sourceVideo.startFrame)}–${videoImportTime(shot.sourceVideo.endFrame)} of the source video.`));
  }
  const persist = async () => { markDirty(); render(); await saveNow(); };
  for (const [i, ref] of (shot.referenceVideos || []).entries()) {
    const row = el("div", "reference-video");
    const video = el("video");
    video.controls = true;
    video.preload = "metadata";
    video.src = ref.url || `/media/${ref.path}`;
    video.poster = videoThumbnailUrl(ref);
    video.setAttribute("aria-label", `Reference video ${i + 1}`);
    const remove = el("button", "btn", "Remove");
    remove.type = "button";
    remove.onclick = async () => {
      const current = shotById(shot.id);
      if (!current) return;
      current.referenceVideos.splice(i, 1);
      await persist();
    };
    row.append(el("div", "field-note", `<Video ${i + 1}> · ${ref.label || ref.path}`), video, remove);
    wrap.appendChild(row);
  }
  return wrap;
}

function shotReferenceImages(shot) {
  if (!Array.isArray(shot.referenceImages)) shot.referenceImages = [];
  const wrap = el("div", "ref-slots");

  shot.referenceImages.forEach((ref, i) => {
    const slot = el("div", "ref-slot filled");
    const img = el("img");
    img.src = ref.url || ref.path;
    slot.appendChild(img);
    const replace = async (chosen) => {
      const current = shotById(shot.id);
      if (!current || !current.referenceImages?.[i]) return;
      current.referenceImages[i] = {
        ...chosen,
        tag: current.referenceImages[i].tag || referenceTagFor(chosen) || "",
        role: current.referenceImages[i].role || "",
      };
      markDirty();
      render();
      await saveNow();
    };
    const actions = referenceActions(slot, `reference image ${i + 1}`,
      async () => {
        const slug = state.slug;
        const chosen = await chooseImage("Replace shot reference image", {generate: true});
        if (chosen && state.slug === slug) await replace(chosen);
      },
      async () => {
        const current = shotById(shot.id);
        if (!current) return;
        current.referenceImages.splice(i, 1);
        markDirty();
        render();
        await saveNow();
      });
    actions.appendChild(referenceTagControl(shot, i, ref));
    slot.appendChild(actions);
    imageDrop(slot, async (file) => {
      const slug = state.slug;
      const chosen = await API.uploadRef(slug, file);
      if (state.slug === slug) await replace(chosen);
    });
    const controls = el("div", "ref-role-control");
    const role = el("select"); role.setAttribute("aria-label", `Reference ${i + 1} role`);
    for (const value of ["environment and composition", "environment", "composition", "style", "character identity", "object appearance"]) {
      const option = el("option", null, value); option.value = value; role.appendChild(option);
    }
    role.value = ref.role || "environment and composition";
    role.onchange = () => { const current = shotById(shot.id)?.referenceImages?.[i]; if (current) current.role = role.value; markDirty(); updateResolvedPreview(); };
    controls.append(el("span", "ref-role-label", "Role"), role);
    controls.addEventListener("click", (event) => event.stopPropagation());
    slot.appendChild(controls);
    wrap.appendChild(slot);
  });

  if (videoRecreationEnabled() && (shot.referenceVideos?.length || shot.sourceVideo)) wrap.appendChild(shotReferenceVideos(shot));

  const add = el("div", "ref-slot ref-slot-add");
  const l = el("div", "ref-slot-label");
  l.append(el("strong", null, "Add viewpoint"), el("span", null, videoRecreationEnabled() ? "choose or drop images and videos" : "choose or drop images"));
  add.appendChild(l);
  add.addEventListener("click", () => addShotReferenceImage(shot));
  add.ondragover = (e) => {
    e.preventDefault();
    add.classList.add("dropping");
  };
  add.ondragleave = () => add.classList.remove("dropping");
  add.ondrop = async (e) => {
    e.preventDefault();
    add.classList.remove("dropping");
    const files = [...(e.dataTransfer.files || [])].filter((x) => x.type.startsWith("image/") || isVideoReference(x));
    if (!files.length) return;
    const slug = state.slug;
    try {
      if (files.some(isVideoReference) && !videoRecreationEnabled()) throw new Error("Enable Video recreation in the project sidebar first");
      if (files.some(isVideoReference) && effectiveShotModel(shot) !== "ref2va") {
        throw new Error("Reference videos require the MiniMax H3 video engine");
      }
      if ((shotById(shot.id)?.referenceVideos || []).length + files.filter(isVideoReference).length > 3) {
        throw new Error("At most 3 reference videos per shot");
      }
      const chosen = [];
      for (const f of files) {
        if (f.size > 32 * 1024 * 1024) throw new Error("Choose files no larger than 32 MB");
        chosen.push(await API.uploadRef(slug, f));
      }
      await attachShotReferences(shot, chosen, slug);
    } catch (err) {
      toast(`Upload failed: ${err.message}`, "error");
    }
  };
  wrap.appendChild(add);
  return wrap;
}

function referenceTagControl(shot, index, ref) {
  const host = el("span", "ref-tag-control");
  host.addEventListener("click", (event) => event.stopPropagation());
  const button = el("button", "ref-tag-pill", ref.tag ? `@${ref.tag}` : "Add tag");
  button.type = "button";
  button.title = ref.tag ? "Edit reference tag" : "Add a tag for this reference";
  button.setAttribute("aria-label", button.title);
  button.addEventListener("click", (event) => {
    event.stopPropagation();
    const input = el("input", "ref-tag-input");
    input.type = "text";
    input.value = ref.tag || "";
    input.placeholder = "tag-name";
    input.setAttribute("aria-label", "Reference tag");
    const save = el("button", "ref-tag-save", "Save");
    save.type = "button";
    const cancel = () => { host.replaceChildren(button); };
    const commit = async () => {
      const current = shotById(shot.id)?.referenceImages?.[index];
      if (!current) return;
      const tag = input.value.trim().replace(/^@/, "")
        .replace(/\s+/g, "-").replace(/[^A-Za-z0-9_-]/g, "");
      current.tag = tag;
      propagateReferenceTag(current, tag);
      markDirty();
      updateResolvedPreview();
      render();
      await saveNow();
    };
    input.addEventListener("keydown", (e) => {
      if (e.key === "Enter") { e.preventDefault(); commit(); }
      if (e.key === "Escape") cancel();
    });
    save.addEventListener("click", (e) => { e.stopPropagation(); commit(); });
    host.replaceChildren(input, save);
    input.focus();
    input.select();
  });
  host.appendChild(button);
  return host;
}

async function attachShotReferences(shot, chosen, slug = state.slug) {
  const current = shotById(shot.id);
  if (!chosen?.length || state.slug !== slug || !current) return;
  const videos = chosen.filter(isVideoReference);
  if (videos.length && !videoRecreationEnabled()) { toast("Enable Video recreation in the project sidebar first", "error"); return; }
  if (videos.length && effectiveShotModel(current) !== "ref2va") {
    toast("Reference videos require the MiniMax H3 video engine", "error");
    return;
  }
  if ((current.referenceVideos || []).length + videos.length > 3) {
    toast("At most 3 reference videos per shot", "error");
    return;
  }
  for (const pick of chosen) {
    if (isVideoReference(pick)) {
      (current.referenceVideos ||= []).push(pick);
      continue;
    }
    const images = current.referenceImages ||= [];
    const suggested = pick.tag && !images.some((r) => r.tag === pick.tag) ? pick.tag : "";
    images.push({ ...pick, tag: referenceTagFor(pick) || suggested, role: pick.role || "" });
  }
  markDirty();
  await saveNow();
  render();
}

async function addShotReferenceImage(shot) {
  const slug = state.slug;
  const chosen = await chooseMedia(videoRecreationEnabled() ? "Choose a viewpoint image or video" : "Choose a viewpoint image", videoRecreationEnabled() ? "visual" : "image", "",
    {multi: true, generate: true, applyHints: true});
  await attachShotReferences(shot, chosen, slug);
}

function referenceKey(ref) {
  return (ref && (ref.path || ref.url || ref.resolved) || "")
    .replace(/^\/media\//, "");
}

function referenceTagFor(ref) {
  const key = referenceKey(ref);
  if (!key || !state.board) return "";
  for (const shot of state.board.shots || []) {
    for (const candidate of shot.referenceImages || []) {
      if (referenceKey(candidate) === key && candidate.tag) return candidate.tag;
    }
  }
  return "";
}

function propagateReferenceTag(source, tag) {
  const key = referenceKey(source);
  if (!key || !state.board) return;
  for (const shot of state.board.shots || []) {
    for (const candidate of shot.referenceImages || []) {
      if (candidate !== source && referenceKey(candidate) === key) candidate.tag = tag;
    }
  }
}

/**
 * Choose an image: pick one already in the workspace, or upload a new one.
 * Picking matters because references usually already exist on disk — having
 * only an upload button means re-uploading a file that is right there.
 */
/* Open the file dialog and resolve with the chosen file, or null.

   The input is attached to the page until the dialog closes. A detached one
   (created, clicked, never inserted) is only kept alive by its own handler,
   so the browser may collect it while the dialog is open, and then picking a
   file does nothing at all: no event, no request, no error. That is how a
   voice clip silently failed to upload after four others had worked. */
function pickFile(accept) {
  return new Promise((resolve) => {
    const inp = el("input");
    inp.type = "file";
    inp.accept = accept;
    inp.hidden = true;
    document.body.appendChild(inp);
    const done = (file) => {
      inp.remove();
      resolve(file || null);
    };
    inp.addEventListener("change", () => done(inp.files[0]), { once: true });
    inp.addEventListener("cancel", () => done(null), { once: true });
    inp.click();
  });
}

/* @tag and role for images generated inside the picker, by file path, so the
   shot reference flows can file them the way the old in-panel generator did. */
const generatedHints = new Map();

async function chooseImage(title, opts = {}) {
  return chooseMedia(title, "image", "", opts);
}

function groupedImageItems(items) {
  const groups = new Map();
  for (const item of items) {
    const key = isVideoReference(item) ? item.path : item.digest || `${item.bytes || ""}:${item.label || ""}`;
    if (!groups.has(key)) groups.set(key, []);
    groups.get(key).push(item);
  }

  return [...groups.values()].map((group) => {
    const own = group.find((item) => item.path && item.path.startsWith(`${state.slug}/`));
    const used = group.find((item) => item.used);
    const newest = group.reduce((best, item) =>
      (item.modifiedAt || 0) > (best.modifiedAt || 0) ? item : best
    );
    const main = own || used || newest;
    const uses = [...new Set(group.flatMap((item) => item.uses || []))];
    const projects = [...new Set(group.map((item) => item.project).filter(Boolean))];
    return {
      ...main,
      used: group.some((item) => item.used),
      uses,
      duplicates: group.length,
      project: projects.length > 1
        ? `${projects[0]} +${projects.length - 1}`
        : main.project,
      duplicatePaths: group.map((item) => item.path),
      unusedDuplicatePaths: group
        .filter((item) => !item.used)
        .map((item) => item.path),
    };
  });
}

function usageText(item) {
  const uses = item.uses || [];
  if (!uses.length) return "";
  if (uses.length <= 2) return uses.join(" · ");
  return `${uses.slice(0, 2).join(" · ")} · +${uses.length - 2} more`;
}

/* One picker for both kinds. Audio needed the same "already in the project"
   route images had: without it the only way to attach a voice clip was to
   upload it again from the filesystem, so a clip already sitting in a
   project's refs/ could not be linked to a character at all. */
/* *saveAs* (a file stem) files whatever is picked or uploaded under that
   name in this project's refs/, keeping the original name as `originalName`
   for the user's own reference -- the Cast editor names a character's files
   after the character. */
async function chooseMedia(title, kind, saveAs = "", opts = {}) {
  const isAudio = kind === "audio";
  const includesVideo = kind === "visual" || kind === "video";
  // multi: several images can be added in one go (the result is an array);
  // generate: the popup can make a new prop/location image; applyHints: a
  // generated image comes back carrying the @tag and role its form implied.
  const { multi = false, generate = false, applyHints = false } = opts;
  const modal = $("#picker");
  const grid = $("#pickerGrid");
  const pager = $("#pickerPager");
  const selbar = $("#pickerSelect");
  const genPanel = $("#pickerGen");
  const genBtn = $("#pickerGenerate");
  $("#pickerTitle").textContent = title;
  grid.classList.toggle("picker-list", isAudio);
  $("#pickerFoot").textContent = includesVideo
    ? "Choose from your project library, upload or drop a file. Video clips must be 32 MB or smaller. Use Add viewpoint in a scene to attach an image or video; describe changes in the Shot prompt."
    : isAudio
    ? "Audio already in your projects. Upload or drop a clip here to add it to this project's refs/. " +
      "Use a clip with no embedded cover art — a file that carries one gets read " +
      "as an image instead of a voice, and the clone is silently skipped."
    : "Images already in your projects — or upload, or drop one here. Tick the boxes to select several " +
      "(Shift-click to select a range, ⌘/Ctrl-click to toggle one) " +
      (multi ? "and add them together, or to delete the ones you no longer need. " : "and delete the ones you no longer need. ") +
      "Per-frame folders are excluded — use “chain from previous shot” for that." +
      (title === "Reference images"
        ? " Aim for around 1024px on the short edge, any aspect ratio — " +
          "references are downscaled to that before rendering (512px in " +
          "draft mode), so more resolution won't add quality and a much " +
          "smaller image will look soft after being scaled up to fit."
        : "");
  grid.innerHTML = "";
  grid.appendChild(el("div", "empty-state", "loading…"));
  pager.hidden = true;
  selbar.hidden = true;
  genPanel.hidden = true;
  genBtn.hidden = !generate || isAudio || kind === "video";
  modal.hidden = false;

  return new Promise((resolve) => {
    const finish = (value) => {
      modal.ondragover = modal.ondrop = null;
      modal.hidden = true;
      pager.hidden = true;
      selbar.hidden = true;
      genPanel.hidden = true;
      genBtn.hidden = true;
      genBtn.onclick = null;
      grid.innerHTML = "";
      resolve(value);
    };
    // Multi pickers always answer with an array, so a caller has one shape to handle.
    const answer = (refs) => (multi ? refs : refs[0]);

    $("#pickerClose").onclick = () => finish(null);
    modal.onclick = (e) => {
      if (e.target === modal) finish(null);
    };
    const accept = includesVideo
      ? (kind === "visual" ? "image/png,image/jpeg,image/webp," : "") + ".mp4,.mov,.webm,.mkv,.m4v"
      : isAudio
      ? "audio/wav,audio/mpeg,audio/mp4,audio/aac,audio/flac,audio/ogg,.wav,.mp3,.m4a,.aac,.flac,.ogg,.opus"
      : "image/png,image/jpeg,image/webp";
    const upload = async (f) => {
      if (!f) return;
      const ok = includesVideo
        ? isVideoReference(f) || (kind === "visual" && /^image\/(png|jpeg|webp)$/.test(f.type))
        : isAudio ? /^audio\//.test(f.type) || /\.(wav|mp3|m4a|aac|flac|ogg|opus)$/i.test(f.name)
                         : /^image\/(png|jpeg|webp)$/.test(f.type);
      if (!ok) {
        toast(`${f.name} is not ${includesVideo ? (kind === "visual" ? "a supported image or video" : "a supported video") : isAudio ? "an audio clip" : "a PNG, JPEG or WebP image"} this can use.`, "error");
        return;
      }
      if (includesVideo && f.size > 32 * 1024 * 1024) {
        toast("Choose a file no larger than 32 MB", "error");
        return;
      }
      grid.innerHTML = "";
      grid.appendChild(el("div", "empty-state", `Uploading ${f.name}…`));
      try {
        const ref = await API.uploadRef(state.slug, f, saveAs);
        finish(answer([saveAs ? { ...ref, originalName: f.name } : ref]));
      } catch (err) {
        toast(`Upload failed: ${err.message}`, "error");
        finish(null);
      }
    };
    $("#pickerUpload").onclick = async () => upload(await pickFile(accept));
    // Dropping a file from Finder anywhere on the picker uploads it too.
    modal.ondragover = (e) => { e.preventDefault(); };
    modal.ondrop = (e) => {
      e.preventDefault();
      upload((e.dataTransfer.files || [])[0]);
    };

    // What is on offer. Default to this project's own images: reuse from
    // elsewhere is one click away, but it should never just be *there* on
    // open — a project showing someone else's images beside its own reads as
    // contamination, not a deliberate choice to browse another library. Shown a
    // page at a time, since a library grows without bound.
    const PER_PAGE = isAudio ? 10 : 12;
    let shown = [];
    let mine = [];
    let others = [];
    let showOthers = false;
    let page = 0;
    const selected = new Map();           // item path -> item; survives paging
    let anchor = null;                    // the last item ticked, where a Shift range starts
    const visible = () => (showOthers ? [...mine, ...others] : mine);

    // Reflect `selected` on the cards on screen without repainting the page
    // (which would scroll the grid back to the top mid-selection).
    const syncChecks = () => {
      grid.querySelectorAll(".pick[data-path]").forEach((card) => {
        const on = selected.has(card.dataset.path);
        card.classList.toggle("selected", on);
        const cb = card.querySelector(".pick-check input");
        if (cb) cb.checked = on;
      });
      paintSelection();
    };
    const toggleOne = (img, on = !selected.has(img.path)) => {
      if (on) selected.set(img.path, img); else selected.delete(img.path);
      anchor = img.path;
      syncChecks();
    };
    // Shift: everything from the anchor to this one, in the order shown and
    // across pages, is selected. With no anchor yet it just selects this one.
    const selectRange = (img) => {
      const list = visible();
      const from = anchor ? list.findIndex((x) => x.path === anchor) : -1;
      const to = list.findIndex((x) => x.path === img.path);
      if (from < 0 || to < 0) { toggleOne(img, true); return; }
      const [lo, hi] = from <= to ? [from, to] : [to, from];
      for (const item of list.slice(lo, hi + 1)) selected.set(item.path, item);
      syncChecks();       // the anchor stays put, as in a file manager
    };

    // Copy the pick into this project rather than pointing at another
    // project's folder, which would break if that project went away.
    const adopt = async (img) => {
      const ref = await API.adoptRef(state.slug, img.path, saveAs);
      const hint = applyHints ? generatedHints.get(img.path) : null;
      return {
        kind: "upload", ...ref,
        ...(saveAs && ref.label !== img.label ? { originalName: img.label } : {}),
        ...(hint || {}),
      };
    };

    const dropFromLists = (img) => {
      mine = mine.filter((x) => x !== img);
      others = others.filter((x) => x !== img);
      shown = shown.filter((x) => x !== img);
      selected.delete(img.path);
    };

    const addCard = (img) => {
      const card = el("div", isAudio ? "pick pick-audio" : "pick");
      card.dataset.path = img.path;
      if (!isAudio && img.used) {
        card.classList.add("used");
        card.title = usageText(img) || "Used by a storyboard";
      }
      if (isAudio) {
        card.appendChild(el("div", "pick-audio-icon", "♪"));
      } else {
        const video = isVideoReference(img);
        const im = el(video ? "video" : "img");
        im.src = img.url;
        if (video) {
          im.controls = true;
          im.poster = videoThumbnailUrl(img);
          im.muted = true;
          im.preload = "metadata";
          im.onclick = (event) => event.stopPropagation();
          im.setAttribute("aria-label", img.label);
        } else {
          im.loading = "lazy";
          im.alt = img.label;
        }
        card.appendChild(im);
        // Style references want ~1024px on the short edge, so say what each one is.
        im.addEventListener(video ? "loadedmetadata" : "load", () => {
          const w = video ? im.videoWidth : im.naturalWidth;
          const h = video ? im.videoHeight : im.naturalHeight;
          if (w && dims) dims.textContent = `${w}×${h}`;
        });
        // Select without choosing: the box sits over the thumbnail, the rest of the card still picks.
        const box = el("label", "pick-check");
        const cb = el("input");
        cb.type = "checkbox";
        cb.checked = selected.has(img.path);
        cb.setAttribute("aria-label", `Select ${img.label}`);
        card.classList.toggle("selected", cb.checked);
        box.addEventListener("click", (e) => {
          e.stopPropagation();
          // Shift on the box selects the range rather than flipping this one.
          if (e.shiftKey) { e.preventDefault(); selectRange(img); }
        });
        cb.addEventListener("change", () => toggleOne(img, cb.checked));
        box.appendChild(cb);
        card.appendChild(box);
        if (img.unusedDuplicatePaths && img.unusedDuplicatePaths.length) {
          const del = el("button", "pick-delete", "🗑");
          del.title = img.unusedDuplicatePaths.length > 1
            ? `Delete ${img.unusedDuplicatePaths.length} unused duplicate references`
            : "Delete unused reference";
          del.addEventListener("click", async (e) => {
            e.preventDefault();
            e.stopPropagation();
            const count = img.unusedDuplicatePaths.length;
            const name = count > 1 ? `${count} unused copies of ${img.label}` : img.label;
            if (!(await ask({ title: "Delete reference", danger: true, okLabel: "Delete",
                              message: `Delete ${name}?` }))) return;
            del.disabled = true;
            try {
              await Promise.all(
                img.unusedDuplicatePaths.map((path) => API.deleteLibraryItem(kind, path))
              );
              if (img.used) {
                img.unusedDuplicatePaths = [];
                del.remove();
              } else {
                dropFromLists(img);
                paint();
              }
              toast(`Deleted ${name}.`);
            } catch (err) {
              del.disabled = false;
              toast(`Could not delete ${name}: ${err.message}`, "error");
            }
          });
          card.appendChild(del);
        }
      }
      const dims = isAudio ? null : el("span", "pick-dims");
      const meta = el("div", "pick-meta");
      meta.appendChild(el("div", "pick-name", img.duplicates > 1
        ? `${img.label} (${img.duplicates})`
        : img.label));
      const proj = el("div", "pick-project", img.project);
      if (dims) proj.appendChild(dims);
      meta.appendChild(proj);
      const usedAt = usageText(img);
      if (!isAudio && usedAt) meta.appendChild(el("div", "pick-usage", usedAt));
      card.appendChild(meta);
      if (isAudio) {
        // Audible before you commit to it: one clip of dialogue sounds much
        // like another in a filename.
        const au = el("audio");
        au.src = img.url;
        au.controls = true;
        au.preload = "none";
        au.className = "pick-audio-player";
        au.onclick = (e) => e.stopPropagation();
        card.appendChild(au);
      }
      card.onclick = async (e) => {
        // Modifier-clicks select; a plain click still just picks this one.
        if (!isAudio && e.shiftKey) { e.preventDefault(); selectRange(img); return; }
        if (!isAudio && (e.metaKey || e.ctrlKey)) { e.preventDefault(); toggleOne(img); return; }
        try {
          finish(answer([await adopt(img)]));
        } catch (err) {
          toast(`Could not use that file: ${err.message}`, "error");
          finish(null);
        }
      };
      if (isVideoReference(img)) {
        const use = el("button", "btn btn-sm pick-use-video", "Use video");
        use.type = "button";
        use.onclick = async (event) => { event.stopPropagation(); await card.onclick(event); };
        card.appendChild(use);
      }
      grid.appendChild(card);
    };

    // --- selection bar: add several, delete several, clear ----------------
    const paintSelection = () => {
      selbar.innerHTML = "";
      const n = selected.size;
      selbar.hidden = n === 0;
      if (!n) return;
      selbar.appendChild(el("span", "sel-count", `${n} selected`));
      if (multi) {
        const add = el("button", "btn btn-sm btn-primary", `Add ${n}`);
        add.type = "button";
        add.addEventListener("click", async () => {
          add.disabled = true;
          try {
            const refs = [];
            for (const img of selected.values()) refs.push(await adopt(img));
            finish(refs);
          } catch (err) {
            toast(`Could not use those files: ${err.message}`, "error");
            finish(null);
          }
        });
        selbar.appendChild(add);
      }
      const del = el("button", "btn btn-sm btn-danger", `Delete ${n}`);
      del.type = "button";
      del.title = "Delete the selected references that no storyboard uses";
      del.addEventListener("click", deleteSelected);
      const clear = el("button", "btn btn-sm btn-ghost", "Clear");
      clear.type = "button";
      clear.addEventListener("click", () => { selected.clear(); anchor = null; syncChecks(); });
      selbar.append(del, clear);
    };

    // An image a storyboard still uses is protected, as with the single trash
    // button: only unused copies go, and the rest are kept and said so.
    const deleteSelected = async () => {
      const items = [...selected.values()];
      const paths = items.flatMap((i) => i.unusedDuplicatePaths || []);
      const inUse = items.filter((i) => !(i.unusedDuplicatePaths || []).length).length;
      if (!paths.length) {
        toast("Everything selected is used by a storyboard, so nothing can be deleted.", "warn");
        return;
      }
      if (!(await ask({ title: "Delete references", danger: true, okLabel: "Delete", message:
        `Delete ${paths.length} unused reference file${paths.length === 1 ? "" : "s"}? This cannot be undone.` +
        (inUse ? ` ${inUse} selected reference${inUse === 1 ? " is" : "s are"} used by a storyboard and will be kept.` : "") }))) return;
      selbar.querySelectorAll("button").forEach((b) => { b.disabled = true; });
      const results = await Promise.allSettled(paths.map((p) => API.deleteLibraryItem(kind, p)));
      const failed = results.filter((r) => r.status === "rejected").length;
      selected.clear();
      anchor = null;
      await load();
      toast(failed
        ? `Deleted ${paths.length - failed} of ${paths.length}; ${failed} could not be deleted.`
        : `Deleted ${paths.length} reference${paths.length === 1 ? "" : "s"}.`,
        failed ? "warn" : "info");
    };

    // --- the grid and its pager -------------------------------------------
    const paint = () => {
      const all = visible();
      const pages = Math.max(1, Math.ceil(all.length / PER_PAGE));
      page = Math.min(page, pages - 1);
      grid.innerHTML = "";
      if (!all.length) {
        grid.appendChild(el("div", "empty-state",
          !shown.length
            ? (isAudio ? "No audio in your projects yet — upload a clip." : includesVideo ? "No references in your projects yet — upload a file." : "No images in your projects yet — upload one.")
            : "No matching references in this project yet."));
      }
      all.slice(page * PER_PAGE, (page + 1) * PER_PAGE).forEach(addCard);
      grid.scrollTop = 0;

      pager.innerHTML = "";
      pager.hidden = all.length <= PER_PAGE && !others.length;
      if (!pager.hidden) {
        const go = (text, delta, label) => {
          const b = el("button", "btn btn-sm btn-ghost", text);
          b.type = "button";
          b.setAttribute("aria-label", label);
          b.disabled = page + delta < 0 || page + delta >= pages;
          b.addEventListener("click", () => { page += delta; paint(); });
          return b;
        };
        pager.append(
          go("‹ Prev", -1, "Previous page"),
          el("span", "pager-status",
            all.length
              ? `Page ${page + 1} of ${pages} · ${all.length} ${isAudio || includesVideo ? "reference" : "image"}${all.length === 1 ? "" : "s"}`
              : "Nothing here"),
          go("Next ›", 1, "Next page"));
        if (others.length) {
          const toggle = el("button", "btn btn-sm btn-ghost pager-others",
            showOthers ? "Hide other projects" : `Show ${others.length} from other projects…`);
          toggle.type = "button";
          toggle.title = "Picking one from another project copies it into this one";
          toggle.addEventListener("click", () => {
            showOthers = !showOthers;
            page = 0;
            paint();
          });
          pager.appendChild(toggle);
          if (showOthers) pager.appendChild(el("span", "pager-note",
            "Picking one from another project copies it in."));
        }
      }
      paintSelection();
    };

    const load = () => API.library(kind).then(({ items }) => {
      shown = isAudio ? items : groupedImageItems(items);
      mine = shown.filter((img) => img.project === state.slug);
      others = shown.filter((img) => img.project !== state.slug);
      // Keep what is still selected, pointing at the fresh items.
      const live = new Map(shown.map((i) => [i.path, i]));
      for (const path of [...selected.keys()]) {
        if (live.has(path)) selected.set(path, live.get(path)); else selected.delete(path);
      }
      paint();
    });

    // --- generate a prop or location image, here, into the library ---------
    const draft = { open: false, kind: "prop", name: "", description: "", running: false };
    const paintGenerator = () => {
      genPanel.innerHTML = "";
      genPanel.hidden = !draft.open;
      if (!draft.open) return;
      const kindSel = select([["prop", "Prop / object"], ["location", "Location"]], draft.kind,
        (v) => { draft.kind = v; });
      kindSel.setAttribute("aria-label", "Kind of reference image");
      const name = el("input");
      name.type = "text";
      name.placeholder = "Name, e.g. headset (becomes its @tag)";
      name.value = draft.name;
      name.addEventListener("input", () => { draft.name = name.value; });
      const desc = el("textarea");
      desc.rows = 3;
      desc.placeholder = "What it looks like, e.g. a thin, flat band of matte black material, about two fingers tall, curved like wraparound sunglasses with no lenses, faint cold-blue glow along its lower edge";
      desc.value = draft.description;
      desc.addEventListener("input", () => { draft.description = desc.value; });
      const note = el("span", "field-note", draft.running ? "Generating…" : "");
      const go = el("button", "btn btn-sm btn-primary", "Generate");
      go.type = "button";
      const busy = !!(state.status && (state.status.busy || (state.status.stills && state.status.stills.busy)));
      go.disabled = draft.running || busy;
      go.title = busy ? "Wait for the current render or image to finish" : "Make the image from this description";
      const close = el("button", "btn btn-ghost btn-sm", "Close");
      close.type = "button";
      close.addEventListener("click", () => { draft.open = false; paintGenerator(); });
      go.addEventListener("click", async () => {
        if (!draft.description.trim()) {
          toast("Describe it first — the image is made from the description.", "error");
          return;
        }
        draft.running = true;
        go.disabled = true;
        note.textContent = "Generating…";
        try {
          const image = await generateReferenceImage(
            { name: draft.name.trim(), description: draft.description.trim(), kind: draft.kind },
            (pct) => { note.textContent = `Generating… ${pct}%`; });
          const tag = draft.name.trim().replace(/\s+/g, "-").replace(/[^A-Za-z0-9_-]/g, "").toLowerCase();
          generatedHints.set(image.path, {
            tag, role: draft.kind === "prop" ? "object appearance" : "environment",
          });
          draft.open = false;
          draft.name = draft.description = "";
          await load();
          // Newest first, so it is on the first page: tick it so it is one click from added.
          const made = shown.find((i) => i.path === image.path || (i.duplicatePaths || []).includes(image.path));
          if (made) selected.set(made.path, made);
          page = 0;
          paint();
          toast(`Generated ${image.label}. It is selected: ${multi ? "press Add" : "click it to use it"}, or generate another.`);
        } catch (err) {
          toast(`Could not generate an image: ${err.message}`, "error");
        } finally {
          draft.running = false;
          paintGenerator();
        }
      });
      const row = el("div", "picker-gen-row");
      row.append(kindSel, name);
      const actions = el("div", "picker-gen-row");
      actions.append(go, close, note);
      genPanel.append(row, desc, actions);
    };
    genBtn.onclick = () => { draft.open = !draft.open; paintGenerator(); };

    load().catch((err) => {
      grid.innerHTML = "";
      grid.appendChild(
        el("div", "empty-state", `Could not list ${kind} files: ${err.message}`)
      );
    });
  });
}

async function pickRef(shot, key, pickerTitle = null) {
  const slug = state.slug;
  const chosen = await chooseImage(
    pickerTitle || (key === "startRef" ? "Choose a start frame" : "Choose an end frame")
  );
  if (!chosen || state.slug !== slug) return;
  const current = shotById(shot.id);
  if (!current) return;
  current[key] = chosen;
  markDirty();
  await saveNow();
  render();
}

document.addEventListener("DOMContentLoaded", boot);
