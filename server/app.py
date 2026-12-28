"""HTTP server: static UI + JSON API + generated media.

Standard library only, deliberately — there is nothing to install, which is
the same property that makes ``serve.sh`` work the way ``vpipe-web-ui`` does.

Routes
------
``GET  /``                      the UI
``GET  /api/info``              backend id/label, health, model capabilities
``GET  /api/boards``            saved storyboards
``POST /api/boards``            create ``{name}``  |  import ``{board, name?}``
``GET  /api/boards/<slug>``     load one board
``PUT  /api/boards/<slug>``     save one board
``DELETE /api/boards/<slug>``   remove the board file (keeps rendered media)
``POST /api/boards/<slug>/rename``   rename ``{name}`` — moves the folder too
``POST /api/boards/<slug>/files``    write a text file in the project folder
                                ``{path, content, overwrite?}`` (Storyboard AD's
                                write_file; see server/project_files.py)
``POST /api/boards/<slug>/folders``  make a folder in it ``{path}``
``POST /api/rewrite``          restyle a shot prompt, the scene description, or the
                                background sound with a local language model
``POST /api/length-estimate``  how long a shot needs, from its prompt's action
                                beats and its dialogue ``{slug, shotId, prompt?}``
``POST /api/chat``             discuss the board and propose reviewed edits
                                (optional ``thinking`` overrides the service's level);
                                with ``stream: true`` the reply is NDJSON progress
                                events ending in a ``result`` or ``error`` event
``GET  /api/boards/<slug>/export``   download the board as JSON
``GET  /api/boards/<slug>/export.zip``  download the project folder as a ZIP,
                                 without rendered video
``GET  /api/boards/<slug>/refs``     pictures and videos in the project's refs/ folder
``POST /api/boards/<slug>/refs``     upload a reference image / voice (raw body)
``POST /api/boards/<slug>/refs/adopt``  copy an existing project file in
                                ``{path, name?}`` (name: file stem to save as)
``POST /api/transcribe``        transcribe a reference clip ``{path, engine?}``
``POST /api/boards/<slug>/shots/<id>/dub``  speak the shot's dialogue, mux it
``POST /api/render``            start ``{slug, shotIds?}``
``POST /api/render-batch``      render several projects in sequence ``{slugs}``
``POST /api/stills``            one opening-frame preview still ``{slug, shotId}``
``POST /api/render-seeds``      render one shot at several seeds, into takes
                                beside it ``{slug, shotId, count | seeds}``
``GET  /api/boards/<slug>/shots/<id>/versions``  its clips kept from other settings
``POST /api/boards/<slug>/shots/<id>/versions/<key>/use``  make one the scene's clip
``DELETE /api/boards/<slug>/shots/<id>/versions/<key>``  delete one of them
``GET  /api/boards/<slug>/shots/<id>/seed-takes``  that shot's seed takes
``DELETE /api/boards/<slug>/shots/<id>/seed-takes``  delete them
``POST /api/boards/<slug>/shots/<id>/seed-takes/<seed>/adopt``  make a take
                                the shot's own clip and seed
``POST /api/refine``            draft -> AI review -> adjust prompt loop on one
                                shot ``{slug, shotId, requirement?, checks?,
                                maxAttempts?, draft?, service?, thinking?}``
``GET  /api/boards/<slug>/shots/<id>/refine``  that shot's last refine run
``POST /api/stop``              stop the running batch
``POST /api/services/start``    start a local engine server ``{group, id}``
``GET  /api/status``            live queue state (polled by the UI)
``POST /api/server-settings``   set the global projects folder ``{dataDir}``
                                 (takes effect on restart) and/or the Storyboard
                                 AD's optional web search URL ``{searchUrl}``
                                 or the archive folder ``{archiveDir}``
                                 (take effect immediately) — read back from
                                 /api/info
``GET  /api/archive``           the archive folder and the projects in it
``POST /api/archive/plan``      what archiving ``{slug}`` keeps and frees
``POST /api/archive/project``   archive ``{slug, confirmName}``: keep what the
                                video is made from, drop renders, move it out
``POST /api/archive/restore``   bring ``{folder}`` back into the projects folder
``POST /api/archive/allow-access``  open the macOS Full Disk Access setting and
                                show Python.app, when macOS blocks the archive
                                folder (only from a browser on this Mac)
``POST /api/server-settings/restart``  restart the process onto the new folder
``GET  /media/<path>``          generated clips / frames / uploads
"""

from __future__ import annotations

import copy
import json
import mimetypes
import os
import posixpath
import re
import threading
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from . import assemble as assembly
from . import upscale as upscaling
from . import archive as archiving
from . import floating_pip, green_key, project_files, scene_versions, video_filters
from .backends.base import Backend
from .orchestrator import Orchestrator
from .render_record import ensure_render_record
from .llm import (
    LLMService, describe_character, describe_still_phases, rewrite_dialogue,
    rewrite_prompt,
)
from .llm import board_outline
from .llm import load_services as load_llm_services
from .llm import load_config as load_llm_config
from .llm import KNOWN_KINDS as LLM_KINDS
from .llm import THINKING_LEVELS, ClientGone
from .local_config import ensure_local_configs
from . import services as local_services
from .dubbing import speaker_for
from .ad_memory import MEMORY_FILE as AD_MEMORY_FILE
from .storyboard_chat import chat as storyboard_chat
from . import refine as refining
from .store import Store, default_shot, render_fingerprint, stale_reason
from .tts import load_engines as load_tts_engines
from .backends.mflux_backend import load_config as load_mflux_config
from .tts import load_config as load_tts_config
from .tts import KNOWN_KINDS as TTS_KINDS
from .tts.base import TTSEngine
from .soundtrack import load_engines as load_soundtrack_engines
from .soundtrack import load_config as load_soundtrack_config
from .soundtrack import board as soundtrack_board
from .web_search import format_results as format_search_results
from .web_search import research_character

MAX_UPLOAD = 32 * 1024 * 1024

# Written by the Settings dialog's "global projects folder" field, read by
# server/__main__.py at the next startup. Lives beside llm-services.json and
# tts-services.json — one more "linked, not installed" bit of local config —
# rather than inside data_dir itself, since data_dir is the very thing it names.
SERVER_CONFIG_NAME = "server-config.json"

# What a render (or Create Image) leaves on a shot. Only the server writes
# these — the orchestrator when a run starts and finishes, and the accept /
# keep-this-take endpoints — but the page autosaves its whole copy of the
# board. A tab that missed a render finishing (opened before it, a second
# tab, another machine) would otherwise save its stale "running, no clip"
# copy straight over the result, losing the clip and with it any CHANGED
# marker.
SERVER_RENDER_FIELDS = (
    "status", "reason", "progress", "runtimeSeconds", "outputs", "validation",
    "thumb", "logUrl", "renderedAs", "renderFingerprint", "renderedDialogueSource", "renderedWith",
    "stills", "recreationMask", "upscaled", "renderedOptions", "heldVersion", "clipStatus", "dubUrl", "dubAppliedMode",
)


class BoardRevisionConflict(RuntimeError):
    """A tab predates a structural edit made outside that tab."""


def _keep_server_render_state(board: dict, current: dict) -> None:
    """Carry the server's render state over a page save, shot by shot.

    Matched by id, so reordering, editing and deleting shots all still come
    from the page; a shot the server has never seen (just added) keeps what
    the page sent, which is its empty starting state.
    """
    # A page opened before assembly can autosave an older cut or no cut.
    board["finalVideo"] = current.get("finalVideo")
    known = {s.get("id"): s for s in current.get("shots") or [] if s.get("id")}
    for shot in board.get("shots") or []:
        server = known.get(shot.get("id"))
        if server is None:
            continue
        for key in SERVER_RENDER_FIELDS:
            if key in server:
                shot[key] = server[key]
            else:
                shot.pop(key, None)
        # Capture legacy provenance while the old project model is still known.
        if (server.get("outputs") and not shot.get("renderedOptions")
                and (board.get("defaults") or {}).get("model") != (current.get("defaults") or {}).get("model")
                and server.get("renderFingerprint") == render_fingerprint(server, current)):
            shot["renderedOptions"] = scene_versions.options_of(server, current)


def _keep_global_overlay(board: dict, current: dict) -> None:
    """Hold the board-wide video overlay as the server has it, over a page save.

    It is set and removed only through the global-overlay endpoint, which the
    page and MCP share, so a tab opened before the change cannot undo it.
    """
    overlay = (current.get("assembly") or {}).get("globalOverlay")
    if overlay:
        board["assembly"] = {**(board.get("assembly") or {}), "globalOverlay": overlay}
    elif board.get("assembly"):
        board["assembly"].pop("globalOverlay", None)


def _keep_locked_shots(board: dict, current: dict) -> None:
    """Hold every locked shot exactly as the server has it, over a page save.

    A locked shot is frozen on disk: whatever the page sends for it -- an
    edit, an AD proposal, a stale tab that never saw the lock -- is replaced
    with the stored copy. A save that drops one puts it back. Locking and
    unlocking go through their own endpoint, so ``locked`` is never taken
    from a save either. Shot folders are numbered by position, so a save
    that moves a locked shot would detach it from its clip (and let another
    shot render over it); that is refused instead.
    """
    incoming = board.get("shots") or []
    for shot in incoming:
        shot["locked"] = False
    stored = current.get("shots") or []
    for index, frozen in enumerate(stored):
        if not frozen.get("locked"):
            continue
        at = next((i for i, s in enumerate(incoming) if s.get("id") == frozen.get("id")), None)
        if at is None:
            incoming.insert(min(index, len(incoming)), copy.deepcopy(frozen))
        else:
            # Sound effects are laid over the cut, not rendered into the clip,
            # so a locked shot still takes them from the page.
            effects = incoming[at].get("soundEffects")
            incoming[at] = copy.deepcopy(frozen)
            if effects:
                incoming[at]["soundEffects"] = effects
            else:
                incoming[at].pop("soundEffects", None)
    board["shots"] = incoming
    position = {s.get("id"): i for i, s in enumerate(incoming)}
    for index, frozen in enumerate(stored):
        if frozen.get("locked") and position[frozen.get("id")] != index:
            raise ValueError(
                f"Shot {index + 1} “{frozen.get('title') or 'Untitled'}” is locked, and this "
                "change would move it to another position. Unlock it first, or keep "
                "the shots before it where they are."
            )


def _lock_all(board: dict, locked: bool, rendering: set[str]) -> tuple[list[str], list[str]]:
    """Lock or unlock every shot on *board* that is not already so.

    Returns (ids changed, ids skipped). Only locking can skip: a shot that is
    rendering right now cannot be frozen, the same rule as locking it alone.
    Unlocking never waits on anything.
    """
    changed: list[str] = []
    skipped: list[str] = []
    for shot in board.get("shots") or []:
        if bool(shot.get("locked")) == locked:
            continue
        if locked and shot["id"] in rendering:
            skipped.append(shot["id"])
            continue
        shot["locked"] = locked
        changed.append(shot["id"])
    return changed, skipped


def _locked_shot(board: dict, shot_id: str) -> dict | None:
    return next((s for s in board.get("shots") or []
                 if s.get("id") == shot_id and s.get("locked")), None)


def _refuse_locked(board: dict, shot_id: str, doing: str) -> None:
    shot = _locked_shot(board, shot_id)
    if shot is not None:
        raise RuntimeError(f"“{shot.get('title') or 'This shot'}” is locked — unlock it before {doing}.")
# Extensions are the reliable signal here: browsers disagree about audio MIME
# types (Safari says audio/mp3, others audio/mpeg, some send nothing at all or
# application/octet-stream), and the client is ours. The content type is only
# used as a hint when the name has no usable extension.
ALLOWED_EXTENSIONS = {
    # images: style references, frame anchors, character portraits
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".mp4": "video/mp4",
    ".mov": "video/quicktime",
    ".webm": "video/webm",
    ".mkv": "video/x-matroska",
    ".m4v": "video/x-m4v",
    # audio: character voice clips, also usable as Ref2VA soundtrack references
    ".wav": "audio/wav",
    ".mp3": "audio/mpeg",
    ".m4a": "audio/mp4",
    ".aac": "audio/aac",
    ".flac": "audio/flac",
    ".ogg": "audio/ogg",
    ".opus": "audio/opus",
}

# content type -> extension, for the case where the filename has none
TYPE_TO_EXT = {
    "video/mp4": ".mp4", "video/quicktime": ".mov",
    "video/webm": ".webm", "video/x-matroska": ".mkv", "video/x-m4v": ".m4v",
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/webp": ".webp",
    "audio/wav": ".wav", "audio/x-wav": ".wav", "audio/wave": ".wav",
    "audio/mpeg": ".mp3", "audio/mp3": ".mp3", "audio/mpeg3": ".mp3",
    "audio/x-mpeg": ".mp3",
    "audio/mp4": ".m4a", "audio/x-m4a": ".m4a", "audio/aac": ".aac",
    "audio/flac": ".flac", "audio/x-flac": ".flac",
    "audio/ogg": ".ogg", "audio/opus": ".opus",
}
SAFE_NAME = re.compile(r"[^A-Za-z0-9._-]")


class Context:
    """Shared, immutable-ish wiring handed to every request."""

    def __init__(self, ui_root: Path, workspace: Path, store: Store,
                 backend: Backend, orch: Orchestrator, *,
                 data_dir: Path | None = None,
                 data_dir_source: str = "default",
                 vpipe_binary: Path | None = None,
                 default_tts: str = "none",
                 default_llm: str = "none"):
        self.ui_root = ui_root.resolve()
        self.workspace = workspace.resolve()
        # Where the user's storyboards and uploads live. Defaults to the
        # workspace, so an existing install is unaffected.
        self.data_dir = (data_dir or workspace).resolve()
        # Where this value came from, highest priority first: an explicit
        # --data-dir flag, the SBV_DATA_DIR env var, server-config.json (what
        # the Settings dialog writes), or the hardcoded default. Anything
        # other than "config" or "default" means editing it from Settings
        # will not take effect until whatever outranks it is removed.
        self.data_dir_source = data_dir_source
        self.store = store
        self.backend = backend
        self.orch = orch
        self.vpipe_binary = vpipe_binary
        self.default_tts = default_tts
        self.default_llm = default_llm
        from .speech import prepare_recording
        self.orch.prepare_dialogue = lambda slug, sid: prepare_recording(self, slug, sid)
        self.orch.prepare_soundtrack = lambda slug: soundtrack_board.prepare(self, slug)
        # Set by the /restart endpoint; main() checks this after the server
        # loop exits to decide whether to exec a fresh process or just stop.
        self.restart_requested = False
        self.chat_lock = threading.Lock()
        self.active_chats = 0
        self.filter_preview_lock = threading.Lock()

    # tts-services.json and llm-services.json are the "linked, not
    # installed" configs this app explicitly documents as editable without
    # a code change — but until now that edit still needed a full server
    # restart to take effect, because the services were built once at
    # startup and cached for the process's lifetime. Re-reading here instead
    # means editing either file takes effect on the very next dub, rewrite,
    # transcribe or render — not after a restart. Both files are small and
    # these classes do no eager I/O at construction, so re-parsing on every
    # call is not worth caching.
    def tts_engines(self) -> dict[str, TTSEngine]:
        return load_tts_engines(
            self.ui_root, vpipe_binary=self.vpipe_binary, workspace=self.workspace
        )

    def llm_services(self) -> dict[str, LLMService]:
        return load_llm_services(self.ui_root)

    def soundtrack_engines(self):
        return load_soundtrack_engines(self.ui_root)

    def llm(self, sid: str | None) -> LLMService:
        services = self.llm_services()
        return services.get(sid or self.default_llm) or services.get("none")

    def archive_dir(self) -> Path | None:
        """The folder archived projects go to (Settings -> General), read
        from server-config.json on every call so saving it needs no restart.
        None until one is chosen."""
        cfg = self.ui_root / SERVER_CONFIG_NAME
        try:
            raw = str(json.loads(cfg.read_text()).get("archiveDir") or "").strip()
        except (OSError, ValueError, AttributeError):
            return None
        return Path(raw) if raw else None

    def search_url(self) -> str:
        """The search engine URL the Storyboard AD may use for web research.

        Any SearXNG-compatible JSON search API — SearXNG itself is just an
        example, not a requirement. Optional and blank by default. The
        SBV_SEARCH_URL env var wins if
        set (same override precedence as SBV_DATA_DIR); otherwise this reads
        server-config.json fresh on every call — the same "no restart
        needed" treatment as tts_engines()/llm_services() above, since
        toggling it is just as cheap and just as safe to pick up mid-session.
        """
        env = os.environ.get("SBV_SEARCH_URL", "").strip()
        if env:
            return env.rstrip("/")
        cfg = self.ui_root / SERVER_CONFIG_NAME
        if not cfg.exists():
            return ""
        try:
            doc = json.loads(cfg.read_text())
        except (OSError, json.JSONDecodeError):
            return ""
        return str(doc.get("searchUrl") or "").strip().rstrip("/")

    def transcriber(self, kind: str | None) -> TTSEngine | None:
        """A healthy engine that can transcribe — the asked-for one if it can.

        Transcription and cloning are separate capabilities. The board's
        speech engine may clone beautifully and have no speech recognition at
        all (MOSS does exactly that), and refusing on those grounds was
        pointless when another configured service could do the job. So this
        prefers what was asked for and otherwise finds one that works.
        """
        engines = self.tts_engines()
        wanted = engines.get(kind or self.default_tts)
        if wanted and wanted.supports_transcription and wanted.health()[0]:
            return wanted
        for eng in engines.values():
            if eng.supports_transcription and eng.health()[0]:
                return eng
        return None

    def tts(self, kind: str | None) -> TTSEngine:
        engines = self.tts_engines()
        return engines.get(kind or self.default_tts) or engines.get("none")


#: How long an LLM service's health counts as fresh on a page load. Each check
#: is a network round trip, and one to a machine that is off or not serving
#: took 1–4 s — sequentially, per service, before the page could show anything.
#: Past this age the last answer is still served, and re-checked in the
#: background. Only the listing is cached: rewrite and chat still check health
#: live before using a service.
LLM_HEALTH_TTL = 30.0
_llm_json_cache: dict[tuple, tuple[float, dict[str, Any]]] = {}
_llm_json_refreshing: set[tuple] = set()
_llm_json_generation = 0
_llm_json_lock = threading.Lock()


def forget_llm_health() -> None:
    """Called when services or their keys change, so the next load re-checks."""
    global _llm_json_generation
    with _llm_json_lock:
        _llm_json_cache.clear()
        _llm_json_generation += 1  # a check already in flight must not land


def _check_llm_health(todo: list[tuple[tuple, Any]]) -> dict[tuple, dict[str, Any]]:
    with _llm_json_lock:
        generation = _llm_json_generation
    with ThreadPoolExecutor(max_workers=len(todo)) as pool:
        fresh = dict(zip([k for k, _ in todo], pool.map(lambda ks: ks[1].to_json(), todo)))
    now = time.monotonic()
    with _llm_json_lock:
        if generation == _llm_json_generation:
            for k, v in fresh.items():
                _llm_json_cache[k] = (now, v)
    return fresh


def _refresh_llm_health(todo: list[tuple[tuple, Any]]) -> None:
    try:
        _check_llm_health(todo)
    finally:
        with _llm_json_lock:
            _llm_json_refreshing.difference_update(k for k, _ in todo)


def llm_services_json(ctx) -> list[dict[str, Any]]:
    """LLM services as the page lists them, health included. Checked in
    parallel; a known answer is returned at once and, once older than
    LLM_HEALTH_TTL, re-checked in the background."""
    services = list(ctx.llm_services().values())
    # Keyed on the service's settings, so an edited URL or model is checked
    # straight away rather than reporting the old one's health.
    keys = [(type(s).__name__, repr(sorted(vars(s).items()))) for s in services]
    now = time.monotonic()
    with _llm_json_lock:
        known = {k: _llm_json_cache[k] for k in keys if k in _llm_json_cache}
        stale = [(k, s) for k, s in zip(keys, services)
                 if k in known and now - known[k][0] >= LLM_HEALTH_TTL
                 and k not in _llm_json_refreshing]
        _llm_json_refreshing.update(k for k, _ in stale)
    if stale:
        threading.Thread(target=_refresh_llm_health, args=(stale,),
                         name="llm-health", daemon=True).start()
    out = {k: v for k, (_, v) in known.items()}
    missing = [(k, s) for k, s in zip(keys, services) if k not in out]
    if missing:
        out.update(_check_llm_health(missing))
    return [out[k] for k in keys]


def tts_engines_json(ctx) -> list[dict[str, Any]]:
    """Speech engines as the page lists them, health included."""
    out = []
    for sid, eng in ctx.tts_engines().items():
        ok, msg = eng.health()
        out.append({
            "id": sid,
            "label": eng.label,
            "healthy": ok,
            "message": msg,
            "supportsCloning": eng.supports_cloning,
            "supportsTranscription": eng.supports_transcription,
            "voices": [v.to_json() for v in eng.voices()],
        })
    return out


class Handler(BaseHTTPRequestHandler):
    server_version = "storyboard/0.2"
    ctx: Context  # injected below

    # -- plumbing -------------------------------------------------------- #

    def log_message(self, fmt: str, *args: Any) -> None:  # quieter default log
        if self.path.startswith("/api/status"):
            return  # polled every second; would drown the console
        super().log_message(fmt, *args)

    def _send_json(self, obj: Any, status: int = 200) -> None:
        body = json.dumps(obj).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _err(self, status: int, message: str) -> None:
        self._send_json({"error": message}, status)

    def _macos_blocked(self, folder: Path | None) -> None:
        """macOS privacy settings stop this server reading the archive folder."""
        app = archiving.access_app()
        self._send_json({
            "error": f"macOS isn't letting Storyboard open {folder}. Give {app['name']} "
                     "Full Disk Access, then restart Storyboard.",
            "macosBlocked": True,
            "app": app,
        }, 403)

    def _send_events(self, run) -> None:
        """Answer with a stream of newline-delimited JSON events.

        *run(emit)* does the work, calling ``emit(event)`` as it goes, and
        returns the result, sent as the closing ``result`` event. Nothing is
        sent until the first event, so a request that fails before the work
        starts (bad input, an unhealthy model) still gets a proper HTTP error
        status; one that fails later ends in an ``error`` event, the status
        line being long gone. Writing to a browser that has left raises
        ClientGone, which abandons the model call instead of finishing it for
        nobody. The response is delimited by the connection closing (this
        handler speaks HTTP/1.0), so it needs no Content-Length.
        """
        started = False

        def emit(event: dict[str, Any]) -> None:
            nonlocal started
            try:
                if not started:
                    self.send_response(200)
                    self.send_header("Content-Type", "application/x-ndjson; charset=utf-8")
                    self.send_header("Cache-Control", "no-store")
                    self.send_header("X-Accel-Buffering", "no")
                    self.end_headers()
                    started = True
                self.wfile.write(json.dumps(event).encode() + b"\n")
                self.wfile.flush()
            except OSError:
                raise ClientGone from None

        try:
            emit({"type": "result", "result": run(emit)})
        except ClientGone:
            self.close_connection = True
        except Exception as exc:  # noqa: BLE001
            if not started:
                raise
            text = str(exc) if isinstance(exc, (ValueError, RuntimeError)) \
                else f"{type(exc).__name__}: {exc}"
            try:
                emit({"type": "error", "error": text})
            except ClientGone:
                self.close_connection = True

    def _read_json(self) -> Any:
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0:
            return {}
        if length > MAX_UPLOAD:
            raise ValueError("payload too large")
        return json.loads(self.rfile.read(length) or b"{}")

    # -- routing --------------------------------------------------------- #

    def do_GET(self) -> None:  # noqa: N802
        path = urllib.parse.urlparse(self.path).path
        try:
            if path.startswith("/api/"):
                return self._api_get(path)
            if path.startswith("/media/"):
                return self._serve_media(path[len("/media/"):])
            return self._serve_static(path)
        except (BrokenPipeError, ConnectionResetError):
            pass    # the browser left, e.g. a <video> dropping a range it no longer needs
        except ValueError as exc:
            # A bad query parameter is the caller's mistake, not the server's.
            # do_POST already drew this distinction; GET reported 500 for it.
            self._err(400, str(exc))
        except FileNotFoundError as exc:
            self._err(404, str(exc))
        except Exception as exc:  # noqa: BLE001
            self._err(500, f"{type(exc).__name__}: {exc}")

    def do_POST(self) -> None:  # noqa: N802
        path = urllib.parse.urlparse(self.path).path
        try:
            return self._api_post(path)
        except ValueError as exc:
            self._err(400, str(exc))
        except FileNotFoundError as exc:
            self._err(404, str(exc))
        except RuntimeError as exc:
            self._err(409, str(exc))
        except Exception as exc:  # noqa: BLE001
            self._err(500, f"{type(exc).__name__}: {exc}")

    def do_PUT(self) -> None:  # noqa: N802
        path = urllib.parse.urlparse(self.path).path
        m = re.fullmatch(r"/api/boards/([^/]+)", path)
        if not m:
            return self._err(404, "not found")
        try:
            sent = self._read_json()
            with scene_versions.LOCK:
                saved = self._save_from_page(m.group(1), sent)
                saved, switched = self._sync_versions(m.group(1), saved)
            return self._send_json(
                {
                    "slug": m.group(1),
                    "board": saved,
                    "stale": self._staleness(m.group(1), saved),
                    # Scenes that got another clip because of this save. The
                    # page keeps its own copy of the board, so it is told.
                    "switched": {s["id"]: {k: s.get(k) for k in scene_versions.FIELDS}
                                 for s in saved["shots"] if s["id"] in switched},
                }
            )
        except BoardRevisionConflict as exc:
            return self._err(409, str(exc))
        except Exception as exc:  # noqa: BLE001
            return self._err(400, f"{type(exc).__name__}: {exc}")

    def do_DELETE(self) -> None:  # noqa: N802
        path = urllib.parse.urlparse(self.path).path
        if path == "/api/library":
            try:
                q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
                rel = (q.get("path") or [""])[0]
                kind = (q.get("kind") or ["image"])[0]
                if kind not in Store.LIBRARY_EXTS:
                    raise ValueError(
                        f"unknown library kind {kind!r} "
                        f"(expected {', '.join(sorted(Store.LIBRARY_EXTS))})"
                    )
                if not rel:
                    raise ValueError("path is required")
                return self._send_json(
                    self.ctx.store.delete_library_item(rel, kind=kind)
                )
            except FileNotFoundError as exc:
                return self._err(404, str(exc))
            except Exception as exc:  # noqa: BLE001
                return self._err(400, f"{type(exc).__name__}: {exc}")

        m = re.fullmatch(r"/api/boards/([^/]+)/shots/([^/]+)/versions/([^/]+)", path)
        if m:
            try:
                scene_versions.delete(self.ctx.store, *m.groups())
                return self._send_json({"ok": True})
            except FileNotFoundError as exc:
                return self._err(404, str(exc))
            except Exception as exc:  # noqa: BLE001
                return self._err(400, str(exc))

        m = re.fullmatch(r"/api/boards/([^/]+)/shots/([^/]+)/seed-takes", path)
        if m:
            try:
                return self._send_json({"deleted": self.ctx.orch.delete_seed_takes(m.group(1), m.group(2))})
            except Exception as exc:  # noqa: BLE001
                return self._err(409 if isinstance(exc, RuntimeError) else 400, str(exc))

        m = re.fullmatch(r"/api/boards/([^/]+)", path)
        if not m:
            return self._err(404, "not found")
        try:
            if self.ctx.orch.busy or self.ctx.orch.stills_busy:
                return self._err(409, "Wait for rendering to finish before deleting a storyboard.")
            payload = self._read_json() or {}
            board = self.ctx.store.load(m.group(1))
            if not board.get("name") or payload.get("confirmName") != board["name"]:
                return self._err(400, "Type the exact storyboard name to confirm deletion.")
            self.ctx.store.delete(m.group(1))
            return self._send_json({"ok": True})
        except FileNotFoundError as exc:
            return self._err(404, str(exc))
        except Exception as exc:  # noqa: BLE001
            return self._err(400, str(exc))

    def _sync_versions(self, slug: str, board: dict) -> tuple[dict, list[str]]:
        """Bring back kept clips that match the board now (scene_versions.py).
        Not while it renders: the batch does it when it ends."""
        orch = self.ctx.orch
        if orch.uses(slug):
            return board, []
        board, switched = scene_versions.sync(self.ctx.store, slug, board)
        if switched:
            orch.forget_runs(slug, switched)
        return board, switched

    def _save_from_page(self, slug: str, board: dict) -> dict:
        """Save the page's copy of a board, keeping what only the server owns."""
        with scene_versions.LOCK:
            return self._merge_page_save(slug, board)

    def _merge_page_save(self, slug: str, board: dict) -> dict:
        # A stale browser tab must not recreate a deleted storyboard.
        current = self.ctx.store.load(slug)
        if current.get("externalEditRevision") and board.get("externalEditRevision") != current["externalEditRevision"]:
            raise BoardRevisionConflict("This storyboard was changed outside this tab. Refresh the page before saving or rendering so the updated scenes are preserved.")
        # Only the server writes the generated soundtrack's record, and it
        # does so while the page keeps autosaving its own copy of the board.
        board["soundtrackRender"] = current.get("soundtrackRender")
        _keep_server_render_state(board, current)
        _keep_global_overlay(board, current)
        _keep_locked_shots(board, current)
        from .scene_arrange import detached_by
        detached = detached_by(self.ctx.store, slug, current, board)
        if detached:
            # Clips are filed by position. Moving and deleting scenes goes
            # through arrange-shots, which takes the files along.
            raise BoardRevisionConflict(
                f"{detached} has rendered files, and saving this would move or delete the scene without them. "
                "Refresh the Storyboard page, then drag or delete the scene there "
                "(over MCP: sbv_move_shots or sbv_delete_shots).")
        return self.ctx.store.save(slug, board)

    # -- API: GET -------------------------------------------------------- #

    def _api_get(self, path: str) -> None:
        ctx = self.ctx

        timing = re.fullmatch(r"/api/boards/([^/]+)/cut-timing", path)
        if timing:
            slug = timing.group(1)
            board = ctx.store.load(slug)
            project = ctx.store.project_dir(slug)
            parts = assembly.board_parts(board, project)
            clips = [clip for _, clip in parts if clip is not None]
            options = assembly.board_options(board, project, ctx.data_dir)
            if options.get("lockSourceTiming") and len(clips) != len(parts):
                raise ValueError("Source timing is locked. Render all scenes to measure the cut.")
            rows, total = assembly.cut_timings(clips, options)
            placed = iter(zip(assembly.clip_offsets(rows), rows))
            scenes = []
            for label, clip in parts:
                scene = {"label": label}
                if clip is not None:
                    offset, (_, length) = next(placed)
                    scene.update(start=offset, end=offset + length, duration=length)
                scenes.append(scene)
            return self._send_json({"scenes": scenes, "duration": total})

        if path == "/api/info":
            # Page load: seed any missing per-machine config from its sample.
            ensure_local_configs(ctx.ui_root)
            ok, msg = ctx.backend.health()
            from .hardware import describe_hardware
            return self._send_json(
                {
                    "backend": {"id": ctx.backend.id, "label": ctx.backend.label,
                                "healthy": ok, "message": msg,
                                # h3.c only: a baked Turbo LoRA is in use.
                                # Drafts of H3 Ref2VA shots use a Turbo LoRA
                                # at the selected Turbo draft size.
                                "turbo": bool(getattr(ctx.backend, "draft_turbo", lambda: 0)()),
                                "turboSteps": int(getattr(ctx.backend, "draft_turbo", lambda: 0)()),
                                # 0 when no Detailed draft model is installed.
                                "detailedSteps": int(getattr(ctx.backend, "detailed_draft_steps", lambda: 0)())},
                    "hardware": describe_hardware(),
                    "recreationAdapters": ctx.backend.recreation_adapters() if hasattr(ctx.backend, "recreation_adapters") else [],
                    "recreationWorkflow": True,
                    "upscaler": upscaling.tool(ctx.ui_root),
                    "seedvr2": upscaling.seedvr2_tool(ctx.ui_root),
                    "recreationSourceProtection": bool(getattr(ctx.backend,'source_protection_available',lambda:False)()),
                    "workspace": str(ctx.workspace),
                    "dataDir": str(ctx.data_dir),
                    "dataDirSource": ctx.data_dir_source,
                    "archiveDir": str(ctx.archive_dir() or ""),
                    "search": {
                        "url": ctx.search_url(),
                        "overridden": bool(os.environ.get("SBV_SEARCH_URL", "").strip()),
                    },
                    "models": [c.to_json() for c in ctx.backend.capabilities()],
                    "mflux": (ctx.backend.mflux.describe()
                              if getattr(ctx.backend, "mflux", None) else []),
                    "mfluxConfigs": (load_mflux_config(ctx.ui_root)
                                     if getattr(ctx.backend, "mflux", None) else []),
                    "llm": {
                        "default": ctx.default_llm,
                        "services": llm_services_json(ctx),
                        "configs": [{k: v for k, v in e.items() if k != "apiKey"}
                                    for e in load_llm_config(ctx.ui_root)],
                    },
                    "tts": {
                        "default": ctx.default_tts,
                        "engines": tts_engines_json(ctx),
                        "configs": load_tts_config(ctx.ui_root),
                    },
                    "soundtrack": {
                        "engines": [e.to_json() for e in ctx.soundtrack_engines().values()],
                        "configs": load_soundtrack_config(ctx.ui_root),
                    },
                    # Services Settings can offer a Start button for.
                    "startable": local_services.startable(ctx.ui_root),
                }
            )

        if path == "/api/boards":
            return self._send_json({"boards": ctx.store.list_boards()})

        if path == "/api/video-filters":
            return self._send_json({"filters": video_filters.catalog(ctx.data_dir)})

        m = re.fullmatch(r"/api/boards/([^/]+)/refs", path)
        if m:
            if not ctx.store.board_path(m.group(1)).exists():
                return self._err(404, "no such storyboard")
            return self._send_json({"files": ctx.store.refs_files(m.group(1))})

        m = re.fullmatch(r"/api/boards/([^/]+)", path)
        if m:
            try:
                with scene_versions.LOCK:
                    board, _ = self._sync_versions(m.group(1), ctx.store.load(m.group(1)))
            except FileNotFoundError:
                return self._err(404, "no such storyboard")
            return self._send_json(
                {
                    "slug": m.group(1),
                    "board": board,
                    "stale": self._staleness(m.group(1), board),
                }
            )

        m = re.fullmatch(r"/api/boards/([^/]+)/soundtrack", path)
        if m:
            return self._send_json(self._soundtrack_status(m.group(1)))

        m = re.fullmatch(r"/api/boards/([^/]+)/shots/([^/]+)/refine", path)
        if m:
            return self._send_json({"run": self.ctx.orch.refine_result(m.group(1), m.group(2))})

        m = re.fullmatch(r"/api/boards/([^/]+)/shots/([^/]+)/versions", path)
        if m:
            board = ctx.store.load(m.group(1))
            shot = next((s for s in board.get("shots") or [] if s["id"] == m.group(2)), None)
            if shot is None:
                return self._err(404, "no such shot")
            return self._send_json({"versions": scene_versions.versions(ctx.store, m.group(1), board, shot),
                                    "current": scene_versions.rendered_options(shot, board)
                                    if shot.get("outputs") else None})

        m = re.fullmatch(r"/api/boards/([^/]+)/shots/([^/]+)/seed-takes", path)
        if m:
            return self._send_json({"takes": ctx.orch.seed_takes(m.group(1), m.group(2))})

        m = re.fullmatch(r"/api/boards/([^/]+)/export\.zip", path)
        if m:
            import tempfile
            with tempfile.TemporaryFile() as tmp:
                query = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
                everything = (query.get("video") or ["0"])[0] in ("1", "true", "yes")
                try:
                    filename = ctx.store.export_zip(m.group(1), tmp, include_video=everything)
                except FileNotFoundError:
                    return self._err(404, "no such storyboard")
                size = tmp.tell()
                tmp.seek(0)
                ascii_name = filename.encode("ascii", "replace").decode().replace("?", "_")
                self.send_response(200)
                self.send_header("Content-Type", "application/zip")
                self.send_header(
                    "Content-Disposition",
                    f'attachment; filename="{ascii_name}"; '
                    f"filename*=UTF-8''{urllib.parse.quote(filename)}",
                )
                self.send_header("Content-Length", str(size))
                self.end_headers()
                while chunk := tmp.read(64 * 1024):
                    self.wfile.write(chunk)
            return None

        m = re.fullmatch(r"/api/boards/([^/]+)/export", path)
        if m:
            slug = m.group(1)
            try:
                raw = ctx.store.export(slug).encode()
            except FileNotFoundError:
                return self._err(404, "no such storyboard")
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header(
                "Content-Disposition",
                f'attachment; filename="{slug}.storyboard.json"',
            )
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            return self.wfile.write(raw)

        if path == "/api/video-thumbnail":
            from .video_thumbnails import thumbnail
            query = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            rel = (query.get("path") or [""])[0]
            source = self._resolve_within(ctx.data_dir.resolve(), rel)
            if source is None or not source.is_file():
                return self._err(404, "Reference video not found")
            try:
                source.relative_to(ctx.store.root.resolve())
            except ValueError:
                return self._err(404, "Reference video not found")
            if source.suffix.lower() not in Store.LIBRARY_EXTS["video"]:
                raise ValueError("Choose a supported video file for a thumbnail")
            return self._send_file(thumbnail(source), cache=True)

        if path == "/api/library":
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            kind = (q.get("kind") or ["image"])[0]
            if kind not in Store.LIBRARY_EXTS:
                raise ValueError(
                    f"unknown library kind {kind!r} "
                    f"(expected {', '.join(sorted(Store.LIBRARY_EXTS))})"
                )
            items = ctx.store.library(kind=kind)
            # "images" is kept alongside "items" so an older cached page keeps
            # working after a reload lands mid-session.
            return self._send_json({"items": items, "images": items})

        if path == "/api/status":
            return self._send_json(ctx.orch.status())

        if path == "/api/archive":
            folder = ctx.archive_dir()
            try:
                projects = archiving.list_archived(folder) if folder else []
            except PermissionError as err:
                if archiving.macos_blocked(err):
                    return self._macos_blocked(folder)
                raise
            return self._send_json({"archiveDir": str(folder or ""), "projects": projects})

        if path == "/api/system-load":
            from .hardware import system_load
            return self._send_json(system_load())

        return self._err(404, "unknown endpoint")

    # -- API: POST ------------------------------------------------------- #

    def _api_post(self, path: str) -> None:
        ctx = self.ctx

        overlay_settings = re.fullmatch(r"/api/boards/([^/]+)/global-overlay", path)
        if overlay_settings:
            slug = overlay_settings.group(1)
            args = self._read_json() or {}
            overlay = None
            if args.get("remove") is not True:
                mode = args.get("mode", "full")
                if mode not in ("full", "green"):
                    raise ValueError("Global overlay mode must be full or green")
                path = self._resolve_within(ctx.data_dir, args.get("path") or "")
                if path is None or not path.is_file() or path.suffix.lower() not in {".mp4", ".mov", ".m4v", ".webm", ".mkv"}:
                    raise ValueError("Choose an existing Storyboard video")
                rel = path.relative_to(ctx.data_dir.resolve()).as_posix()
                overlay = {"path": rel, "url": "/media/" + rel, "label": path.name, "mode": mode}
                # Only when on, so cuts made without it stay up to date.
                if args.get("fullSize") is True:
                    overlay["fullSize"] = True
                if mode == "green":
                    overlay["tolerance"] = green_key.tolerance(args.get("tolerance"))
                    if pip := floating_pip.settings(args.get("pip")):
                        overlay["pip"] = pip
            with scene_versions.LOCK:
                board = ctx.store.load(slug)
                settings = board.setdefault("assembly", {})
                if overlay is None:
                    settings.pop("globalOverlay", None)
                else:
                    settings["globalOverlay"] = overlay
                ctx.store.save(slug, board)
            return self._send_json({"globalOverlay": overlay})

        preview = re.fullmatch(r"/api/boards/([^/]+)/shots/([^/]+)/composite-preview", path)
        if preview:
            from .composite_preview import render
            slug, shot_id = preview.groups()
            board = ctx.store.load(slug)
            args = self._read_json() or {}
            for number, shot in enumerate(board["shots"], 1):
                if shot["id"] == urllib.parse.unquote(shot_id):
                    break
            else:
                return self._err(404, "Unknown shot")
            clip = assembly.shot_clip(ctx.store.project_dir(slug) / "shots" / f"{number:02d}", shot)
            if clip is None:
                return self._err(404, "Render the scene before previewing an overlay")
            rel = args.get("overlay_path") or next(
                (r["path"] for r in shot.get("referenceImages", []) if r.get("path")), "")
            plate = self._resolve_within(ctx.data_dir, rel)
            if plate is None or not plate.is_file():
                return self._err(404, "Supply an uploaded image or video overlay_path")
            saved = (board.get("assembly") or {}).get("globalOverlay") or {}
            if args.get("tolerance") is None:
                args["tolerance"] = saved.get("tolerance")
            if args.get("pip") is None:
                args["pip"] = saved.get("pip")
            return self._send_json(render(clip, plate, float(shot.get("trimIn") or 0), args))

        if path == "/api/boards":
            payload = self._read_json()
            if payload.get("board"):
                slug, board = ctx.store.import_board(
                    payload["board"], name=payload.get("name")
                )
            else:
                slug, board = ctx.store.create(payload.get("name") or "Untitled storyboard")
                # The store's own default (8) is a draft step count for the
                # full model; start a new board at what this engine renders
                # finals with (20 on h3.c).
                cap = ctx.backend.capability("ref2va")
                steps = int(getattr(cap, "default_steps", 0) or 0)
                if steps and board["defaults"].get("steps") != steps:
                    board["defaults"]["steps"] = steps
                    board = ctx.store.save(slug, board)
            return self._send_json({"slug": slug, "board": board}, 201)

        m = re.fullmatch(r"/api/boards/([^/]+)/video-scenes/(preview|create)", path)
        if m:
            from . import video_scene_import
            slug, action = m.groups()
            board = ctx.store.load(slug)
            engine = (board.get("defaults") or {}).get("model", "ref2va")
            if engine in ("wan-i2v", "ltx-2.5", "krea2-still"):
                raise ValueError("Importing video scenes requires the MiniMax H3 video engine")
            cap = ctx.backend.capability("ref2va")
            if not cap or not cap.available:
                raise ValueError("The MiniMax H3 reference-video model is not available")
            payload = self._read_json() or {}
            busy = lambda: ctx.orch.busy or ctx.orch.stills_busy
            if action == "preview":
                return self._send_events(lambda emit: video_scene_import.plan_import(
                    ctx.store, slug, payload, cap.frame_rule, emit))
            return self._send_events(lambda emit: video_scene_import.create_scenes(
                ctx.store, slug, payload, cap.frame_rule, emit, busy))

        m = re.fullmatch(r"/api/boards/([^/]+)/shots", path)
        if m:
            slug = m.group(1)
            board = ctx.store.load(slug)
            shot = default_shot(board.get("defaults"))
            payload = self._read_json() or {}
            shot.update({k: v for k, v in payload.items() if k in shot})
            board["shots"].append(shot)
            ctx.store.save(slug, board)
            return self._send_json({"slug": slug, "board": board, "shot": shot}, 201)

        m = re.fullmatch(r"/api/boards/([^/]+)/rename", path)
        if m:
            payload = self._read_json() or {}
            # A rename moves the project folder, and the orchestrator is
            # holding paths into it — so it waits until the queue is idle
            # rather than pulling the folder out from under a running render.
            if ctx.orch.busy:
                return self._send_json(
                    {"error": "A render is running. Stop it, or wait for it "
                              "to finish, before renaming the project."},
                    409,
                )
            new_slug, board = ctx.store.rename(m.group(1), payload.get("name") or "")
            return self._send_json({"slug": new_slug, "board": board})

        m = re.fullmatch(r"/api/boards/([^/]+)/(files|folders)", path)
        if m:
            slug = m.group(1)
            if not ctx.store.board_path(slug).exists():
                raise FileNotFoundError(f"no storyboard {slug}")
            payload = self._read_json() or {}
            folder = ctx.store.project_dir(slug)
            if m.group(2) == "folders":
                return self._send_json(project_files.make_folder(folder, payload.get("path")), 201)
            try:
                done = project_files.write_text(folder, payload.get("path"), payload.get("content"),
                                                overwrite=payload.get("overwrite") is True)
            except FileExistsError as exc:
                return self._err(409, str(exc))
            return self._send_json(done, 201)

        m = re.fullmatch(r"/api/boards/([^/]+)/(refs|overlay-video)", path)
        if m:
            return self._upload_ref(m.group(1), overlay=m.group(2) == "overlay-video")

        m = re.fullmatch(r"/api/boards/([^/]+)/refs/adopt", path)
        if m:
            payload = self._read_json()
            rel = payload.get("path")
            if not rel:
                raise ValueError("path is required")
            return self._send_json(ctx.store.adopt(m.group(1), rel, payload.get("name") or ""), 201)

        m = re.fullmatch(r"/api/boards/([^/]+)/shots/([^/]+)/dub", path)
        if m:
            return self._dub(m.group(1), m.group(2))

        m = re.fullmatch(r"/api/boards/([^/]+)/soundtrack", path)
        if m:
            return self._generate_soundtrack(m.group(1))

        m = re.fullmatch(r"/api/boards/([^/]+)/shots/([^/]+)/lock", path)
        if m:
            return self._set_locked(m.group(1), m.group(2), bool((self._read_json() or {}).get("locked")))

        m = re.fullmatch(r"/api/boards/([^/]+)/lock-all", path)
        if m:
            return self._set_all_locked(m.group(1), bool((self._read_json() or {}).get("locked")))

        m = re.fullmatch(r"/api/boards/([^/]+)/swap-shots", path)
        if m:
            return self._swap_shots(m.group(1), self._read_json() or {})

        m = re.fullmatch(r"/api/boards/([^/]+)/arrange-shots", path)
        if m:
            return self._arrange_shots(m.group(1), self._read_json() or {})

        m = re.fullmatch(r"/api/boards/([^/]+)/insert-shots", path)
        if m:
            return self._insert_shots(m.group(1), self._read_json() or {})

        m = re.fullmatch(r"/api/boards/([^/]+)/shots/([^/]+)/accept", path)
        if m:
            return self._accept_take(m.group(1), m.group(2))

        # "Accept anyway" on a take flagged for review (not the same as
        # /accept above, which vouches for a clip against board edits).
        m = re.fullmatch(r"/api/boards/([^/]+)/shots/([^/]+)/accept-review", path)
        if m:
            return self._send_json(ctx.orch.accept_review(m.group(1), m.group(2)))

        if path == "/api/render-preview":
            from .backends.vpipe_backend import (
                SKETCH_STYLE_PREFIX, _clones_voice, _effective_video_model, dialogue_warning,
                _reference_bindings, _resolved_prompt, _speaks_line_aloud,
            )
            payload = self._read_json() or {}
            board, shot = payload["board"], payload["shot"]
            model, automatic_reason = _effective_video_model(shot, board)
            from . import h3_inputs
            transformer, fallback = model, ""
            if getattr(ctx.backend, "id", "") == "h3c" and model == "ref2va":
                transformer, fallback = h3_inputs.route(shot, board)
            prompt_shot = h3_inputs.prompt_inputs(shot, transformer)
            refs = _reference_bindings(prompt_shot, board, model)
            cap = ctx.backend.capability(model)
            audio = bool(cap and cap.supports_audio and not ((board.get("defaults") or {}).get("draft") and (board.get("defaults") or {}).get("sketch")))
            warnings = []
            if fallback:
                warnings.append(fallback)
            if audio and (warning := dialogue_warning(shot, board, model)):
                warnings.append(warning)
            if automatic_reason:
                warnings.append(automatic_reason[0].upper() + automatic_reason[1:] + ".")
            clones = audio and _clones_voice(shot, board, model)
            speaks = audio and _speaks_line_aloud(shot, board, model)
            if shot.get("dialogueSource") == "native" and not audio:
                warnings.append("This video engine generates silent video; native dialogue will not be spoken.")
            if clones:
                source = "H3 native speech (cloned voice)"
            elif speaks:
                source = "H3 native speech (improvised voice)"
            elif not audio:
                source = "No generated audio"
            else:
                source = "Dialogue-window recording"
            prompt = _resolved_prompt(prompt_shot, board, with_audio=audio, model=model)
            if (board.get("defaults") or {}).get("draft") and (board.get("defaults") or {}).get("sketch"):
                prompt = f"{SKETCH_STYLE_PREFIX} {prompt}"
            return self._send_json({"prompt": prompt,
                "model": transformer, "dialogueSource": source,
                "references": [{k: v for k, v in r.items() if k != "ref"} for r in refs],
                "warnings": warnings})

        m = re.fullmatch(r"/api/boards/([^/]+)/filter-preview", path)
        if m:
            return self._filter_preview(m.group(1))

        if path == "/api/length-estimate":
            from .backends.vpipe_backend import _effective_video_model
            from .length_estimate import estimate
            payload = self._read_json() or {}
            slug, shot_id = payload.get("slug"), payload.get("shotId")
            if not slug or not shot_id:
                raise ValueError("slug and shotId are required")
            board = ctx.store.load(slug)
            idx = next((i for i, s in enumerate(board["shots"]) if s["id"] == shot_id), None)
            if idx is None:
                raise FileNotFoundError(f"no shot {shot_id} in {slug}")
            # The editor may be ahead of the autosave; time what is on screen.
            shot = dict(board["shots"][idx])
            for key in ("prompt", "dialogue", "dialogueStyle"):
                if isinstance(payload.get(key), str):
                    shot[key] = payload[key]
            if "dialogueAt" in payload:
                shot["dialogueAt"] = payload["dialogueAt"]
            service = ctx.llm(payload.get("service") or board.get("defaults", {}).get("llm"))
            ok, why = service.health()
            if not ok:
                raise RuntimeError(f"{service.label}: {why}")
            model, _ = _effective_video_model(shot, board)
            cap = ctx.backend.capability(model)
            return self._send_json(estimate(
                service, shot,
                frame_rule=cap.frame_rule if cap else None,
                shot_dir=ctx.data_dir / ctx.store.shot_rel_dir(slug, idx + 1),
                h3=model in ("ref2va", "fl2va"),
            ))

        if path == "/api/rewrite":
            payload = self._read_json() or {}
            slug = payload.get("slug")
            shot_id = payload.get("shotId")
            field = payload.get("field")
            if not slug:
                raise ValueError("slug is required")
            if not shot_id and field not in (
                "sceneDescription", "renderStyle", "soundscape", "soundtrackPrompt"
            ):
                raise ValueError(
                    "shotId, or field ('sceneDescription', 'renderStyle', 'soundscape' "
                    "or 'soundtrackPrompt'), is required"
                )

            board = ctx.store.load(slug)
            service = ctx.llm(payload.get("service") or board.get("defaults", {}).get("llm"))

            research_meta = None
            if shot_id and field == "dialogue":
                shot = next((s for s in board["shots"] if s["id"] == shot_id), None)
                if shot is None:
                    raise FileNotFoundError(f"no shot {shot_id} in {slug}")
                # The picker may have changed moments before the autosave. Its
                # explicit value wins for this proposal without mutating disk.
                rewrite_shot = dict(shot)
                if isinstance(payload.get("speakerId"), str):
                    rewrite_shot["speakerId"] = payload["speakerId"]
                speaker = speaker_for(rewrite_shot, board)
                if speaker is None:
                    raise ValueError(
                        "Choose which cast character speaks before rewriting dialogue."
                    )
                text = payload.get("text")
                if text is None:
                    text = shot.get("dialogue") or ""

                name = str(speaker.get("name") or "").strip()
                search_url = ctx.search_url()
                if not search_url:
                    raise RuntimeError(
                        "Dialogue rewriting requires Web search. Configure its "
                        "URL in Settings so the character can be researched first."
                    )
                query = (
                    f'"{name}" character speech patterns dialogue vocabulary '
                    "personality mannerisms"
                ) if name else ""
                results = research_character(search_url, name, limit=5) if query else []
                idx = board["shots"].index(shot)
                neighbor_lines = []
                for label, other in (("Before", board["shots"][idx - 1] if idx else None),
                                     ("After", board["shots"][idx + 1] if idx + 1 < len(board["shots"]) else None)):
                    line = ((other or {}).get("dialogue") or "").strip()
                    if line:
                        who = (speaker_for(other, board) or {}).get("name") or "Someone"
                        neighbor_lines.append(f"{label} — {who}: {line}")
                proposal = rewrite_dialogue(
                    service,
                    text,
                    speaker=speaker,
                    shot_prompt=shot.get("prompt") or "",
                    scene=board.get("sceneDescription") or "",
                    dialogue_style=shot.get("dialogueStyle") or "",
                    duration_seconds=(shot.get("frames") or 0) / 24,
                    research=format_search_results(results) if query else "",
                    neighbor_lines=neighbor_lines,
                )
                research_meta = {
                    "attempted": True,
                    "query": query,
                    "sources": len(results),
                    "speaker": name,
                }
            elif shot_id and field == "soundNote":
                shot = next((s for s in board["shots"] if s["id"] == shot_id), None)
                if shot is None:
                    raise FileNotFoundError(f"no shot {shot_id} in {slug}")

                text = payload.get("text")
                if text is None:
                    text = shot.get("soundNote") or ""

                # Give the model both scene layers. Sound accents are additional
                # local background sounds, so the shared Background sound effects are an
                # explicit exclusion list rather than something to rewrite.
                proposal = rewrite_prompt(
                    service,
                    text,
                    scene=board.get("sceneDescription") or "",
                    soundscape=board.get("soundscape") or "",
                    context=shot.get("prompt") or "",
                    context_label=(
                        "This shot's own prompt, already written elsewhere. Use "
                        "its location and moment to find additional local "
                        "background sounds, but do not repeat the prompt or turn "
                        "foreground action into sound effects:"
                    ),
                    dialogue=_dialogue_context(shot, board),
                    duration_seconds=(shot.get("frames") or 0) / 24 or None,
                    kind="soundNote",
                )
            elif shot_id:
                shots = board["shots"]
                shot_idx = next(
                    (i for i, s in enumerate(shots) if s["id"] == shot_id), None
                )
                if shot_idx is None:
                    raise FileNotFoundError(f"no shot {shot_id} in {slug}")
                shot = shots[shot_idx]

                # The text is taken from the request, not from the stored shot:
                # the user may not have saved the words they just typed.
                text = payload.get("text")
                if text is None:
                    text = shot.get("prompt") or ""

                cap = next(
                    (c for c in ctx.backend.capabilities() if c.id == shot.get("model")),
                    None,
                )
                still = bool(cap and cap.kind == "image")
                wanted = set(shot.get("characterIds") or [])
                cast = [c for c in (board.get("characters") or []) if c.get("id") in wanted]

                # Adjacent shots, for continuity only -- see build_user_message.
                # Board order is story order, so the shot immediately before
                # and after this one in the list are its neighbours.
                def _neighbor(s: dict | None) -> dict[str, str] | None:
                    return {"title": s.get("title") or "", "prompt": s.get("prompt") or ""} if s else None

                previous_shot = _neighbor(shots[shot_idx - 1] if shot_idx > 0 else None)
                next_shot = _neighbor(shots[shot_idx + 1] if shot_idx + 1 < len(shots) else None)

                proposal = rewrite_prompt(
                    service,
                    text,
                    scene=board.get("sceneDescription") or "",
                    previous_shot=previous_shot,
                    next_shot=next_shot,
                    characters=cast,
                    reference_images=_rewrite_reference_images(
                        shot, cast, board.get("styleRefs")
                    ),
                    reference_files=_materialize_rewrite_images(
                        ctx.data_dir,
                        _rewrite_reference_images(
                            shot, cast, board.get("styleRefs")
                        ),
                    ),
                    # A still has no length or soundtrack to stay consistent with.
                    dialogue="" if still else _dialogue_context(shot, board),
                    duration_seconds=None if still else (shot.get("frames") or 0) / 24 or None,
                    shot_sound="" if still else " ".join(filter(None, (
                        (board.get("soundscape") or "").strip()
                        if board.get("soundscapeInShots", True) else "",
                        (shot.get("soundNote") or "").strip(),
                    ))),
                    kind="still" if still else "shot",
                )
            elif field == "sceneDescription":
                # No cast context here: the scene description is the
                # surroundings only, and each character already has its own
                # separate description — repeating them here would tempt the
                # model into describing people, which this field is not for.
                text = payload.get("text")
                if text is None:
                    text = board.get("sceneDescription") or ""

                proposal = rewrite_prompt(
                    service,
                    text,
                    reference_images=_rewrite_reference_images(
                        None, [], board.get("styleRefs")
                    ),
                    reference_files=_materialize_rewrite_images(
                        ctx.data_dir,
                        _rewrite_reference_images(
                            None, [], board.get("styleRefs")
                        ),
                    ),
                    outline=board_outline(board),
                    kind="scene",
                )
            elif field == "renderStyle":
                # The look only. The scene description goes along as context so
                # the style fits the place, with the style references as visual
                # constraints; the model is told not to repeat either.
                text = payload.get("text")
                if text is None:
                    text = board.get("renderStyle") or ""
                refs = _rewrite_reference_images(None, [], board.get("styleRefs"))
                proposal = rewrite_prompt(
                    service,
                    text,
                    scene=board.get("sceneDescription") or "",
                    reference_images=refs,
                    reference_files=_materialize_rewrite_images(ctx.data_dir, refs),
                    outline=board_outline(board),
                    kind="renderStyle",
                )
            elif field == "soundtrackPrompt":
                text = payload.get("text")
                if text is None:
                    text = (board.get("soundtrack") or {}).get("prompt") or ""
                proposal = rewrite_prompt(
                    service,
                    text,
                    scene=board.get("sceneDescription") or "",
                    outline=board_outline(board),
                    kind="soundtrack",
                )
            else:  # field == "soundscape"
                text = payload.get("text")
                if text is None:
                    text = board.get("soundscape") or ""

                proposal = rewrite_prompt(
                    service,
                    text,
                    scene=board.get("sceneDescription") or "",
                    outline=board_outline(board),
                    kind="soundscape",
                )

            response = {
                "text": proposal, "service": service.label, "model": service.model
            }
            if research_meta is not None:
                response["research"] = research_meta
            return self._send_json(response)

        if path == "/api/chat":
            payload = self._read_json() or {}
            slug = payload.get("slug")
            if not slug:
                raise ValueError("slug is required")
            board = ctx.store.load(slug)
            service = ctx.llm(
                payload.get("service") or (board.get("defaults") or {}).get("llm")
            )
            # The AD's own thinking level, for this request only: how hard to
            # reason suits a quick edit and a whole-board review differently,
            # and the service's setting is one level for everything. Empty
            # keeps the service's.
            thinking = str(payload.get("thinking") or "")
            if thinking:
                if thinking not in THINKING_LEVELS:
                    raise ValueError(f"thinking must be one of {', '.join(THINKING_LEVELS)}")
                service = copy.copy(service)
                service.thinking = thinking

            def run(on_event=None):
                # "Draft it, review it, adjust it until it matches": spotted
                # in code, not left to the model, and answered with a Start
                # card — the loop spends GPU time, so it is never silent.
                refine = refining.parse_refine_request(
                    payload.get("message") or "", board, payload.get("selectedShotId"))
                if refine is not None:
                    checks = []
                    if "error" not in refine:
                        # Written now so the user can fix them before any GPU
                        # time is spent; a model failure just leaves it to the run.
                        checks = refining.draft_checklist(
                            service, ctx.data_dir,
                            next(s for s in board["shots"] if s["id"] == refine["shotId"]),
                            board, refine["requirement"], on_event, getattr(ctx.backend, "id", "h3c"))
                    return {**refining.refine_reply(refine, board, checks),
                            "service": service.label, "model": service.model}
                return storyboard_chat(
                    service,
                    board,
                    payload.get("message") or "",
                    history=payload.get("history") or [],
                    selected_id=payload.get("selectedShotId"),
                    search_url=ctx.search_url(),
                    data_dir=ctx.data_dir,
                    timings=ctx.orch.timings,
                    memory_path=ctx.store.project_dir(slug) / AD_MEMORY_FILE,
                    slug=slug,
                    other_boards=[b for b in ctx.store.list_boards() if b["slug"] != slug],
                    load_board=ctx.store.load,
                    on_event=on_event,
                    project_dir=ctx.store.project_dir(slug),
                    backend_id=getattr(ctx.backend, "id", "h3c"),
                )
            # Keep chat registered through its final response write. A restart
            # can otherwise cut off a streamed reply while the model is thinking.
            with ctx.chat_lock:
                if ctx.restart_requested:
                    return self._err(503, "Storyboard is restarting. Try the chat again in a moment.")
                ctx.active_chats += 1
            try:
                if payload.get("stream"):
                    return self._send_events(run)
                return self._send_json(run())
            finally:
                with ctx.chat_lock:
                    ctx.active_chats -= 1

        if path == "/api/describe-character":
            payload = self._read_json() or {}
            image_rel = payload.get("image")
            if not image_rel:
                raise ValueError("image is required")

            image = self._resolve_within(ctx.data_dir, image_rel)
            if image is None or not image.is_file():
                raise FileNotFoundError(f"no such reference image: {image_rel}")
            ctype, _ = mimetypes.guess_type(str(image))
            if not (ctype or "").startswith("image/"):
                raise ValueError("the selected reference is not an image")

            voice = None
            voice_rel = payload.get("voice")
            if voice_rel:
                voice = self._resolve_within(ctx.data_dir, voice_rel)
                vtype, _ = mimetypes.guess_type(str(voice or voice_rel))
                if voice is None or not voice.is_file():
                    raise FileNotFoundError(f"no such reference voice: {voice_rel}")
                if not (vtype or "").startswith("audio/"):
                    raise ValueError("the selected reference voice is not audio")

            service = ctx.llm(payload.get("service") or ctx.default_llm)
            proposal = describe_character(
                service,
                image,
                voice=voice,
                name=payload.get("name") or "",
                current=payload.get("description") or "",
            )
            return self._send_json(
                {
                    # Keep ``text`` as the character-only value for older
                    # clients; named fields carry the new split result.
                    "text": proposal["character"],
                    "character": proposal["character"],
                    "environment": proposal["environment"],
                    "service": service.label,
                    "model": service.model,
                }
            )

        if path == "/api/transcribe":
            return self._transcribe()

        if path == "/api/render":
            payload = self._read_json()
            slug = payload.get("slug")
            if not slug:
                raise ValueError("slug is required")
            if isinstance(payload.get("board"), dict):
                self._save_from_page(slug, payload["board"])
            return self._send_json(ctx.orch.start(slug, payload.get("shotIds")))

        if path in ('/api/recreation/plan','/api/recreation/prepare'):
            from . import recreation_workflow
            payload=self._read_json() or {};slug=payload.get('slug')
            if not slug:raise ValueError('slug is required')
            if path.endswith('/plan'):
                return self._send_json(recreation_workflow.plan(ctx.store.load(slug)))
            if ctx.orch.busy or ctx.orch.stills_busy:
                return self._err(409,'Wait for the current render to finish before preparing a reference recreation')
            if isinstance(payload.get('board'),dict):self._save_from_page(slug,payload['board'])
            result=recreation_workflow.prepare(ctx.store,slug,payload.get('adapter','akatz'),payload.get('steps',8),payload.get('protectSource') is True)
            if payload.get('render') is True:result['status']=ctx.orch.start(slug)
            return self._send_json(result)

        if path == "/api/refine":
            payload = self._read_json() or {}
            slug, shot_id = payload.get("slug"), payload.get("shotId")
            if not slug or not shot_id:
                raise ValueError("slug and shotId are required")
            if isinstance(payload.get("board"), dict):
                self._save_from_page(slug, payload["board"])
            service = ctx.llm(
                payload.get("service")
                or (ctx.store.load(slug).get("defaults") or {}).get("llm"))
            ok, why = service.health()
            if not ok:
                raise RuntimeError(why)
            thinking = str(payload.get("thinking") or "none")
            if thinking not in THINKING_LEVELS:
                raise ValueError(f"thinking must be one of {', '.join(THINKING_LEVELS)}")
            service = copy.copy(service)
            service.thinking = thinking
            reviewer = refining.Reviewer(service, ctx.data_dir,
                                         str(payload.get("requirement") or "")[:1500], getattr(ctx.backend, "id", "h3c"))
            return self._send_json(ctx.orch.start_refine(
                slug, shot_id, reviewer,
                requirement=reviewer.requirement,
                checks=payload.get("checks") if isinstance(payload.get("checks"), list) else None,
                max_attempts=int(payload.get("maxAttempts") or refining.DEFAULT_ATTEMPTS),
                pass_percent=int(payload.get("passPercent") or refining.DEFAULT_PASS_PERCENT),
                draft=payload.get("draft") is not False))

        if path == "/api/render-seeds":
            payload = self._read_json() or {}
            slug, shot_id = payload.get("slug"), payload.get("shotId")
            if not slug or not shot_id:
                raise ValueError("slug and shotId are required")
            if isinstance(payload.get("board"), dict):
                self._save_from_page(slug, payload["board"])
            return self._send_json(ctx.orch.start_seed_sweep(
                slug, shot_id, int(payload.get("count") or 4), payload.get("seeds")))

        m = re.fullmatch(r"/api/boards/([^/]+)/shots/([^/]+)/versions/([^/]+)/use", path)
        if m:
            slug, shot_id, key = m.groups()
            if ctx.orch.uses(slug):
                return self._err(409, "Wait for the current render to finish.")
            board = scene_versions.use(ctx.store, slug, shot_id, key)
            # A scene linked to this one may have a version for its new last frame.
            board, switched = scene_versions.sync(ctx.store, slug, board)
            ctx.orch.forget_runs(slug, [shot_id, *switched])
            return self._send_json({
                "slug": slug, "board": board, "stale": self._staleness(slug, board),
                "switched": {s["id"]: {k: s.get(k) for k in (*scene_versions.FIELDS, *(
                                 ("steps", "seed", "model") if s["id"] == shot_id else ()))}
                             for s in board["shots"] if s["id"] == shot_id or s["id"] in switched}})

        m = re.fullmatch(r"/api/boards/([^/]+)/shots/([^/]+)/seed-takes/(\d+)/adopt", path)
        if m:
            board = ctx.orch.adopt_seed_take(m.group(1), m.group(2), int(m.group(3)))
            return self._send_json({"slug": m.group(1), "board": board,
                                    "stale": self._staleness(m.group(1), board)})

        if path == "/api/prepare-dialogue":
            payload = self._read_json() or {}
            if not payload.get("slug"):
                raise ValueError("slug is required")
            return self._send_json(ctx.orch.start_dialogue(payload["slug"]))

        if path == "/api/render-batch":
            payload = self._read_json()
            slugs = payload.get("slugs")
            if not isinstance(slugs, list) or not slugs:
                raise ValueError("slugs (a non-empty list) is required")
            return self._send_json(ctx.orch.start_project_batch(slugs))

        if path == "/api/stills":
            payload = self._read_json()
            slug = payload.get("slug")
            shot_id = payload.get("shotId")
            if not slug or not shot_id:
                raise ValueError("slug and shotId are required")
            # A generic "the start of this shot" means nothing to a model
            # with no sense of time — asking the configured rewrite model to
            # describe what the shot's own prompt shows at its opening instant
            # gives Create Stills something concrete to render. Best-effort:
            # create_stills() falls back to a generic "start of this shot"
            # hint when this comes back empty (no service configured, or it
            # errored) rather than blocking the button on it.
            board = ctx.store.load(slug)
            shot = next((s for s in board.get("shots") or [] if s["id"] == shot_id), None)
            phase_prompts = {}
            if shot is not None:
                service = ctx.llm((board.get("defaults") or {}).get("llm"))
                phase_prompts = describe_still_phases(service, shot.get("prompt") or "")
            return self._send_json(ctx.orch.create_stills(slug, shot_id, phase_prompts))

        if path == "/api/character-image":
            payload = self._read_json() or {}
            if not payload.get("slug"):
                raise ValueError("slug is required")
            return self._send_json(ctx.orch.create_character_image(
                payload["slug"], payload.get("name") or "", payload.get("description") or "",
                payload.get("kind") or "character"))

        if path == "/api/stop":
            return self._send_json(ctx.orch.stop())

        if path == "/api/services/start":
            payload = self._read_json() or {}
            return self._send_json(local_services.start(
                ctx.ui_root, str(payload.get("group") or ""), str(payload.get("id") or "")))

        if path == "/api/assemble":
            return self._assemble()

        if path in ("/api/archive/plan", "/api/archive/project", "/api/archive/restore"):
            try:
                return self._archive(path)
            except PermissionError as err:
                if archiving.macos_blocked(err):
                    return self._macos_blocked(ctx.archive_dir())
                raise

        if path == "/api/archive/allow-access":
            # Opens windows on this Mac, so only a browser on this Mac may ask.
            # A local browser reaches the server from one of the Mac's own
            # addresses, so its address equals the one it connected to.
            if self.client_address[0] != self.connection.getsockname()[0]:
                return self._err(403, "Open Storyboard in a browser on the Mac running it to do this.")
            app = archiving.open_access_settings()
            return self._send_json({"ok": True, "app": app})

        if path == "/api/server-settings":
            payload = self._read_json() or {}
            if not {"dataDir", "searchUrl", "mfluxModel", "llmKey", "backend", "archiveDir"} & set(payload):
                raise ValueError("nothing to save")
            if "llmKey" in payload:
                forget_llm_health()
            cfg = ctx.ui_root / SERVER_CONFIG_NAME
            doc: dict[str, Any] = {}
            if cfg.exists():
                try:
                    doc = json.loads(cfg.read_text())
                except (OSError, json.JSONDecodeError):
                    doc = {}
            result: dict[str, Any] = {"ok": True}
            if "dataDir" in payload:
                raw = (payload.get("dataDir") or "").strip()
                if not raw:
                    raise ValueError("dataDir is required")
                target = Path(raw).expanduser()
                if not target.is_absolute():
                    raise ValueError("dataDir must be an absolute path")
                try:
                    target.mkdir(parents=True, exist_ok=True)
                except OSError as exc:
                    raise ValueError(f"cannot use that folder: {exc}") from exc
                doc["dataDir"] = str(target)
                result.update({
                    "dataDir": str(target),
                    "active": str(target) == str(ctx.data_dir),
                    "overridden": ctx.data_dir_source in ("cli", "env"),
                })
            if "archiveDir" in payload:
                raw = (payload.get("archiveDir") or "").strip()
                if raw:
                    target = archiving.check_folder(Path(raw), ctx.data_dir)
                    try:
                        target.mkdir(parents=True, exist_ok=True)
                    except OSError as exc:
                        raise ValueError(f"cannot use that folder: {exc}") from exc
                    raw = str(target)
                doc["archiveDir"] = raw
                result["archiveDir"] = raw
            if "backend" in payload:
                # Read once at startup (see __main__), so it takes effect on
                # the restart the client asks for next. comfyui is left out:
                # it is a scaffold, not a working engine.
                choice = str(payload.get("backend") or "")
                if choice not in ("vpipe", "h3c"):
                    raise ValueError("backend must be 'vpipe' or 'h3c'")
                doc["backend"] = choice
                result.update({
                    "backend": choice,
                    # --backend / SBV_BACKEND outrank the config file.
                    "overridden": bool(os.environ.get("SBV_BACKEND")),
                })
            if "searchUrl" in payload:
                # Optional and blank by default — an empty string disables
                # web search again rather than being rejected as invalid.
                raw = (payload.get("searchUrl") or "").strip()
                if raw and not re.match(r"^https?://", raw):
                    raise ValueError("searchUrl must start with http:// or https://")
                doc["searchUrl"] = raw
                result["searchUrl"] = raw
            if "mfluxModel" in payload:
                # {"engine": id, "model": repo or absolute folder, "" = automatic}
                choice = payload.get("mfluxModel") or {}
                engine_id = str(choice.get("engine") or "")
                model = str(choice.get("model") or "").strip()
                mflux = getattr(ctx.backend, "mflux", None)
                if mflux is None or not mflux.valid_choice(engine_id, model):
                    raise ValueError(
                        "not a downloaded model for that engine (pick one from "
                        "the list, or an absolute path to a model folder)"
                    )
                models = doc.get("mfluxModels")
                models = models if isinstance(models, dict) else {}
                if model:
                    models[engine_id] = model
                else:
                    models.pop(engine_id, None)
                doc["mfluxModels"] = models
            if "llmKey" in payload:
                # {"service": id, "key": "..."}; "" removes the saved key.
                choice = payload.get("llmKey") or {}
                sid = str(choice.get("service") or "")
                key = str(choice.get("key") or "").strip()
                svc = ctx.llm_services().get(sid)
                if svc is None or not svc.supports_key:
                    raise ValueError(f"no prompt-rewriting service {sid!r} takes an API key")
                keys = doc.get("llmKeys")
                keys = keys if isinstance(keys, dict) else {}
                if key:
                    keys[sid] = key
                else:
                    keys.pop(sid, None)
                doc["llmKeys"] = keys
            tmp = cfg.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(doc, indent=2) + "\n")
            # It can hold API keys now: readable by this user only.
            os.chmod(tmp, 0o600)
            tmp.replace(cfg)
            if "llmKey" in payload:
                # Status only, read back after the write -- never the key.
                result["llm"] = llm_services_json(ctx)
            if "mfluxModel" in payload:
                # after the write: describe() reads the saved choice back
                result["mflux"] = ctx.backend.mflux.describe()
            return self._send_json(result)

        if path == "/api/llm-services":
            payload = self._read_json() or {}
            services = payload.get("services")
            if not isinstance(services, list):
                raise ValueError("services must be a list")
            forget_llm_health()
            existing = {str(e.get("id")): e for e in load_llm_config(ctx.ui_root)
                        if isinstance(e, dict)}
            clean = []
            ids = set()
            for item in services:
                if not isinstance(item, dict):
                    raise ValueError("each service must be an object")
                sid = re.sub(r"[^a-zA-Z0-9_-]+", "-", str(item.get("id") or "").strip()).strip("-")
                kind = str(item.get("kind") or "")
                if not sid or sid == "none" or sid in ids:
                    raise ValueError("service IDs must be unique and cannot be 'none'")
                if kind not in LLM_KINDS:
                    raise ValueError(f"unknown service type {kind!r}")
                if not str(item.get("url") or "").startswith(("http://", "https://")):
                    raise ValueError("service URL must start with http:// or https://")
                ids.add(sid)
                # Start from the saved entry so fields the form doesn't show
                # (numCtx, apiKeyEnv, an inline apiKey) survive an edit.
                entry = dict(existing.get(sid, {}))
                entry.update({"id": sid, "label": str(item.get("label") or sid), "kind": kind,
                              "url": str(item["url"]), "model": str(item.get("model") or "")})
                entry["requiresKey"] = bool(item.get("requiresKey"))
                if "thinking" in item:
                    thinking = str(item.get("thinking") or "none")
                    if thinking not in THINKING_LEVELS:
                        raise ValueError(f"thinking must be one of {', '.join(THINKING_LEVELS)}")
                    entry["thinking"] = thinking
                if "numCtx" in item:
                    try:
                        num_ctx = int(item["numCtx"])
                    except (TypeError, ValueError):
                        raise ValueError("numCtx must be a whole number of tokens") from None
                    if not 1024 <= num_ctx <= 1048576:
                        raise ValueError("numCtx must be between 1024 and 1048576 tokens")
                    entry["numCtx"] = num_ctx
                clean.append(entry)
            config = ctx.ui_root / "llm-services.json"
            tmp = config.with_suffix(".json.tmp")
            tmp.write_text(json.dumps({"services": clean}, indent=2) + "\n")
            os.chmod(tmp, 0o600)
            tmp.replace(config)
            # Keys remain in the existing gitignored, mode-0600 local config.
            settings_path = ctx.ui_root / SERVER_CONFIG_NAME
            try:
                local = json.loads(settings_path.read_text())
            except (OSError, json.JSONDecodeError):
                local = {}
            keys = local.get("llmKeys") if isinstance(local.get("llmKeys"), dict) else {}
            local["llmKeys"] = {k: v for k, v in keys.items() if k in ids}
            settings_tmp = settings_path.with_suffix(".json.tmp")
            settings_tmp.write_text(json.dumps(local, indent=2) + "\n")
            os.chmod(settings_tmp, 0o600)
            settings_tmp.replace(settings_path)
            return self._send_json({"ok": True, "llm": llm_services_json(ctx),
                                    "configs": [{k: v for k, v in e.items() if k != "apiKey"}
                                                for e in clean]})

        if path == "/api/mflux-engines":
            mflux = getattr(ctx.backend, "mflux", None)
            if mflux is None:
                raise ValueError("this backend has no mflux still engines")
            payload = self._read_json() or {}
            engines = payload.get("engines")
            if not isinstance(engines, list):
                raise ValueError("engines must be a list")
            existing = {str(e.get("id")): e for e in load_mflux_config(ctx.ui_root)}
            video_ids = {c.id for c in ctx.backend.inner.capabilities()}
            clean = []
            ids = set()
            for item in engines:
                if not isinstance(item, dict):
                    raise ValueError("each engine must be an object")
                sid = re.sub(r"[^a-zA-Z0-9_-]+", "-", str(item.get("id") or "").strip()).strip("-")
                if not sid or sid in ("auto", "none") or sid in ids or sid in video_ids:
                    raise ValueError("engine IDs must be unique")
                command = str(item.get("command") or "").strip()
                model = str(item.get("model") or "").strip()
                if not command or re.search(r"\s", command):
                    raise ValueError("enter the mflux command, e.g. mflux-generate-z-image-turbo")
                if not model:
                    raise ValueError("enter a model")
                quantize = item.get("quantize")
                if quantize in ("", None):
                    quantize = None
                elif int(quantize) not in (3, 4, 5, 6, 8):
                    raise ValueError("quantize must be 3, 4, 5, 6 or 8 bits")
                steps = int(item.get("steps") or 8)
                if not 1 <= steps <= 100:
                    raise ValueError("steps must be between 1 and 100")
                ids.add(sid)
                # Keep fields the form doesn't show (extraArgs, match).
                entry = dict(existing.get(sid, {}))
                entry.update({"id": sid, "label": str(item.get("label") or sid),
                              "command": command, "model": model, "steps": steps})
                if quantize is None:
                    entry.pop("quantize", None)
                else:
                    entry["quantize"] = int(quantize)
                base = str(item.get("baseModel") or "").strip()
                if base:
                    entry["baseModel"] = base
                else:
                    entry.pop("baseModel", None)
                clean.append(entry)
            config = ctx.ui_root / "mflux-engines.json"
            tmp = config.with_suffix(".json.tmp")
            tmp.write_text(json.dumps({"engines": clean}, indent=2) + "\n")
            tmp.replace(config)
            mflux.reload(ctx.ui_root)
            return self._send_json({
                "ok": True,
                "models": [c.to_json() for c in ctx.backend.capabilities()],
                "mflux": mflux.describe(),
                "configs": clean,
            })

        if path == "/api/tts-services":
            payload = self._read_json() or {}
            services = payload.get("services")
            if not isinstance(services, list):
                raise ValueError("services must be a list")
            existing = {str(e.get("id")): e for e in load_tts_config(ctx.ui_root)
                        if isinstance(e, dict)}
            clean = []
            ids = set()
            for item in services:
                if not isinstance(item, dict):
                    raise ValueError("each service must be an object")
                sid = re.sub(r"[^a-zA-Z0-9_-]+", "-", str(item.get("id") or "").strip()).strip("-")
                kind = str(item.get("kind") or "")
                if not sid or sid == "none" or sid in ids:
                    raise ValueError("service IDs must be unique and cannot be 'none'")
                if kind not in TTS_KINDS:
                    raise ValueError(f"unknown speech engine type {kind!r}")
                url = str(item.get("url") or "").strip()
                if kind != "vpipe-moss" and not url.startswith(("http://", "https://")):
                    raise ValueError("server URL must start with http:// or https://")
                ids.add(sid)
                entry = dict(existing.get(sid, {}))
                entry.update({"id": sid, "label": str(item.get("label") or sid), "kind": kind})
                if kind == "vpipe-moss":
                    entry.pop("url", None)
                else:
                    entry["url"] = url
                clean.append(entry)
            config = ctx.ui_root / "tts-services.json"
            tmp = config.with_suffix(".json.tmp")
            tmp.write_text(json.dumps({"services": clean}, indent=2) + "\n")
            tmp.replace(config)
            return self._send_json({"ok": True, "engines": tts_engines_json(ctx),
                                    "configs": clean})

        if path == "/api/server-settings/restart":
            if ctx.orch.busy:
                return self._err(
                    409, "a render is running — stop it before restarting the server"
                )
            with ctx.chat_lock:
                if ctx.active_chats:
                    return self._err(409, "Wait for the Storyboard AD reply to finish before restarting.")
                if ctx.restart_requested:
                    return self._send_json({"ok": True})
                ctx.restart_requested = True
            self._send_json({"ok": True})
            server = self.server

            def _shutdown_soon() -> None:
                # The response above must reach the browser before the
                # listening socket goes away, so shutdown() runs a beat later
                # and from a different thread than serve_forever() — calling
                # it from the same thread that runs the loop deadlocks.
                time.sleep(0.3)
                server.shutdown()

            threading.Thread(target=_shutdown_soon, daemon=True).start()
            return

        return self._err(404, "unknown endpoint")

    def _staleness(self, slug: str, board: dict[str, Any]) -> dict[str, Any]:
        """Which renders no longer match the board, and why.

        Sent beside the board rather than inside it. The front end round-trips
        the board object it is given straight back on the next save, so a
        server-computed field placed in there would be persisted into
        ``storyboard.json`` as though the user had written it.
        """
        return {
            "shots": {
                shot["id"]: reason
                for shot in (board.get("shots") or [])
                if (reason := stale_reason(shot, board))
            },
            "final": assembly.final_stale_reason(
                board, self.ctx.store.project_dir(slug), self.ctx.data_dir
            ),
            # Kept final-<size>-<method>.mp4 files the board has moved on
            # from, by file name: the Final panel marks them out of date.
            "finalVersions": assembly.version_stale_reasons(
                board, self.ctx.store.project_dir(slug), self.ctx.data_dir
            ),
            "dialogue": assembly.unmixed_dialogue(
                board, self.ctx.store.project_dir(slug)
            ),
            "versions": scene_versions.counts(self.ctx.store, slug, board),
        }

    def _set_locked(self, slug: str, shot_id: str, locked: bool) -> None:
        """Lock or unlock one shot. The only way ``locked`` changes."""
        ctx = self.ctx
        board = ctx.store.load(slug)
        shot = next((s for s in board.get("shots") or [] if s["id"] == shot_id), None)
        if shot is None:
            raise FileNotFoundError(f"no shot {shot_id} in {slug}")
        if locked and ctx.orch.touches(slug, shot_id):
            raise RuntimeError("This shot is rendering — wait for it to finish, or stop it, before locking it.")
        shot["locked"] = locked
        if locked:
            # Freeze what the clip was rendered with, so the shot keeps
            # reporting it whatever the project's size or steps become.
            timings = getattr(ctx.orch, "timings", None)
            ensure_render_record(shot, ctx.data_dir, getattr(timings, "path", None))
        board = ctx.store.save(slug, board)
        return self._send_json({"slug": slug, "board": board, "stale": self._staleness(slug, board)})

    def _swap_shots(self, slug: str, payload: dict) -> None:
        """Exchange two scenes' places in the cut, clips included (scene_swap.py)."""
        ctx = self.ctx
        if ctx.orch.busy or ctx.orch.stills_busy:
            raise RuntimeError("A render or the final cut is running. Wait for it to finish, or stop it, "
                               "before swapping scenes: their clips move with them.")
        from . import scene_swap
        done = scene_swap.swap(ctx.store, slug, str(payload.get("a") or ""), str(payload.get("b") or ""))
        return self._send_json({"slug": slug, "board": done["board"], "summary": done["summary"],
                                "stale": self._staleness(slug, done["board"])})

    def _arrange_shots(self, slug: str, payload: dict) -> None:
        """Reorder scenes, or delete those left out, clips included (scene_arrange.py)."""
        ctx = self.ctx
        if ctx.orch.uses(slug):
            raise RuntimeError("This storyboard is rendering. Wait for it to finish, or stop it, "
                               "before moving or deleting a scene: the clips move with the scenes.")
        from . import scene_arrange
        if "changes" in payload:            # Storyboard AD and MCP: what to delete and move
            done = scene_arrange.change(ctx.store, slug, payload["changes"])
        else:                               # the page's drag and Delete: the whole new order
            done = {"board": scene_arrange.arrange(ctx.store, slug, payload.get("order")), "summary": ""}
        return self._send_json({"slug": slug, "board": done["board"], "summary": done["summary"],
                                "stale": self._staleness(slug, done["board"])})

    def _insert_shots(self, slug: str, payload: dict) -> None:
        """Put new scenes mid-board, moving later clips along (scene_insert.py)."""
        ctx = self.ctx
        if ctx.orch.busy or ctx.orch.stills_busy:
            raise RuntimeError("A render or the final cut is running. Wait for it to finish, or stop it, "
                               "before inserting a scene: the clips of the scenes after it move.")
        from . import scene_insert
        done = scene_insert.insert(ctx.store, slug, payload.get("shots"))
        return self._send_json({"slug": slug, "board": done["board"], "summary": done["summary"],
                                "stale": self._staleness(slug, done["board"])})

    def _set_all_locked(self, slug: str, locked: bool) -> None:
        """Lock or unlock every shot in one save. Like ``_set_locked``, never a page save."""
        ctx = self.ctx
        board = ctx.store.load(slug)
        shots = board.get("shots") or []
        rendering = {s["id"] for s in shots if ctx.orch.touches(slug, s["id"])}
        changed, skipped = _lock_all(board, locked, rendering)
        if locked:
            timings = getattr(ctx.orch, "timings", None)
            for shot in shots:
                if shot["id"] in changed:
                    ensure_render_record(shot, ctx.data_dir, getattr(timings, "path", None))
        board = ctx.store.save(slug, board)
        return self._send_json({"slug": slug, "board": board, "stale": self._staleness(slug, board),
                                "changed": len(changed), "skipped": len(skipped)})

    def _accept_take(self, slug: str, shot_id: str) -> None:
        """Record this shot's existing clip as a render of the board as it is.

        The user asserting what the server cannot prove. Needed because the
        rule that catches a stale clip — no recorded fingerprint means it
        cannot be shown to match — also catches every clip rendered before
        fingerprints existed, and re-rendering half an hour of good video to
        establish a fact the user already knows is the wrong trade. Only the
        record moves; no file is touched.
        """
        ctx = self.ctx
        board = ctx.store.load(slug)
        shot = next(
            (s for s in (board.get("shots") or []) if s["id"] == shot_id), None
        )
        if shot is None:
            raise FileNotFoundError(f"no shot {shot_id} in {slug}")
        _refuse_locked(board, shot_id, "changing its render record")
        if not shot.get("outputs"):
            return self._err(409, "this shot has nothing rendered to keep")

        shot["renderFingerprint"] = render_fingerprint(shot, board)
        ctx.store.save(slug, board)
        return self._send_json(
            {
                "shotId": shot_id,
                "renderFingerprint": shot["renderFingerprint"],
                "stale": self._staleness(slug, board),
            }
        )

    def _archive(self, path: str) -> None:
        """Plan, archive or restore a project (server/archive.py).

        ``/api/archive/plan {slug}``: what archiving would keep and free.
        ``/api/archive/project {slug, confirmName}``: archive it; the name
        must be typed, as for Delete. ``/api/archive/restore {folder}``:
        bring an archived project back.
        """
        ctx = self.ctx
        payload = self._read_json() or {}
        folder = ctx.archive_dir()
        if folder is None:
            raise ValueError("Choose an archive folder in Settings first.")
        folder = archiving.check_folder(folder, ctx.data_dir)
        def streamed(work) -> None:
            # Progress goes out as events; a browser that leaves mid-copy
            # doesn't stop the work, which is left to finish (or fail
            # cleanly) rather than abandoned half-way.
            def run(emit):
                def say(event: dict[str, Any]) -> None:
                    try:
                        emit({"type": "progress", **event})
                    except ClientGone:
                        pass
                return {"ok": True, **work(say)}
            self._send_events(run)

        if path == "/api/archive/restore":
            name = str(payload.get("folder") or "")
            return streamed(lambda say: archiving.restore(folder, name, ctx.data_dir, progress=say))
        slug = str(payload.get("slug") or "")
        if not slug:
            raise ValueError("slug is required")
        board = ctx.store.load(slug)
        project = ctx.store.project_dir(slug)
        if path == "/api/archive/plan":
            p = archiving.plan(project, board)
            return self._send_json({"keptFiles": len(p["keep"]), "keptBytes": p["keptBytes"],
                                    "droppedFiles": len(p["drop"]), "freedBytes": p["freedBytes"],
                                    "droppedByFolder": p["droppedByFolder"],
                                    "archiveDir": str(folder)})
        if ctx.orch.busy or ctx.orch.stills_busy or ctx.orch.status()["projectBatch"]["active"]:
            raise RuntimeError("Wait for rendering to finish before archiving a project.")
        if not board.get("name") or payload.get("confirmName") != board["name"]:
            raise ValueError("Type the exact project name to confirm archiving.")
        return streamed(lambda say: archiving.archive(project, folder, progress=say))

    def _assemble(self) -> None:
        """Join this board's clips into one video, on demand.

        A whole-board render does this at the end, but it has to be available
        on its own: nothing needs re-rendering after a single shot is re-run,
        and half an hour of GPU time is the wrong price for a concat.
        """
        ctx = self.ctx
        payload = self._read_json() or {}
        slug = payload.get("slug")
        if not slug:
            raise ValueError("slug is required")
        if ctx.orch.busy:
            return self._err(409, "a render is running — assembling now would "
                                  "join a clip that is still being written")

        board = ctx.store.load(slug)
        from .speech import prepare_recording
        for i, shot in enumerate(board.get("shots", []), 1):
            if (ctx.store.project_dir(slug) / "shots" / f"{i:02d}" / "clip.mp4").exists():
                prepare_recording(ctx, slug, shot["id"], generate_missing=False)
        board = ctx.store.load(slug)
        if upscaling.settings(board) or (board.get("assembly") or {}).get("youtubeCopy") is True:
            # Upscaling and encoding a second copy can outlast the request.
            try:
                return self._send_json({"started": True, "status": ctx.orch.start_assembly(slug)}, 202)
            except RuntimeError as exc:
                return self._err(409, str(exc))
        music = soundtrack_board.prepare(ctx, slug)
        board = ctx.store.load(slug)
        shots = board.get("shots") or []
        parts: list[tuple[str, Path | None]] = []
        for i, shot in enumerate(shots):
            shot_dir = ctx.data_dir / ctx.store.shot_rel_dir(slug, i + 1)
            label = shot.get("title") or f"shot {i + 1}"
            parts.append((f"{i + 1:02d} {label}", assembly.shot_clip(shot_dir, shot)))

        width, height = assembly.frame_size(
            (board.get("defaults") or {}).get("resolution")
        )
        project_dir = ctx.store.project_dir(slug)
        result = assembly.assemble(
            parts, assembly.final_path(project_dir), width, height,
            options=assembly.board_options(board, project_dir, ctx.data_dir)
        )
        if not result.ok:
            return self._send_json(
                {"error": result.error, "log": result.log,
                 "missing": result.missing}, 409
            )

        url = "/media/" + str(
            result.path.relative_to(ctx.data_dir)
        ).replace("\\", "/")
        board["finalVideo"] = result.final_record(board, url)
        board["finalVideo"].update(upscaling.final_extras(board, project_dir, url))
        board["finalVideo"]["soundtrack"] = music
        ctx.store.save(slug, board)
        return self._send_json(
            {
                "finalVideo": board["finalVideo"],
                "log": result.log,
                "stale": self._staleness(slug, board),
            }
        )

    def _filter_preview(self, slug: str) -> None:
        """Apply the export filter to one previously rendered scene."""
        ctx = self.ctx
        payload = self._read_json() or {}
        picture_filter = video_filters.resolve(payload.get("filter"), ctx.data_dir)
        if not picture_filter:
            raise ValueError("Choose a filter to preview")
        board = ctx.store.load(slug)
        project = ctx.store.project_dir(slug)
        number, shot = next(((i, s) for i, s in enumerate(board.get("shots") or [], 1)
                             if s["id"] == payload.get("shotId")), (0, {}))
        if not number:
            raise ValueError("Choose a scene to preview")
        if shot.get("status") == "running":
            raise RuntimeError("Wait for this scene to finish rendering")
        clip = assembly.shot_clip(project / "shots" / f"{number:02d}", shot)
        if clip is None:
            raise ValueError("Render this scene before previewing the filter")
        label = f"{number:02d} {shot.get('title') or 'Scene'}"
        parts = [(label, clip)]
        width, height = assembly.frame_size((board.get("defaults") or {}).get("resolution"))
        cut = board.get("assembly") or {}
        options = {key: cut[key] for key in ("upscale1080", "textOverlay") if key in cut}
        options.update(pictureFilterChain=picture_filter,
                       trims={str(clip): [shot.get("trimIn", 0), shot.get("trimOut", 0)]})
        if shot.get("muteAudio"):
            options["muted"] = [str(clip)]
        export = upscaling.settings(board)
        if export:
            options["exportShort"] = export["short"]
            inputs, joined_width, joined_height, problem = upscaling.assembly_inputs(board, parts, width, height)
            if not problem:
                options["inputs"] = inputs
                width, height = joined_width, joined_height

        out = project / "work" / "filter-preview.mp4"
        if not ctx.filter_preview_lock.acquire(blocking=False):
            raise RuntimeError("A filter preview is already rendering")
        try:
            result = assembly.assemble(parts, out, width, height, options=options)
            if not result.ok:
                return self._send_json({"error": result.error, "log": result.log}, 409)
            rel = out.relative_to(ctx.data_dir).as_posix()
            return self._send_json({"url": f"/media/{rel}?t={out.stat().st_mtime_ns}", "seconds": result.seconds})
        finally:
            try:
                out.with_name("filter-preview.assembling.mp4").unlink(missing_ok=True)
            finally:
                ctx.filter_preview_lock.release()

    def _soundtrack_status(self, slug: str) -> dict[str, Any]:
        ctx = self.ctx
        board = ctx.store.load(slug)
        return soundtrack_board.status(board, ctx.store.project_dir(slug), ctx.data_dir,
                                       ctx.soundtrack_engines(), slug)

    def _generate_soundtrack(self, slug: str) -> None:
        # The music model shares unified memory with the video models, the
        # same reason a manual dub take waits for a render to finish.
        if self.ctx.orch.busy or self.ctx.orch.stills_busy:
            return self._err(409, "Wait for the render to finish before generating the soundtrack")
        note = soundtrack_board.prepare(self.ctx, slug)
        body = {"note": note, "status": self._soundtrack_status(slug)}
        return self._send_json(body, 409 if note["state"] in ("failed", "skipped") else 200)

    def _transcribe(self) -> None:
        """Transcribe a reference clip so the transcript can be reviewed.

        The reference implementation's own speech page makes this a visible
        step — upload, transcribe, then
        correct the text before it conditions the voice — because a
        mis-transcription silently degrades the clone. Same here rather than
        transcribing invisibly at dub time.
        """
        payload = self._read_json()
        rel = payload.get("path")
        engine_id = payload.get("engine")
        if not rel:
            raise ValueError("path is required")

        clip = (self.ctx.data_dir / rel).resolve()
        clip.relative_to(self.ctx.data_dir.resolve())
        if not clip.is_file():
            raise FileNotFoundError(f"no such clip: {rel}")

        engine = self.ctx.transcriber(engine_id)
        if engine is None:
            configured = [
                e.label for e in self.ctx.tts_engines().values()
                if e.supports_transcription
            ]
            return self._err(
                409,
                "No speech service that can transcribe is available"
                + (
                    f" ({', '.join(configured)} can, but is unreachable). "
                    if configured
                    else " — none of the configured services offers it. "
                )
                + "Type what the clip says instead.",
            )
        text, err = engine.transcribe(clip)
        if err or not text:
            return self._err(409, err or "transcription returned no text")
        return self._send_json({"text": text, "engine": engine.id})

    def _dub(self, slug: str, shot_id: str) -> None:
        if self.ctx.orch.busy or self.ctx.orch.stills_busy:
            return self._err(409, "Wait for the render to finish before generating a separate take")
        _refuse_locked(self.ctx.store.load(slug), shot_id, "re-recording its line")
        from .speech import generate_take
        result = generate_take(self.ctx, slug, shot_id, self._read_json() or {})
        return self._send_json(result, 409 if result.get("error") else 200)

    def _upload_ref(self, slug: str, *, overlay: bool = False) -> None:
        """Raw-body reference media upload; the filename comes from a header.

        Raw body rather than multipart because the stdlib has no multipart
        parser worth using and the client is ours — ``fetch(file)`` sends the
        bytes directly.
        """
        ctype = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        raw_name = self.headers.get("X-Filename") or ""
        name_ext = Path(raw_name).suffix.lower()

        # the extension decides; the content type only fills in when there is
        # no usable extension
        ext = name_ext if name_ext in ALLOWED_EXTENSIONS else TYPE_TO_EXT.get(ctype)
        if ext is None:
            raise ValueError(
                f"unsupported file {raw_name or '(unnamed)'} "
                f"(type {ctype or 'unknown'}). Accepted: "
                f"{', '.join(sorted(ALLOWED_EXTENSIONS))}"
            )
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0:
            raise ValueError("empty upload")
        if overlay and not ALLOWED_EXTENSIONS[ext].startswith("video/"):
            raise ValueError("Choose a video for the global overlay")
        if length > MAX_UPLOAD and not overlay:
            raise ValueError("file too large (32 MB limit)")

        stem = SAFE_NAME.sub("_", Path(raw_name).stem)[:48] or "ref"

        refs = self.ctx.store.refs_dir(slug)
        refs.mkdir(parents=True, exist_ok=True)
        import tempfile
        with tempfile.NamedTemporaryFile(dir=refs) as tmp:
            remaining = length
            while remaining:
                chunk = self.rfile.read(min(1024 * 1024, remaining))
                if not chunk:
                    raise ValueError("Upload ended before the file was complete")
                tmp.write(chunk)
                remaining -= len(chunk)
            tmp.flush()
            n = 1
            while True:
                dest = refs / (f"{stem}{ext}" if n == 1 else f"{stem}-{n}{ext}")
                try:
                    os.link(tmp.name, dest)
                    break
                except FileExistsError:
                    n += 1

        rel = dest.resolve().relative_to(self.ctx.data_dir.resolve())
        return self._send_json(
            {
                # stored relative to the data directory, which keeps a
                # project folder portable; made absolute at render time
                "path": str(rel).replace("\\", "/"),
                # url the browser can display it from
                "url": "/media/" + str(rel).replace("\\", "/"),
                "label": dest.name,
            },
            201,
        )

    # -- files ----------------------------------------------------------- #

    def _resolve_within(self, root: Path, rel: str) -> Path | None:
        """Join and confirm the result is still inside *root*."""
        rel = urllib.parse.unquote(rel)
        candidate = (root / posixpath.normpath("/" + rel).lstrip("/")).resolve()
        try:
            candidate.relative_to(root)
        except ValueError:
            return None
        return candidate

    # The UI root is also the project root, beside server-config.json (which
    # can hold API keys), llm-services.json and the server's own source, so
    # only the page itself and its asset folders are served from it.
    STATIC_DIRS = ("css", "js", "assets")

    def _serve_static(self, path: str) -> None:
        rel = "index.html" if path in ("/", "") else path.lstrip("/")
        target = self._resolve_within(self.ctx.ui_root, rel)
        if target is not None:
            inside = target.relative_to(self.ctx.ui_root).parts
            if not (inside in (("index.html",), ("mobile.html",)) or (len(inside) > 1 and inside[0] in self.STATIC_DIRS)):
                target = None
        if target is None or not target.is_file():
            return self._err(404, "not found")
        return self._send_file(target, cache=False)

    def _serve_media(self, rel: str) -> None:
        # Media lives under the data directory, which is not necessarily the
        # vpipe workspace. The traversal check is anchored on the same root
        # the paths are relative to, so the two cannot drift apart.
        target = self._resolve_within(self.ctx.data_dir, rel)
        if target is None or not target.is_file():
            return self._err(404, "not found")
        return self._send_file(target, cache=True)

    def _send_file(self, target: Path, *, cache: bool) -> None:
        """Send *target*, honouring a single ``Range: bytes=`` request.

        Browsers fetch video in ranges: Safari will not play a clip from a
        server that cannot answer one with 206, and every browser needs it to
        seek. A multi-range or malformed header is ignored and the whole file
        is sent, which the spec allows.
        """
        ctype, _ = mimetypes.guess_type(str(target))
        size = target.stat().st_size
        start, end, status = 0, size - 1, HTTPStatus.OK
        m = re.fullmatch(r"bytes=(\d*)-(\d*)", (self.headers.get("Range") or "").strip())
        if m and (m.group(1) or m.group(2)):
            if m.group(1):
                start = int(m.group(1))
                end = min(int(m.group(2)), size - 1) if m.group(2) else size - 1
            else:  # "-N": the last N bytes
                start, end = max(size - int(m.group(2)), 0), size - 1
            if start >= size or start > end:
                self.send_response(HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE)
                self.send_header("Content-Range", f"bytes */{size}")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            status = HTTPStatus.PARTIAL_CONTENT
        self.send_response(status)
        self.send_header("Content-Type", ctype or "application/octet-stream")
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(end - start + 1))
        if status == HTTPStatus.PARTIAL_CONTENT:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.send_header(
            "Cache-Control", "public, max-age=60" if cache else "no-store"
        )
        self.end_headers()
        remaining = end - start + 1
        with target.open("rb") as fh:
            fh.seek(start)
            while remaining > 0 and (chunk := fh.read(min(64 * 1024, remaining))):
                self.wfile.write(chunk)
                remaining -= len(chunk)


def _dialogue_context(shot: dict, board: dict) -> str:
    """"Speaker: line" for a rewrite's context, or "" when the shot is silent."""
    line = (shot.get("dialogue") or "").strip()
    if not line:
        return ""
    name = ((speaker_for(shot, board) or {}).get("name") or "").strip()
    return f"{name}: {line}" if name else line


def _rewrite_reference_images(
    shot: dict[str, Any] | None,
    cast: list[dict[str, Any]],
    style_refs: list[Any] | None = None,
) -> list[dict[str, str]]:
    refs: list[dict[str, str]] = []

    def add(role: str, ref: Any) -> None:
        if not _is_image_ref(ref):
            return
        label = _ref_label(ref)
        if not label:
            return
        item = {
            "role": (ref.get("role") if isinstance(ref, dict) else "") or role,
            "label": label,
            "summary": _label_summary(label),
        }
        if isinstance(ref, dict) and ref.get("tag"):
            item["tag"] = str(ref["tag"]).strip().lstrip("@")
        if isinstance(ref, dict) and ref.get("path"):
            item["path"] = str(ref["path"])
        elif isinstance(ref, str):
            item["path"] = ref
        if item not in refs:
            refs.append(item)

    if shot is not None:
        add("Primary shot reference image", shot.get("startRef"))
        add("Ending shot reference image", shot.get("endRef"))
        for i, ref in enumerate(shot.get("referenceImages") or [], start=1):
            add(f"Additional shot reference image {i}", ref)
    for i, ref in enumerate(style_refs or [], start=1):
        add(f"Project style reference image {i}", ref)
    for ch in cast:
        name = (ch.get("name") or "").strip()
        role = f"Character portrait for {name}" if name else "Character portrait"
        add(role, ch.get("image"))
    return refs


def _materialize_rewrite_images(
    root: Path, refs: list[dict[str, str]]
) -> list[Path]:
    """Resolve the image refs that are actually attached to a rewrite call."""
    files: list[Path] = []
    for ref in refs:
        rel = ref.get("path") or ""
        target = (root / posixpath.normpath("/" + rel).lstrip("/")).resolve()
        try:
            target.relative_to(root.resolve())
        except ValueError:
            continue
        if target.is_file():
            files.append(target)
    return files


def _is_image_ref(ref: Any) -> bool:
    label = _ref_label(ref)
    if not label:
        return False
    ctype, _ = mimetypes.guess_type(label)
    return bool((ctype or "").startswith("image/"))


def _ref_label(ref: Any) -> str:
    if not ref:
        return ""
    if isinstance(ref, str):
        return Path(ref).name
    if not isinstance(ref, dict):
        return ""
    value = ref.get("label") or ref.get("path") or ref.get("resolved") or ""
    return Path(str(value)).name


def _label_summary(label: str) -> str:
    stem = Path(label).stem
    words = re.sub(r"[_-]+", " ", stem).strip()
    return re.sub(r"\s+", " ", words)


def build_server(bind: str, port: int, ctx: Context) -> ThreadingHTTPServer:
    handler = type("BoundHandler", (Handler,), {"ctx": ctx})
    httpd = ThreadingHTTPServer((bind, port), handler)
    httpd.daemon_threads = True
    return httpd
