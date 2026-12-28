"""Assistant context/proposal checks; no model or network required."""

from __future__ import annotations

import http.client
import json
import sys
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from server.storyboard_chat import (  # noqa: E402
    CHAT_SYSTEM_PROMPT, SEARCH_CAPABILITY_PROMPT, _separate_render_from_edits, chat, compact_board_context,
    split_render_state,
    validate_actions,
)
from server.backends.vpipe_backend import estimate_render_seconds  # noqa: E402
from server.app import Context, Handler  # noqa: E402
from server import ad_memory  # noqa: E402
from server.llm import _STREAM  # noqa: E402
from server.render_timings import RenderTimings  # noqa: E402
from server.store import (  # noqa: E402
    default_board, default_character, default_shot, render_fingerprint,
)


class FakeLLM:
    label = "Test model"
    model = "test-1"

    def __init__(self, reply):
        # A single reply, or a list to hand back one per call in order — the
        # latter is what a search round trip needs (first-pass query, then
        # the follow-up answer).
        self.replies = [reply] if isinstance(reply, str) else list(reply)
        self.calls: list[tuple[str, str, float]] = []
        self.seen = None

    def health(self):
        return True, ""

    def complete(self, system, user, *, timeout=120.0, max_tokens=None):
        # Under streaming() a real service feeds the sink as it generates.
        sink = _STREAM.get()
        if sink is not None:
            sink.feed("thinking", "x" * 40)
            sink.feed("reply", "y" * 80)
        self.seen = (system, user, timeout)
        self.calls.append(self.seen)
        reply = self.replies.pop(0) if len(self.replies) > 1 else self.replies[0]
        if isinstance(reply, Exception):
            raise reply
        return reply


class ChatRestartTests(unittest.TestCase):
    def test_restart_preserves_pending_chat_reply(self):
        release = threading.Event()

        def pending_reply(*args, on_event, **kwargs):
            on_event({"type": "progress", "phase": "Thinking"})
            if not release.wait(5):
                raise RuntimeError("test reply was never released")
            return {"message": "Finished.", "actions": []}

        with tempfile.TemporaryDirectory() as folder, patch(
            "server.app.storyboard_chat", pending_reply
        ):
            root = Path(folder)
            store = Mock()
            store.load.return_value = default_board("Crossing")
            store.list_boards.return_value = []
            store.project_dir.return_value = root
            ctx = Context(root, root, store, None, SimpleNamespace(busy=False, timings=None))
            ctx.llm = Mock(return_value=SimpleNamespace(label="Test model", thinking="none"))
            ctx.search_url = Mock(return_value="")
            handler = type("TestHandler", (Handler,), {"ctx": ctx, "log_message": lambda *args: None})
            with ThreadingHTTPServer(("127.0.0.1", 0), handler) as server:
                threading.Thread(target=server.serve_forever, daemon=True).start()
                chat_conn = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=5)
                restart_conn = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=5)
                try:
                    chat_conn.request("POST", "/api/chat", json.dumps({
                        "slug": "crossing", "message": "Review this scene.", "stream": True,
                    }))
                    chat_response = chat_conn.getresponse()
                    self.assertEqual(json.loads(chat_response.readline())["type"], "progress")
                    restart_conn.request("POST", "/api/server-settings/restart", "{}")
                    restart = restart_conn.getresponse()
                    self.assertEqual(restart.status, 409)
                    self.assertIn("AD reply", json.loads(restart.read())["error"])
                    self.assertFalse(ctx.restart_requested)
                    release.set()
                    self.assertEqual(json.loads(chat_response.readline())["type"], "result")
                    self.assertEqual(chat_response.read(), b"")
                    restart_conn.request("POST", "/api/server-settings/restart", "{}")
                    self.assertTrue(json.loads(restart_conn.getresponse().read())["ok"])
                    self.assertTrue(ctx.restart_requested)
                finally:
                    release.set()
                    chat_conn.close()
                    restart_conn.close()
                    server.shutdown()


class StoryboardChatTests(unittest.TestCase):
    def setUp(self):
        self.board = default_board("Crossing")
        character = default_character("Maya", "Short silver hair, red coat.")
        shot = default_shot(self.board["defaults"])
        shot.update({"title": "At the gate", "prompt": "A wide shot.",
                     "characterIds": [character["id"]],
                     "outputs": ["large-output-that-must-not-enter-context"],
                     "logUrl": "/media/private/run.log"})
        self.board["characters"] = [character]
        self.board["shots"] = [shot]

    def test_h3_review_is_automatic_and_uses_the_render_prompt(self):
        from server.backends.vpipe_backend import _resolved_prompt
        b = self.board
        shot = b["shots"][0]
        shot.update(prompt="Maya sings.", trimIn=0.5)
        b["characters"][0]["image"] = {"path": "private/portrait.png"}
        model = FakeLLM('{"message":"OK","actions":[]}')
        chat(model, b, "What do you think?")
        system, user = model.seen[:2]
        self.assertIn("MINIMAX H3 RENDER ACCURACY", system)
        state, _ = json.JSONDecoder().raw_decode(user.split("RENDER STATE:\n")[-1])
        review = state["h3Review"]["byScene"]["1"]
        self.assertEqual(review["prompt"], _resolved_prompt(shot, b, model="ref2va"))
        self.assertEqual(review["model"], "ref2va")
        self.assertEqual(review["keptSeconds"][0], 0.5)
        self.assertIn("identity", review["bindings"][0]["role"])
        self.assertNotIn("private/", json.dumps(review))
        self.assertIn("framing", str(review["hints"]))
        self.assertIn("gesture", str(review["hints"]))
        self.assertEqual(len(model.calls), 1)

    def test_native_start_supplies_framing_and_tag_errors_stay_local(self):
        from server.h3_review import context, review
        b = self.board
        shot = b["shots"][0]
        shot.update(nativeFrames=True, startRef={"path": "gate.png"}, prompt="Maya waves.")
        b["shots"].extend([dict(shot, id="bad", prompt="Move @missing."),
                           dict(shot, id="other", model="wan-i2v", prompt="")])
        result = context(b, {1, 3}, "h3c")
        self.assertEqual(list(result["byScene"]), ["1"])
        first = result["byScene"]["1"]
        self.assertEqual(first["model"], "fl2va")
        self.assertEqual(first["nativeFrames"], ["startRef"])
        self.assertEqual(first["bindings"], [])
        self.assertFalse(first["hints"])
        self.assertIn("@missing", str(result["otherHintsBySceneNumber"]))
        self.assertTrue(review(shot, b, "vpipe")["bindings"])

    def test_h3_review_flags_new_ambiguity_in_proposals(self):
        shot = self.board["shots"][0]
        notes = []
        validate_actions([{"tool": "update_shot", "shotId": shot["id"],
                           "fields": {"prompt": "Maya performs."}}],
                         self.board, notes=notes)
        self.assertIn("gesture", str(notes))
        self.assertIn("framing", str(notes))
        self.assertEqual(shot["prompt"], "A wide shot.")

    def test_notes_persist_in_context_without_changing_render_or_prompt(self):
        from server.backends.vpipe_backend import _resolved_prompt
        b = self.board
        shot, cast = b["shots"][0], b["characters"][0]
        key = render_fingerprint(shot, b)
        prompt = _resolved_prompt(shot, b, model="ref2va")
        actions = validate_actions([
            {"tool": "set_board_fields", "fields": {"adNotes": "Audience side only."}},
            {"tool": "update_character", "characterId": cast["id"], "fields": {"adNotes": "Right hand."}},
            {"tool": "update_shot", "shotId": shot["id"], "fields": {"adNotes": "Hold the last beat."}},
        ], b)
        self.assertEqual(len(actions), 3)
        self.assertNotIn("adNotes", shot)
        for target, action in zip((b, cast, shot), actions):
            target.update(action["fields"])
        ctx = compact_board_context(json.loads(json.dumps(b)))
        self.assertEqual(ctx["adNotes"], "Audience side only.")
        self.assertEqual(ctx["characters"][0]["adNotes"], "Right hand.")
        self.assertEqual(ctx["shots"][0]["adNotes"], "Hold the last beat.")
        self.assertEqual(render_fingerprint(shot, b), key)
        self.assertEqual(_resolved_prompt(shot, b, model="ref2va"), prompt)
        self.assertEqual(validate_actions([{"tool": "set_board_fields", "fields": {"adNotes": "x"*1201}}], b), [])
        self.assertEqual(validate_actions([{"tool": "set_board_fields", "fields": {"adNotes": ""}}], b)[0]["fields"]["adNotes"], "")

    def test_bad_binding_and_late_line_are_flagged_on_the_proposed_scene(self):
        notes = []
        validate_actions([{"tool": "update_shot", "shotId": self.board["shots"][0]["id"],
                           "fields": {"frames": 30, "dialogueAt": 1.4, "dialogue": "Wait here",
                                      "dialogueSource": "native", "prompt": "Maya opens @missing."}}],
                         self.board, notes=notes)
        self.assertIn("0.225s", " ".join(notes))
        self.assertIn("@missing", " ".join(notes))

    def test_streams_progress_events_without_changing_the_result(self):
        reply = json.dumps({"message": "Looks fine.", "actions": []})
        events = []
        with patch("server.storyboard_chat._Progress.GAP", 0):
            result = chat(FakeLLM(reply), self.board, "Review it", on_event=events.append)
        self.assertEqual(result["message"], "Looks fine.")
        self.assertTrue(all(e["type"] == "progress" for e in events))
        self.assertEqual(events[0]["phase"], "Preparing the conversation")
        # The fake model emits 40 characters of thinking, then 80 of reply, at
        # a quarter of a token each.
        self.assertEqual((events[-1]["phase"], events[-1]["kind"]), ("Reading the board", "reply"))
        self.assertEqual((events[-1]["thinking"], events[-1]["reply"]), (10, 20))
        plain = chat(FakeLLM(reply), self.board, "Review it")
        self.assertEqual(plain, result)

    def test_a_search_round_trip_reports_each_phase(self):
        events = []
        model = FakeLLM([json.dumps({"message": "", "actions": [], "search": "dolly zoom"}),
                         json.dumps({"message": "Done.", "actions": []})])
        with patch("server.storyboard_chat.web_search", return_value=[]):
            chat(model, self.board, "What's a dolly zoom?",
                 search_url="http://search", on_event=events.append)
        phases = [e["phase"] for e in events]
        self.assertIn("Searching the web for “dolly zoom”", phases)
        self.assertEqual(phases[-1], "Answering with what it found")

    def test_context_omits_runtime_data(self):
        context = compact_board_context(self.board, self.board["shots"][0]["id"])
        encoded = json.dumps(context)
        self.assertIn("At the gate", encoded)
        self.assertIn("Maya", encoded)
        self.assertNotIn("large-output", encoded)
        self.assertNotIn("logUrl", encoded)

    def test_actions_are_allow_listed_and_ids_must_exist(self):
        sid = self.board["shots"][0]["id"]
        actions = validate_actions([
            {"tool": "update_shot", "shotId": sid,
             "fields": {"prompt": "Better", "outputs": ["bad"]}},
            {"tool": "update_shot", "shotId": "invented", "fields": {"prompt": "No"}},
            {"tool": "delete_board"},
            {"tool": "set_board_fields", "fields": {"name": "No", "soundscape": "Wind"}},
        ], self.board)
        self.assertEqual(actions, [
            {"tool": "update_shot", "shotId": sid, "fields": {"prompt": "Better"}},
            {"tool": "set_board_fields", "fields": {"soundscape": "Wind"}},
        ])

    def test_chat_sends_compact_context_and_parses_fenced_json(self):
        sid = self.board["shots"][0]["id"]
        model = FakeLLM("```json\n" + json.dumps({
            "message": "Ready to apply.",
            "actions": [{"tool": "update_shot", "shotId": sid,
                         "fields": {"title": "The threshold"}}],
        }) + "\n```")
        result = chat(model, self.board, "Make it stronger", selected_id=sid)
        self.assertEqual(result["message"], "Ready to apply.")
        self.assertEqual(result["actions"][0]["fields"]["title"], "The threshold")
        self.assertNotIn("large-output", model.seen[1])
        self.assertEqual(model.seen[2], 300.0)  # raised in f5be0ce

    def test_plain_text_reply_remains_a_useful_chat_answer(self):
        result = chat(FakeLLM("The pacing works, but shot two needs an eyeline."),
                      self.board, "Review this")
        self.assertEqual(result["actions"], [])
        self.assertIn("pacing works", result["message"])

    def test_prose_reply_that_promises_an_edit_is_asked_again_for_the_proposal(self):
        # Qwen4 with thinking on sometimes answers "Applying the fix: ..." in
        # prose, so the blade showed text with no Apply button and nothing
        # could be applied. One more ask, quoting the prose, gets the action.
        sid = self.board["shots"][0]["id"]
        prose = "Applying the fix: open with the flower in her hand."
        model = FakeLLM([prose, json.dumps({
            "message": "Rewrote it so the flower starts in her hand.",
            "actions": [{"tool": "update_shot", "shotId": sid,
                         "fields": {"prompt": "She holds a flower."}}],
        })])
        result = chat(model, self.board, "ok update the prompt", selected_id=sid)
        self.assertEqual(len(model.calls), 2)
        self.assertIn(prose, model.calls[1][1])
        self.assertEqual(result["actions"][0]["fields"]["prompt"], "She holds a flower.")
        self.assertIn("flower starts in her hand", result["message"])

    def test_prose_twice_keeps_the_first_answer_and_stops_asking(self):
        model = FakeLLM(["Which scene did you mean?", "Still prose.", "never asked"])
        result = chat(model, self.board, "Make her smile")
        self.assertEqual(len(model.calls), 2)
        self.assertEqual(result["message"], "Which scene did you mean?")
        self.assertEqual(result["actions"], [])

    def test_the_ad_can_set_a_scenes_crossfade_and_fades(self):
        # It used to answer "Cross fades aren't something I can write into the board".
        second = default_shot(self.board["defaults"])
        self.board["shots"].append(second)
        self.assertIn("crossfadeSeconds", CHAT_SYSTEM_PROMPT)
        actions = validate_actions([{"tool": "update_shot", "shotId": second["id"], "fields": {
            "crossfadeSeconds": 0.75, "fadeOutSeconds": 1, "fadeInSeconds": "soon"}}], self.board)
        self.assertEqual(actions[0]["fields"], {"crossfadeSeconds": 0.75, "fadeOutSeconds": 1.0})
        # out of range is dropped, not clamped
        self.assertEqual(validate_actions([{"tool": "update_shot", "shotId": second["id"],
                                            "fields": {"crossfadeSeconds": 5, "fadeInSeconds": -1}}], self.board), [])

    def test_a_crossfade_the_cut_would_refuse_is_left_out_with_a_reason(self):
        first, second = self.board["shots"][0], default_shot(self.board["defaults"])
        second.update({"frames": 56, "trimOut": 1.5})          # 0.83 s in the cut
        self.board["shots"].append(second)
        notes: list[str] = []
        actions = validate_actions([
            {"tool": "update_shot", "shotId": first["id"], "fields": {"crossfadeSeconds": 1, "title": "Gate"}},
            {"tool": "update_shot", "shotId": second["id"], "fields": {"crossfadeSeconds": 1}},
        ], self.board, notes=notes)
        self.assertEqual(actions, [{"tool": "update_shot", "shotId": first["id"], "fields": {"title": "Gate"}}])
        self.assertIn("nothing before it", notes[0])
        self.assertIn("shorter than the scene", notes[1])

    def test_context_shows_fades_only_where_a_scene_has_one(self):
        second = default_shot(self.board["defaults"])
        second["crossfadeSeconds"] = 0.5
        self.board["shots"].append(second)
        shots = compact_board_context(self.board)["shots"]
        self.assertNotIn("crossfadeSeconds", shots[0])
        self.assertEqual(shots[1]["crossfadeSeconds"], 0.5)

    def test_duplicated_json_reply_still_parses_cleanly(self):
        # A small local model occasionally repeats its whole JSON reply two
        # or three times back to back instead of stopping. That must not
        # surface the raw, repeated JSON text to the user (see the earlier
        # bug: json.loads on the concatenation raised, and the fallback
        # dumped the whole literal string, escaped quotes and all).
        one = json.dumps({"message": "A LoRA is a small fine-tuned adapter.", "actions": []})
        result = chat(FakeLLM(one + one + one), self.board, "What's a LoRA?")
        self.assertEqual(result["message"], "A LoRA is a small fine-tuned adapter.")
        self.assertNotIn("{", result["message"])

    def test_context_flags_render_need_and_estimates_only_when_needed(self):
        # No render timed on this machine yet: no estimate, never a guess.
        context = compact_board_context(self.board)
        self.assertIsNone(context["shots"][0]["estimatedRenderSeconds"])

        timings = RenderTimings(Path(tempfile.mkdtemp()) / "t.json")
        timings.record(model="ref2va", width=960, height=544, frames=124,
                       steps=8, seconds=300)
        context = compact_board_context(self.board, timings=timings)
        shot_ctx = context["shots"][0]
        # setUp's shot has an output but no matching renderFingerprint, so
        # store.stale_reason calls it stale — it still needs a render.
        self.assertTrue(shot_ctx["needsRender"])
        self.assertIsInstance(shot_ctx["estimatedRenderSeconds"], int)
        self.assertEqual(shot_ctx["dialogueSource"], "recording")

        current = self.board["shots"][0]
        current["renderFingerprint"] = render_fingerprint(current, self.board)
        context = compact_board_context(self.board, timings=timings)
        shot_ctx = context["shots"][0]
        self.assertFalse(shot_ctx["needsRender"])
        self.assertIsNone(shot_ctx["estimatedRenderSeconds"])

    def test_estimate_comes_only_from_measured_renders(self):
        shot = {"id": "s1", "frames": 124, "steps": 8}
        board = {"defaults": {"resolution": "960x544"}, "shots": [shot]}
        timings = RenderTimings(Path(tempfile.mkdtemp()) / "t.json")
        self.assertIsNone(estimate_render_seconds(shot, board, timings))
        timings.record(model="ref2va", width=960, height=544, frames=124, steps=8, seconds=274)
        self.assertEqual(estimate_render_seconds(shot, board, timings), 274)
        # a different length is scaled from that measurement, not a formula
        shorter = {"id": "s2", "frames": 39, "steps": 8}
        self.assertAlmostEqual(estimate_render_seconds(shorter, board, timings),
                               274 * 39 / 124, places=3)
        # another model has no history of its own
        timings.record(model="fl2va", width=960, height=544, frames=124, steps=8, seconds=100)
        self.assertEqual(estimate_render_seconds(shot, board, timings), 274)

    def test_operation_actions_are_allow_listed(self):
        sid = self.board["shots"][0]["id"]
        actions = validate_actions([
            {"tool": "start_render", "shotIds": [sid, "invented"]},
            {"tool": "dub_shot", "shotId": sid},
            {"tool": "dub_shot", "shotId": "invented"},
            {"tool": "stop_render"},
            {"tool": "assemble"},
            {"tool": "start_render"},
        ], self.board)
        self.assertEqual(actions, [
            {"tool": "start_render", "shotIds": [sid]},
            {"tool": "dub_shot", "shotId": sid},
            {"tool": "stop_render"},
            {"tool": "assemble"},
            {"tool": "start_render"},
        ])

    def test_prompt_offers_operations_instead_of_pointing_at_mcp(self):
        for tool in ("start_render", "dub_shot", "stop_render", "assemble"):
            self.assertIn(tool, CHAT_SYSTEM_PROMPT)
        self.assertNotIn("you cannot render", CHAT_SYSTEM_PROMPT.lower())
        self.assertIn("never mention mcp", CHAT_SYSTEM_PROMPT.lower())

    def test_rewrite_proposal_cannot_start_render_in_same_apply(self):
        sid = self.board["shots"][0]["id"]
        model = FakeLLM(json.dumps({
            "message": "I rewrote the shot and will render it.",
            "actions": [
                {"tool": "update_shot", "shotId": sid,
                 "fields": {"prompt": "A stronger shot."}},
                {"tool": "start_render", "shotIds": [sid]},
            ],
        }))
        result = chat(model, self.board, "Rewrite this shot")
        self.assertEqual(result["actions"], [
            {"tool": "update_shot", "shotId": sid,
             "fields": {"prompt": "A stronger shot."}},
        ])
        self.assertIn("ask to render separately", result["message"])

    def test_separate_render_request_can_still_start_render(self):
        sid = self.board["shots"][0]["id"]
        model = FakeLLM(json.dumps({
            "message": "Ready to render.",
            "actions": [{"tool": "start_render", "shotIds": [sid]}],
        }))
        result = chat(model, self.board, "Render shot one now")
        self.assertEqual(result["actions"], [
            {"tool": "start_render", "shotIds": [sid]},
        ])

    def test_search_capability_is_not_offered_when_no_url_is_configured(self):
        model = FakeLLM("A plain answer, no search needed.")
        chat(model, self.board, "What's a dolly zoom?")
        self.assertNotIn(SEARCH_CAPABILITY_PROMPT, model.seen[0])

    def test_search_field_is_ignored_when_no_url_is_configured(self):
        # A model that requests search anyway (e.g. copying the shape from a
        # previous session) must not trigger a search or a second call when
        # this deployment has none configured.
        model = FakeLLM(json.dumps(
            {"message": "Answering anyway.", "actions": [], "search": "dolly zoom"}
        ))
        result = chat(model, self.board, "What's a dolly zoom?")
        self.assertEqual(result["message"], "Answering anyway.")
        self.assertEqual(len(model.calls), 1)

    def test_search_round_trip_when_url_is_configured(self):
        model = FakeLLM([
            json.dumps({"message": "Let me check.", "actions": [],
                       "search": "average shot length feature film"}),
            json.dumps({"message": "About 2.5 seconds per shot on average.",
                       "actions": []}),
        ])
        with patch("server.storyboard_chat.web_search") as fake_search:
            fake_search.return_value = [
                {"title": "ASL explainer", "url": "https://example.com/asl",
                 "snippet": "Average shot length varies by genre."},
            ]
            result = chat(model, self.board, "How long is a typical film shot?",
                          search_url="http://localhost:8080")
        fake_search.assert_called_once_with(
            "http://localhost:8080", "average shot length feature film"
        )
        self.assertEqual(len(model.calls), 2)
        self.assertIn(SEARCH_CAPABILITY_PROMPT, model.calls[0][0])
        self.assertIn("SEARCH RESULTS", model.calls[1][1])
        self.assertIn("ASL explainer", model.calls[1][1])
        self.assertEqual(result["message"], "About 2.5 seconds per shot on average.")

    def test_search_is_not_retried_after_the_follow_up(self):
        # Even if the second-pass reply asks to search again, chat() only
        # ever makes one round trip per turn.
        model = FakeLLM([
            json.dumps({"message": "Checking.", "actions": [], "search": "first query"}),
            json.dumps({"message": "Still not sure.", "actions": [], "search": "second query"}),
        ])
        with patch("server.storyboard_chat.web_search", return_value=[]) as fake_search:
            result = chat(model, self.board, "Research this",
                          search_url="http://localhost:8080")
        fake_search.assert_called_once()
        self.assertEqual(len(model.calls), 2)
        self.assertEqual(result["message"], "Still not sure.")


class ReplaceTextTests(unittest.TestCase):
    """replace_text edits exact words without the model copying prompts out."""

    def setUp(self):
        self.board = default_board("Sample Board")
        self.board["sceneDescription"] = "Boston at night. The headset is matte black."
        self.alex = default_character("Alex", "Wears the headset on his brow.")
        self.board["characters"] = [self.alex]
        self.shots = [default_shot(self.board["defaults"]) for _ in range(3)]
        self.shots[0]["prompt"] = "Alex tears the headset off. The headset sparks."
        self.shots[1]["prompt"] = "Alex stares at the bench."
        self.shots[2]["prompt"] = "Alex taps the headset."
        self.board["shots"] = self.shots

    def test_shots_can_be_named_by_scene_number(self):
        for ref in (3, "3", "scene 3", "Shot 3"):
            notes = []
            actions = validate_actions([{"tool": "replace_text", "find": "taps",
                                         "replace": "strokes", "shotIds": [ref]}],
                                       self.board, notes=notes)
            self.assertEqual(actions, [{"tool": "update_shot", "shotId": self.shots[2]["id"],
                                        "fields": {"prompt": "Alex strokes the headset."}}], ref)
            self.assertEqual(notes, [])

    def test_singular_scope_means_shots(self):
        actions = validate_actions([{"tool": "replace_text", "find": "bench",
                                     "replace": "door", "scope": ["shot"]}], self.board)
        self.assertEqual(actions[0]["fields"]["prompt"], "Alex stares at the door.")

    def test_a_miss_in_the_named_scene_says_where_the_words_are(self):
        notes = []
        actions = validate_actions([{"tool": "replace_text", "find": "bench",
                                     "replace": "door", "shotIds": [1]}],
                                   self.board, notes=notes)
        self.assertEqual(actions, [])
        self.assertEqual(len(notes), 1)
        self.assertIn("is in scene 2, not in the scenes named", notes[0])

    def test_each_matching_shot_becomes_one_exact_update(self):
        actions = validate_actions([{"tool": "replace_text", "find": "the headset",
                                     "replace": "his headset", "scope": ["shots"]}], self.board)
        self.assertEqual(actions, [
            {"tool": "update_shot", "shotId": self.shots[0]["id"], "fields": {
                "prompt": "Alex tears his headset off. The headset sparks."}},
            {"tool": "update_shot", "shotId": self.shots[2]["id"], "fields": {
                "prompt": "Alex taps his headset."}},
        ])

    def test_scope_defaults_to_board_cast_and_shots(self):
        actions = validate_actions([{"tool": "replace_text", "find": "headset",
                                     "replace": "headset"}], self.board)
        self.assertEqual([a["tool"] for a in actions],
                         ["set_board_fields", "update_character", "update_shot", "update_shot"])
        self.assertEqual(actions[0]["fields"],
                         {"sceneDescription": "Boston at night. The headset is matte black."})

    def test_shot_ids_limit_it_and_it_merges_into_a_rewrite_of_the_same_shot(self):
        sid = self.shots[2]["id"]
        actions = validate_actions([
            {"tool": "replace_text", "find": "headset", "replace": "headset",
             "shotIds": [sid]},
            {"tool": "update_shot", "shotId": sid,
             "fields": {"prompt": "Alex slowly taps the headset.", "frames": 96}},
        ], self.board)
        self.assertEqual(actions, [{"tool": "update_shot", "shotId": sid, "fields": {
            "prompt": "Alex slowly taps the headset.", "frames": 96}}])

    def test_a_miss_is_reported_rather_than_silently_dropped(self):
        notes = []
        actions = validate_actions([{"tool": "replace_text", "find": "VISOR",
                                     "replace": "x"}], self.board, notes=notes)
        self.assertEqual(actions, [])
        self.assertEqual(notes, ['No text matched "VISOR", so nothing was replaced.'])

    def test_chat_appends_the_miss_to_the_reply(self):
        llm = FakeLLM(json.dumps({"message": "Trimmed.", "actions": [
            {"tool": "replace_text", "find": "nowhere", "replace": ""}]}))
        reply = chat(llm, self.board, "trim it")
        self.assertEqual(reply["actions"], [])
        self.assertIn('No text matched "nowhere"', reply["message"])

    def test_prompt_offers_it_and_the_restated_description_check(self):
        self.assertIn('"tool":"replace_text"', CHAT_SYSTEM_PROMPT)
        self.assertIn("restates or contradicts", CHAT_SYSTEM_PROMPT)


class BoardManagementTests(unittest.TestCase):
    """The AD can see, read, create, copy, open, rename and delete boards."""

    def setUp(self):
        self.board = default_board("Sample Board")
        self.alex = default_character("Alex", "Mid-forties, unkempt hair.")
        self.board["characters"] = [self.alex]
        self.board["shots"] = [default_shot(self.board["defaults"])]
        self.sequel = default_board("Sample Board 2")
        self.maya = default_character("Maya", "Long dark hair.")
        self.sequel["characters"] = [self.maya]
        self.other = [{"slug": "sample-board-2", "name": "Sample Board 2", "shots": 0},
                      {"slug": "harbour", "name": "Harbour", "shots": 6}]
        self.slugs = {b["slug"] for b in self.other}
        self.boards = {"sample-board-2": self.sequel}

    def validate(self, actions):
        return validate_actions(actions, self.board, self.slugs, "sample-board",
                                load_board=self.boards.__getitem__)

    def test_create_board_carries_continuity_and_checks_cast_ids(self):
        [action] = self.validate([{
            "tool": "create_board", "name": "Sample Board 3",
            "carryOver": ["cast", "style", "settings", "bogus"],
            "fields": {"sceneDescription": "New city.", "shots": "nope"},
            "characters": [{"name": "Jordan"}, {"description": "no name"}],
            "shots": [{"title": "Wake", "characterIds": [self.alex["id"], "c-made-up"],
                       "outputs": ["must not pass"]}],
        }])
        self.assertEqual(action["carryOver"], ["cast", "style", "settings"])
        self.assertNotIn("from", action)
        self.assertEqual(action["fields"], {"sceneDescription": "New city."})
        self.assertEqual(action["characters"], [{"name": "Jordan"}])
        self.assertEqual(action["shots"], [{"title": "Wake", "characterIds": [self.alex["id"]]}])

    def test_all_expands_and_cast_ids_need_cast_carried(self):
        [all_of_it] = self.validate([{"tool": "create_board", "name": "A", "carryOver": "all"}])
        self.assertEqual(all_of_it["carryOver"], ["cast", "style", "settings"])
        [no_cast] = self.validate([{"tool": "create_board", "name": "B", "carryOver": ["style"],
                                    "shots": [{"title": "x", "characterIds": [self.alex["id"]]}]}])
        self.assertEqual(no_cast["shots"], [{"title": "x", "characterIds": []}])

    def test_create_board_from_another_board_checks_that_boards_cast(self):
        [action] = self.validate([{
            "tool": "create_board", "name": "Ep3", "from": "sample-board-2", "carryOver": ["cast"],
            "shots": [{"title": "x", "characterIds": [self.maya["id"], self.alex["id"]]}],
        }])
        self.assertEqual(action["from"], "sample-board-2")
        self.assertEqual(action["shots"][0]["characterIds"], [self.maya["id"]])
        self.assertEqual(self.validate([{"tool": "create_board", "name": "x", "from": "nowhere"}]), [])

    def test_slug_actions_need_a_known_board(self):
        self.assertEqual(self.validate([
            {"tool": "open_board", "slug": "harbour"},
            {"tool": "open_board", "slug": "../etc"},
            {"tool": "delete_board", "slug": "sample-board"},
            {"tool": "delete_board", "slug": "missing"},
            {"tool": "copy_from_board", "slug": "sample-board-2", "carryOver": ["cast"]},
            {"tool": "copy_from_board", "slug": "sample-board-2", "carryOver": []},
            {"tool": "rename_board", "name": "  Renamed Board  "},
            {"tool": "rename_board", "name": ""},
        ]), [
            {"tool": "open_board", "slug": "harbour"},
            {"tool": "delete_board", "slug": "sample-board"},
            {"tool": "copy_from_board", "slug": "sample-board-2", "carryOver": ["cast"]},
            {"tool": "rename_board", "name": "Renamed Board"},
        ])

    def test_board_action_always_applies_alone(self):
        model = FakeLLM(json.dumps({"message": "New episode.", "actions": [
            {"tool": "add_shot", "shot": {"title": "Stray"}},
            {"tool": "create_board", "name": "Ep3", "carryOver": "all"},
            {"tool": "open_board", "slug": "harbour"},
            {"tool": "start_render"},
        ]}))
        result = chat(model, self.board, "Start episode 3", slug="sample-board",
                      other_boards=self.other, load_board=self.boards.__getitem__)
        self.assertEqual([a["tool"] for a in result["actions"]], ["create_board"])

    def test_other_boards_are_listed_and_can_be_read(self):
        model = FakeLLM([
            json.dumps({"message": "Reading.", "actions": [], "read": ["sample-board-2", "../secret"]}),
            json.dumps({"message": "Maya is in Ep2.", "actions": [], "read": ["harbour"]}),
        ])
        result = chat(model, self.board, "Who is in Ep2?", slug="sample-board",
                      other_boards=self.other, load_board=self.boards.__getitem__)
        self.assertIn("OTHER STORYBOARDS", model.calls[0][1])
        self.assertIn('"slug":"harbour"', model.calls[0][1])
        self.assertEqual(len(model.calls), 2)          # no second read round
        followup = model.calls[1][1]
        self.assertIn("BOARD sample-board-2 (compact JSON)", followup)
        self.assertIn("Long dark hair.", followup)
        self.assertIn("BOARD ../secret: not one of OTHER STORYBOARDS.", followup)
        self.assertEqual(result["message"], "Maya is in Ep2.")

    def test_an_empty_model_reply_is_retried_once(self):
        model = FakeLLM(["", json.dumps({"message": "Four options.", "actions": []})])
        result = chat(model, self.board, "Pitch me storylines")
        self.assertEqual(len(model.calls), 2)
        self.assertEqual(result["message"], "Four options.")

    def test_a_tool_call_format_reply_is_retried_once_with_a_reminder(self):
        failed = RuntimeError("Qwen4 (Ollama): XML syntax error on line 3: "
                              "unexpected end element </parameter>")
        model = FakeLLM([failed, json.dumps({"message": "Saved.", "actions": []})])
        result = chat(model, self.board, "Write the lyrics file")
        self.assertEqual(len(model.calls), 2)
        self.assertIn("<tool_call>", model.calls[1][1])
        self.assertNotIn("<tool_call>", model.calls[0][1])
        self.assertEqual(result["message"], "Saved.")

    def test_other_model_errors_are_not_retried(self):
        model = FakeLLM([RuntimeError("Ollama at x answered HTTP 500")])
        with self.assertRaises(RuntimeError):
            chat(model, self.board, "Hello")
        self.assertEqual(len(model.calls), 1)

    def test_prompt_says_actions_are_plain_json_not_tool_calls(self):
        self.assertIn("no function-calling tools", CHAT_SYSTEM_PROMPT)

    def test_prompt_knows_how_to_develop_storylines_from_a_board(self):
        for idea in ("Story developer", "open threads", "logline",
                     "pitch before building", "never retcon"):
            self.assertIn(idea, CHAT_SYSTEM_PROMPT)

    def test_prompt_no_longer_says_board_management_is_impossible(self):
        self.assertNotIn("renaming or deleting the board", CHAT_SYSTEM_PROMPT)
        for tool in ("create_board", "copy_from_board", "open_board", "rename_board", "delete_board"):
            self.assertIn(f'"tool":"{tool}"', CHAT_SYSTEM_PROMPT)


class ConversationMemoryTests(unittest.TestCase):
    """Older turns fold into a cached summary; recent ones stay verbatim."""

    class Summariser:
        label, model = "Test model", "test-1"

        def __init__(self):
            self.calls = []

        def health(self):
            return True, ""

        def complete(self, system, user, *, timeout=120.0, max_tokens=None):
            self.calls.append((system, user))
            if system == ad_memory.MEMORY_SYSTEM_PROMPT:
                return f"- summary {len(self.calls)}"
            return json.dumps({"message": "ok", "actions": []})

    @staticmethod
    def turns(n, start=0):
        return [{"role": "user" if i % 2 == 0 else "assistant", "content": f"turn {i}"}
                for i in range(start, start + n)]

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / ad_memory.MEMORY_FILE

    def tearDown(self):
        self.tmp.cleanup()

    def test_short_history_is_sent_verbatim_without_a_summary_call(self):
        model = self.Summariser()
        summary, recent = ad_memory.condense(model, self.turns(10), self.path)
        self.assertEqual(summary, "")
        self.assertEqual(len(recent), 10)
        self.assertEqual(model.calls, [])

    def test_older_turns_are_summarised_once_and_reused(self):
        model = self.Summariser()
        history = self.turns(ad_memory.KEEP + ad_memory.BATCH)
        summary, recent = ad_memory.condense(model, history, self.path)
        self.assertEqual(summary, "- summary 1")
        self.assertEqual([t["content"] for t in recent],
                         [t["content"] for t in history[-ad_memory.KEEP:]])
        self.assertTrue(self.path.exists())
        # Two more turns: under a batch, so no new call, and the two turns
        # that rolled out of the verbatim window are still sent verbatim.
        more = history + self.turns(2, start=len(history))
        summary, recent = ad_memory.condense(model, more, self.path)
        self.assertEqual(len(model.calls), 1)
        self.assertEqual(summary, "- summary 1")
        self.assertEqual(len(recent), ad_memory.KEEP + 2)

    def test_cleared_chat_starts_the_memory_over(self):
        model = self.Summariser()
        ad_memory.condense(model, self.turns(ad_memory.KEEP + ad_memory.BATCH), self.path)
        summary, recent = ad_memory.condense(model, self.turns(2, start=100), self.path)
        self.assertEqual(summary, "")
        self.assertEqual(len(recent), 2)

    def test_prompt_runs_from_most_stable_to_most_volatile(self):
        # A cached prompt prefix is reused only up to the first difference, so
        # the board (changes on edits) must come before the conversation (grows
        # every message) or each message re-reads the whole board.
        board = default_board("Crossing")
        board["shots"] = [default_shot(board["defaults"])]
        model = self.Summariser()
        chat(model, board, "Next?", history=self.turns(ad_memory.KEEP + ad_memory.BATCH),
             memory_path=self.path)
        user = model.calls[-1][1]
        order = ["CURRENT STORYBOARD", "OTHER STORYBOARDS", "CONVERSATION MEMORY",
                 "RECENT CONVERSATION", "RENDER STATE", "USER:\nNext?"]
        self.assertEqual([user.index(part) for part in order],
                         sorted(user.index(part) for part in order))

    def test_render_state_is_kept_out_of_the_cacheable_board(self):
        board = default_board("Crossing")
        shot = default_shot(board["defaults"])
        board["shots"] = [shot]
        model = FakeLLM(json.dumps({"message": "ok", "actions": []}))
        chat(model, board, "Status?", selected_id=shot["id"])
        user = model.calls[-1][1]
        story, state = user.split("RENDER STATE:\n")
        self.assertNotIn("needsRender", story)
        self.assertNotIn("estimatedRenderSeconds", story)
        self.assertNotIn("selectedShotId", story)
        self.assertIn(shot["id"], state.split("USER:")[0])
        self.assertIn('"needsRender":[{', state)  # an unrendered shot needs one

    def test_render_state_changes_leave_the_board_text_alone(self):
        board = default_board("Crossing")
        shot = default_shot(board["defaults"])
        board["shots"] = [shot]
        first, first_state = split_render_state(compact_board_context(board, shot["id"]))
        shot["outputs"] = ["clip.mp4"]
        second, second_state = split_render_state(compact_board_context(board, None))
        self.assertEqual(first, second)  # the cacheable part did not move
        self.assertEqual(first_state["selectedShotId"], shot["id"])
        self.assertIsNone(second_state["selectedShotId"])

    def test_context_drops_empty_fields_and_lists_reference_tags(self):
        board = default_board("Crossing")
        shot = default_shot(board["defaults"])
        shot["referenceImages"] = [{"tag": "Sedan", "label": "Sedan.png"}]
        board["shots"] = [shot]
        ctx = compact_board_context(board)["shots"][0]
        self.assertEqual(ctx["refs"], ["@Sedan"])
        self.assertNotIn("dialogue", ctx)
        self.assertNotIn("hasStartFrame", ctx)
        self.assertIn("needsRender", ctx)

    def test_chat_reads_the_in_app_prompt_guide(self):
        self.assertIn("STORYBOARD PROMPT GUIDE", CHAT_SYSTEM_PROMPT)
        self.assertIn("- Medium close-up (MCU):", CHAT_SYSTEM_PROMPT)
        # A copyable example survives as "Label: `text`", whatever its wording.
        self.assertRegex(CHAT_SYSTEM_PROMPT, r"\n[A-Z][^\n:`]+: `[^`\n]{20,}`")
        self.assertNotIn("<svg", CHAT_SYSTEM_PROMPT)
        self.assertNotIn("helpClose", CHAT_SYSTEM_PROMPT)

    def test_chat_knows_the_h3_rules(self):
        self.assertIn("No negative prompt exists", CHAT_SYSTEM_PROMPT)
        self.assertIn("Settings → Soundtrack", CHAT_SYSTEM_PROMPT)

    def test_chat_can_propose_a_timed_accent_and_a_precise_effect(self):
        board = default_board("Crossing")
        first = default_shot(board["defaults"])
        second = default_shot(board["defaults"])
        path = "crossing/refs/latch.wav"
        first["soundEffects"] = [{"path": path, "label": "Latch", "at": 0, "volume": 1}]
        second.update(locked=True, trimIn=0.4)
        board["shots"] = [first, second]
        accent = "Low room tone.\n[00:02.400] a distant siren passes."
        model = FakeLLM(json.dumps({"message": "Two timed cues.", "actions": [
            {"tool": "update_shot", "shotId": first["id"], "fields": {"soundNote": accent}},
            {"tool": "update_shot", "shotId": second["id"], "fields": {
                "soundEffects": [{"path": path, "at": 2.4, "volume": 1}]}},
        ]}))
        result = chat(model, board, "A siren at 2.4 in scene 1 and the latch 2 seconds into the kept scene 2.")
        system, user, _ = model.seen
        self.assertIn("[MM:SS.mmm] description", system)
        self.assertIn("subtract", system)
        self.assertIn(path, user)
        self.assertEqual(result["actions"][0]["fields"]["soundNote"], accent)
        self.assertEqual(result["actions"][1]["fields"]["soundEffects"],
                         [{"path": path, "label": "Latch", "at": 2.4, "volume": 1}])


class VideoSkillsTests(unittest.TestCase):
    def setUp(self):
        self.board=default_board("Music")
        self.shot=default_shot(self.board["defaults"])
        self.board['videoRecreation'] = True
        self.shot.update(referenceVideos=[{"path":"music/refs/clip.mp4","label":"clip.mp4"}],
                         followReferenceSinging=True, frames=90, trimOut=.75,
                         sourceVideo={"path":"music/refs/source.mp4","startFrame":100,"endFrame":172,"fps":24})
        self.board["styleRefs"]=[{"path":"music/refs/source.mp4","label":"source.mp4"}]
        self.board["shots"]=[self.shot]

    def test_context_names_video_tokens_singing_and_import_timing(self):
        ctx=compact_board_context(self.board,self.shot['id'])
        shot=ctx['shots'][0]
        self.assertTrue(shot['followReferenceSinging'])
        self.assertEqual(shot['referenceVideos'][0]['token'],'<Video 1>')
        self.assertEqual(shot['sourceVideo']['startFrame'],100)
        self.assertEqual(shot['trimOut'],.75)
        self.assertEqual(shot['cutSeconds'],3)
        self.assertEqual(ctx['referenceLibrary'][0]['path'],'music/refs/source.mp4')

    def test_ad_can_update_singing_trim_and_known_video_references(self):
        actions=validate_actions([{'tool':'update_shot','shotId':self.shot['id'],'fields':{
            'followReferenceSinging':True,'trimOut':18,'referenceVideos':[{'path':'music/refs/source.mp4','url':'evil'}]}}],self.board)
        fields=actions[0]['fields']
        self.assertTrue(fields['followReferenceSinging'])
        self.assertEqual(fields['trimOut'],18)
        self.assertNotIn('url',fields['referenceVideos'][0])
        bad=validate_actions([{'tool':'update_shot','shotId':self.shot['id'],'fields':{
            'followReferenceSinging':'true','trimIn':-3,'referenceVideos':[{'path':'invented.mp4'}]}}],self.board)
        self.assertEqual(bad,[])

    def test_import_opens_review_for_known_video_only(self):
        valid={'tool':'import_video_scenes','referencePath':'music/refs/source.mp4','templateShotId':self.shot['id']}
        self.assertEqual(validate_actions([valid],self.board),[valid])
        self.assertEqual(validate_actions([{**valid,'referencePath':'invented.mp4'}],self.board),[])
        self.assertEqual(validate_actions([{**valid,'templateShotId':'invented'}],self.board),[])
        from server.storyboard_chat import _separate_render_from_edits
        edit={'tool':'update_shot','shotId':self.shot['id'],'fields':{'prompt':'New'}}
        self.assertEqual(_separate_render_from_edits([edit,valid])[0],[edit])

    def test_knowledge_explains_actual_ui_and_singing_constraints(self):
        for text in ('Add viewpoint','Use video','Detect camera cuts','followReferenceSinging=true','trimOut','no separate video chooser','cannot hear the audio'):
            self.assertIn(text,CHAT_SYSTEM_PROMPT)


class ClipReviewTests(unittest.TestCase):
    """The AD sees the rendered clip as evenly spaced, time-labelled frames."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.data = Path(self.tmp.name) / "projects"
        self.board = default_board("Review")
        self.board["shots"] = [default_shot(self.board["defaults"]) for _ in range(3)]
        for i, s in enumerate(self.board["shots"], 1):
            s["title"] = f"Shot {i}"

    def tearDown(self):
        self.tmp.cleanup()

    def render(self, number, seconds=2):
        """A real clip where the store would put it, and its /media/ URL."""
        import shutil
        import subprocess
        if not shutil.which("ffmpeg"):
            self.skipTest("ffmpeg not on PATH")
        shot_dir = self.data / "review" / "shots" / f"{number:02d}"
        shot_dir.mkdir(parents=True)
        subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi", "-i",
                        f"testsrc=size=320x180:rate=24:duration={seconds}",
                        "-pix_fmt", "yuv420p", str(shot_dir / "clip.mp4")], check=True)
        shot = self.board["shots"][number - 1]
        shot["outputs"] = [f"/media/review/shots/{number:02d}/Review - scene {number:02d} - clip.mp4?t=1"]
        shot["frames"] = seconds * 24
        return shot

    def test_picks_the_focused_shot_and_any_scene_named_by_number(self):
        from server.storyboard_chat import _shots_to_review
        sel = self.board["shots"][0]["id"]
        self.assertEqual([n for n, _ in _shots_to_review(self.board, sel, "tidy it up")], [1])
        self.assertEqual([n for n, _ in _shots_to_review(self.board, sel, "compare with scene 3")], [1, 3])
        self.assertEqual([n for n, _ in _shots_to_review(self.board, None, "review shot #2")], [2])
        # out of range, and no duplicate of the focused shot
        self.assertEqual([n for n, _ in _shots_to_review(self.board, sel, "scene 9 and scene 1")], [1])

    def test_continuity_follows_chains_and_reviews_only_kept_frames(self):
        from server.storyboard_chat import _shots_to_review, _chat_clip_frames
        a, c = self.render(1), self.render(3)
        c.update(startRef={"kind": "chain", "from": a["id"]}, trimIn=0.5, trimOut=0.25)
        picks = _shots_to_review(self.board, c["id"], "/continuity")
        self.assertEqual([n for n, _ in picks], [1, 3])
        out = Path(self.tmp.name) / "frames"
        out.mkdir()
        _, labels = _chat_clip_frames(self.board, c["id"], "/continuity", self.data, out)
        scene = [x for x in labels if "Scene 3 " in x]
        self.assertIn("at 0.5s", scene[0])
        self.assertIn("at 1.7s", scene[-1])
        self.assertIn("kept frames 12–41", scene[-1])

    def test_frames_are_labelled_with_their_time(self):
        from server.storyboard_chat import CLIP_REVIEW_FRAMES, _chat_clip_frames
        self.render(2)
        out = Path(self.tmp.name) / "frames"
        out.mkdir()
        files, labels = _chat_clip_frames(self.board, None, "review scene 2", self.data, out)
        self.assertEqual(len(files), CLIP_REVIEW_FRAMES)
        self.assertTrue(all(f.is_file() and f.stat().st_size for f in files))
        self.assertIn('Scene 2 ("Shot 2") rendered clip, frame 1 of', labels[0])
        self.assertIn("at 0.0s of 2.0s", labels[0])
        self.assertIn(f"frame {CLIP_REVIEW_FRAMES} of {CLIP_REVIEW_FRAMES}", labels[-1])

    def test_unrendered_shot_and_escaping_paths_give_no_frames(self):
        from server.storyboard_chat import _chat_clip_frames, _rendered_clip
        out = Path(self.tmp.name) / "frames"
        out.mkdir()
        self.assertEqual(_chat_clip_frames(self.board, None, "review scene 1", self.data, out), ([], []))
        self.board["shots"][0]["outputs"] = ["/media/../../etc/clip.mp4"]
        self.assertIsNone(_rendered_clip(self.board["shots"][0], self.data))

    def test_ad_samples_reference_video_without_claiming_audio_access(self):
        from server.storyboard_chat import _chat_reference_video_frames
        shot=self.render(1)
        shot['referenceVideos']=[{'path':'review/shots/01/clip.mp4'}]
        work=Path(self.tmp.name)/'reference-review'
        work.mkdir()
        files,labels=_chat_reference_video_frames(self.board,shot['id'],'review source',self.data,work)
        self.assertEqual(len(files),3)
        self.assertTrue(all(p.is_file() for p in files))
        self.assertTrue(all('reference <Video 1>' in label and 'audio is not attached' in label for label in labels))
        shot['referenceVideos']=[{'path':'../../outside.mp4'}]
        self.assertEqual(_chat_reference_video_frames(self.board,shot['id'],'',self.data,work),([],[]))

    def test_chat_sends_clip_frames_with_the_message(self):
        self.render(1)
        sent = {}

        class VisionLLM(FakeLLM):
            def complete_with_media(self, system, user, *, images=None, timeout=300.0):
                sent["images"], sent["user"] = list(images or []), user
                return json.dumps({"message": "seen", "actions": []})

        reply = chat(VisionLLM("unused"), self.board, "review this clip",
                     selected_id=self.board["shots"][0]["id"], data_dir=self.data)
        self.assertEqual(reply["message"], "seen")
        self.assertTrue(sent["images"])
        self.assertIn("rendered clip", sent["user"])
        self.assertIn("you CAN review what the clip shows", sent["user"])
        # frames live in a temporary folder that is gone after the turn
        self.assertFalse(any(p.exists() for p in sent["images"]))


class ProjectFileTests(unittest.TestCase):
    """write_file / make_folder / write_acestep_preset proposals."""

    def setUp(self):
        self.board = default_board("Songs")
        self.caption = ("Female vocals. Mid-tempo jazz swing with walking upright bass, brushed snare and "
                        "piano. Sung in English by one woman in her thirties.")

    def test_file_actions_are_checked_and_the_preset_is_built(self):
        notes = []
        actions = validate_actions([
            {"tool": "make_folder", "path": "music"},
            {"tool": "write_file", "path": "music/song-acestep.txt", "content": "[Verse 1]\nLa la"},
            {"tool": "write_acestep_preset", "path": "music/song-acestep-preset.json", "caption": self.caption,
             "lyrics": "[Verse 1 - female vocal]\nLa la\nLa lo", "bpm": 130, "keyscale": "Bb major",
             "duration": 30, "overwrite": True},
            {"tool": "write_file", "path": "../outside.txt", "content": "x"},
            {"tool": "write_file", "path": "shots/01/x.txt", "content": "x"},
            {"tool": "write_file", "path": "music/a.mp3", "content": "x"},
            {"tool": "write_file", "path": "music/empty.txt", "content": "  "},
            {"tool": "write_file", "path": "music/bad.json", "content": "{nope"},
        ], self.board, notes=notes)
        self.assertEqual([a["tool"] for a in actions], ["make_folder", "write_file", "write_file"])
        self.assertEqual(actions[0]["path"], "music")
        self.assertEqual(actions[1], {"tool": "write_file", "path": "music/song-acestep.txt",
                                      "overwrite": False, "content": "[Verse 1]\nLa la\n"})
        preset = json.loads(actions[2]["content"])
        self.assertTrue(actions[2]["overwrite"])
        self.assertEqual((preset["bpm"], preset["keyscale"], preset["duration"]), (130, "Bb major", 30))
        self.assertEqual(preset["audio_cover_strength"], 1.0)
        self.assertIn("130 BPM", actions[2]["summary"])
        self.assertEqual(len(notes), 5, notes)

    def test_a_preset_that_is_not_json_or_has_no_lyrics_is_dropped(self):
        notes = []
        self.assertEqual(validate_actions([
            {"tool": "write_acestep_preset", "path": "music/p.txt", "caption": self.caption, "lyrics": "[V]\nLa"},
            {"tool": "write_acestep_preset", "path": "music/p.json", "caption": self.caption},
        ], self.board, notes=notes), [])
        self.assertEqual(len(notes), 2, notes)

    def test_file_actions_survive_beside_edits(self):
        actions = validate_actions([
            {"tool": "set_board_fields", "fields": {"renderStyle": "Black and white."}},
            {"tool": "write_file", "path": "music/notes.md", "content": "# Notes"},
        ], self.board)
        kept, removed = _separate_render_from_edits(actions)
        self.assertEqual([a["tool"] for a in kept], ["set_board_fields", "write_file"])
        self.assertFalse(removed)

    def test_write_captions_becomes_an_srt_file(self):
        notes = []
        (srt, wrong) = validate_actions([
            {"tool": "write_captions", "path": "youtube/youtube-captions.srt", "songEnd": "2:30",
             "cues": [{"start": "0:06.46", "text": "In the fifties"}, {"start": "2:19.2", "text": "[Instrumental ending]"}]},
            {"tool": "write_captions", "path": "youtube/captions.txt", "cues": [{"start": 1, "text": "x"}]},
            {"tool": "write_captions", "path": "youtube/empty.srt", "cues": []},
        ], self.board, notes=notes) + [None]
        self.assertEqual(srt["tool"], "write_file")
        self.assertTrue(srt["content"].startswith("1\n00:00:06,460 --> 00:00:11,960\nIn the fifties\n"))
        self.assertIn("00:02:19,200 --> 00:02:30,000\n[Instrumental ending]", srt["content"])
        self.assertIn("2 captions (1 sung)", srt["summary"])
        self.assertIsNone(wrong)
        self.assertEqual(len(notes), 2, notes)

    def test_captions_keep_measured_ends_and_stop_at_the_complete_export(self):
        self.board["finalVideo"] = {"seconds": 146, "partial": False}
        self.assertEqual(compact_board_context(self.board)["finalVideoSeconds"], 146)
        actions = validate_actions([{
            "tool": "write_captions", "path": "youtube/captions.srt", "songEnd": 150,
            "cues": [
                {"start": 6.46, "end": 10.22, "text": "First line"},
                {"start": 10.22, "end": 10.4, "text": "Short measured line"},
                {"start": 10.4, "end": 11, "text": "Next line"},
                {"start": 145.9, "text": "[Instrumental ending]"},
            ],
        }], self.board)
        content = actions[0]["content"]
        self.assertIn("00:00:06,460 --> 00:00:10,220\nFirst line", content)
        self.assertIn("00:00:10,220 --> 00:00:10,400\nShort measured line", content)
        self.assertIn("00:02:25,900 --> 00:02:26,000\n[Instrumental ending]", content)
        self.board["finalVideo"]["partial"] = True
        self.assertNotIn("finalVideoSeconds", compact_board_context(self.board))

    def test_the_ad_can_read_project_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            (folder / "work" / "timing").mkdir(parents=True)
            (folder / "work" / "timing" / "line-times.json").write_text('[{"n":1,"start":6.46}]')
            model = FakeLLM([
                json.dumps({"message": "", "actions": [], "readFiles": ["work/timing/line-times.json", "../x.txt"]}),
                json.dumps({"message": "Read it.", "actions": []}),
            ])
            result = chat(model, self.board, "Make captions", project_dir=folder)
        self.assertEqual(result["message"], "Read it.")
        followup = model.calls[1][1]
        self.assertIn('FILE work/timing/line-times.json:\n[{"n":1,"start":6.46}]', followup)
        self.assertIn("FILE ../x.txt: not a text file in this project", followup)
        self.assertIn("work/timing/line-times.json", model.calls[0][1])   # listed three levels deep

    def test_the_ad_sees_the_project_files_and_knows_the_tools(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            (folder / "music").mkdir()
            (folder / "music" / "song-acestep.txt").write_text("x")
            model = FakeLLM(json.dumps({"message": "ok", "actions": []}))
            chat(model, self.board, "Write me a song", project_dir=folder)
        system, user = model.calls[0][0], model.calls[0][1]
        self.assertIn('PROJECT FILES:\n["music/","music/song-acestep.txt"]', user)
        for words in ('"tool":"write_acestep_preset"', '"tool":"write_file"', '"tool":"make_folder"',
                      '"tool":"write_captions"', "readFiles", "Captions (.srt) for a music video",
                      "Writing a song for ACE-Step", "[Intro - short 4 bar instrumental, no vocals]"):
            self.assertIn(words, system)


class MusicVideoTests(unittest.TestCase):
    """Laying scenes along the user's own song: the AD is told how, sees
    where each scene sits in it, and gives lengths in seconds."""

    def setUp(self):
        self.board = default_board("Nothing on Me")
        gwen = default_character("Gwen", "Platinum curls.")
        self.board["characters"] = [gwen]
        intro, verse = default_shot(self.board["defaults"]), default_shot(self.board["defaults"])
        intro.update(title="Intro", frames=124, muteAudio=True)
        verse.update(title="Verse", frames=192, trimOut=0.5, muteAudio=True, characterIds=[gwen["id"]],
                     dialogue="Born on a Tuesday.", dialogueSource="native")
        self.board["shots"] = [intro, verse]
        self.board["assembly"] = {"backgroundAudio": {"path": "b/refs/song.mp3", "label": "song.mp3"}}
        self.board["soundtrack"] = {"enabled": True, "source": "upload", "lipSync": True}

    def test_ad_uses_matching_cached_words_with_trim_and_correct_chorus(self):
        from server import song_words
        b = self.board
        verse = b["shots"][1]
        verse.update(trimIn=.25, dialogue="", songVocalBy="Choir", songVocalWords="Amen")
        b["assembly"]["backgroundAudio"]["contentHash"] = "a"*64
        ctx = compact_board_context(b)["shots"][1]
        self.assertEqual(ctx["songWindow"], [4.9167, 8.0])
        self.assertEqual(ctx["songVocalBy"], "Choir")
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            cache = root / song_words.CACHE_DIR
            cache.mkdir(parents=True)
            data = {"words": [{"start": 5.25, "w": "Amen"}, {"start": 20, "w": "Later"}]}
            (cache / f"words-{'a'*16}-v{song_words.VERSION}.json").write_text(json.dumps(data))
            model = FakeLLM('{"message":"ok","actions":[]}')
            chat(model, b, "Review the verse", selected_id=verse["id"], project_dir=root)
            self.assertIn('"cachedWords":{"2":[[0.333,"Amen"]]}', model.seen[1])
            b["assembly"]["backgroundAudio"]["contentHash"] = "b"*64
            self.assertEqual(song_words.cached_words(b, root), [])

    def test_prompt_teaches_the_music_video_workflow(self):
        for phrase in ("Music video sung to the user's own song", "You cannot hear the song",
                       "cutSeconds", "muteAudio", 'dialogueSource "native"', "lips stay closed",
                       "needs no Cast voice clip", "soundtrack.cutLength"):
            self.assertIn(phrase, CHAT_SYSTEM_PROMPT)

    def test_context_shows_the_song_and_where_each_scene_sits_in_it(self):
        context = compact_board_context(self.board)
        self.assertEqual(context["soundtrack"],
                         {"enabled": True, "source": "upload", "file": "song.mp3", "lipSync": True,
                          "cutLength": round(124 / 24 + 7.5, 3)})
        intro, verse = context["shots"]
        self.assertEqual(intro["cutStart"], 0)
        self.assertNotIn("singsToSoundtrack", intro)          # nobody sings: left out, like other false flags
        self.assertEqual(verse["cutStart"], round(124 / 24, 3))
        self.assertTrue(verse["singsToSoundtrack"])
        self.assertTrue(verse["muteAudio"])
        self.assertEqual(verse["cutSeconds"], 7.5)

    def test_a_board_without_a_song_carries_none_of_it(self):
        plain = default_board("Plain")
        plain["shots"] = [default_shot(plain["defaults"])]
        context = compact_board_context(plain)
        self.assertEqual(context["soundtrack"], {"enabled": False})
        for key in ("cutStart", "singsToSoundtrack", "muteAudio"):
            self.assertNotIn(key, context["shots"][0])

    def test_cut_seconds_becomes_legal_frames_and_a_trim(self):
        gid = self.board["characters"][0]["id"]
        (action,) = validate_actions([{"tool": "add_shot", "shot": {
            "title": "Chorus", "prompt": "Gwen sings.", "dialogue": "Nothing on me.", "characterIds": [gid],
            "dialogueSource": "native", "muteAudio": True, "cutSeconds": 7.9167}}], self.board)
        shot = action["shot"]
        self.assertEqual((shot["frames"], shot["trimIn"], shot["trimOut"]), (192, 0.0, 0.0833))
        self.assertEqual(shot["frames"] % 17, 5)
        self.assertNotIn("cutSeconds", shot)
        self.assertEqual((shot["dialogueSource"], shot["muteAudio"]), ("native", True))
        # Longer than a clip can be: capped at the 15-second limit, nothing trimmed.
        (long,) = validate_actions([{"tool": "update_shot", "shotId": self.board["shots"][0]["id"],
                                     "fields": {"cutSeconds": 20}}], self.board)
        self.assertEqual((long["fields"]["frames"], long["fields"]["trimOut"]), (362, 0.0))

    def test_the_line_start_inside_a_scene_can_be_set_and_cleared(self):
        self.assertIn("dialogueAt", CHAT_SYSTEM_PROMPT)
        verse = self.board["shots"][1]

        def proposed(value):
            actions = validate_actions([{"tool": "update_shot", "shotId": verse["id"],
                                         "fields": {"dialogueAt": value, "title": "Verse"}}], self.board)
            return actions[0]["fields"]

        self.assertEqual(proposed(3.7)["dialogueAt"], 3.7)
        self.assertEqual(proposed(2)["dialogueAt"], 2.0)
        self.assertEqual(proposed(0)["dialogueAt"], 0.0)                    # clears it
        for bad in ("3.7", True, -1, 15.5, float("nan"), None):
            self.assertNotIn("dialogueAt", proposed(bad))
        # Unset, the context leaves it out; set, the AD sees it and the clip counts as changed.
        self.assertNotIn("dialogueAt", compact_board_context(self.board)["shots"][1])
        before = render_fingerprint(verse, self.board)
        verse["dialogueAt"] = 3.7
        self.assertEqual(compact_board_context(self.board)["shots"][1]["dialogueAt"], 3.7)
        self.assertNotEqual(render_fingerprint(verse, self.board), before)

    def test_cut_end_lays_new_scenes_end_to_end_without_drift(self):
        # The cut so far ends at 124/24 + 7.5 = 12.667 s. Ends copied from a lyric file:
        ends = ["0:19.1", 23.0, "[00:26.9]", 31.8]
        actions = validate_actions([{"tool": "add_shot", "shot": {
            "title": f"Scene {i}", "prompt": "Gwen sings.", "dialogue": "La la.", "cutEnd": end}}
            for i, end in enumerate(ends)], self.board)
        at = 124 / 24 + 7.5
        for action, end in zip(actions, [19.1, 23.0, 26.9, 31.8]):
            shot = action["shot"]
            self.assertEqual(shot["frames"] % 17, 5)
            self.assertNotIn("cutEnd", shot)
            at += shot["frames"] / 24 - shot["trimIn"] - shot["trimOut"]
            self.assertLess(abs(at - end), 0.5 / 24 + 1e-6)      # within half a frame, every time
        # ... and a new scene on a singing board is muted and voiced by the video model.
        self.assertEqual({(a["shot"]["muteAudio"], a["shot"]["dialogueSource"]) for a in actions},
                         {(True, "native")})

    def test_new_scene_defaults_only_on_a_board_that_sings(self):
        self.board["soundtrack"]["lipSync"] = False
        (action,) = validate_actions([{"tool": "add_shot", "shot": {
            "title": "Plain", "prompt": "A wide shot.", "dialogue": "Hello."}}], self.board)
        self.assertNotIn("muteAudio", action["shot"])
        self.assertNotIn("dialogueSource", action["shot"])
        # An explicit choice on a singing board is kept.
        self.board["soundtrack"]["lipSync"] = True
        (action,) = validate_actions([{"tool": "add_shot", "shot": {
            "title": "Greeting", "prompt": "She waves.", "dialogue": "Good evening.", "muteAudio": False}}], self.board)
        self.assertFalse(action["shot"]["muteAudio"])

    def test_a_cut_end_before_the_cut_so_far_is_reported(self):
        notes = []
        (action,) = validate_actions([{"tool": "add_shot", "shot": {
            "title": "Late", "prompt": "Gwen sings.", "cutEnd": 5.0}}], self.board, notes=notes)
        self.assertNotIn("frames", action["shot"])
        self.assertTrue(any("already" in n for n in notes))

    def test_proposed_prompts_get_a_blank_line_between_sections(self):
        from server.backends.h3_prompt import _flow
        written = ("Camera Direction & Framing: A waist-up shot of Gwen.\n"
                   "Setting: A glittering stage.\n  \n\n"
                   "Pose / Action: Gwen sings, then claps once.  ")
        spaced = ("Camera Direction & Framing: A waist-up shot of Gwen.\n\n"
                  "Setting: A glittering stage.\n\n"
                  "Pose / Action: Gwen sings, then claps once.")
        sid = self.board["shots"][0]["id"]
        added, updated, board = validate_actions([
            {"tool": "add_shot", "shot": {"title": "A", "prompt": written}},
            {"tool": "update_shot", "shotId": sid, "fields": {"prompt": written}},
            {"tool": "create_board", "name": "Spaced", "shots": [{"title": "B", "prompt": written}]},
        ], self.board, set(), "sample-board")
        for prompt in (added["shot"]["prompt"], updated["fields"]["prompt"], board["shots"][0]["prompt"]):
            self.assertEqual(prompt, spaced)
        # H3 is sent the same paragraph either way.
        self.assertEqual(_flow(spaced), _flow(written))
        # A label word inside a sentence is not split off.
        (plain,) = validate_actions([{"tool": "add_shot", "shot": {
            "title": "C", "prompt": "Pose / Action: She checks the Setting: dial."}}], self.board)
        self.assertEqual(plain["shot"]["prompt"], "Pose / Action: She checks the Setting: dial.")

    def test_bad_values_for_the_new_fields_are_dropped(self):
        sid = self.board["shots"][0]["id"]
        actions = validate_actions([{"tool": "update_shot", "shotId": sid, "fields": {
            "dialogueSource": "sung", "muteAudio": "yes", "cutSeconds": -3, "title": "Intro B"}}], self.board)
        self.assertEqual(actions, [{"tool": "update_shot", "shotId": sid, "fields": {"title": "Intro B"}}])


class ArrangingScenes(unittest.TestCase):
    def setUp(self):
        self.board = {"defaults": {"frames": 120}, "characters": [], "shots": [
            {"id": f"s{n}", "title": f"T{n}", "frames": 120, "prompt": "x"} for n in range(1, 6)]}

    def check(self, *actions):
        notes = []
        return validate_actions(list(actions), self.board, notes=notes), notes

    def test_deletes_and_moves_come_first_and_name_their_scenes(self):
        clean, _ = self.check(
            {"tool": "update_shot", "shotId": "s1", "fields": {"title": "New"}},
            {"tool": "delete_shots", "shotIds": ["s2", "s3"]},
            {"tool": "move_shots", "shotIds": ["s5"], "beforeShotId": "s1"})
        self.assertEqual([a["tool"] for a in clean], ["delete_shots", "move_shots", "update_shot"])
        self.assertEqual(clean[0]["summary"], "Delete scene 2 “T2”, scene 3 “T3”")
        self.assertEqual(clean[1]["summary"], "Move scene 5 “T5” before scene 1 “T1”")

    def test_unknown_scenes_and_edits_to_a_deleted_one_are_left_out(self):
        clean, notes = self.check(
            {"tool": "delete_shots", "shotIds": ["nope"]},
            {"tool": "delete_shots", "shotId": "s2"},
            {"tool": "move_shots", "shotIds": ["s1"], "afterShotId": "s2"},
            {"tool": "update_shot", "shotId": "s2", "fields": {"title": "New"}})
        self.assertEqual([(a["tool"], a["shotIds"]) for a in clean], [("delete_shots", ["s2"])])
        self.assertEqual(len([n for n in notes if "left out" in n]), 2)

    def test_a_locked_scene_that_would_move_stops_all_of_them(self):
        self.board["shots"][3]["locked"] = True
        clean, notes = self.check({"tool": "delete_shots", "shotIds": ["s2"]})
        self.assertEqual(clean, [])
        self.assertIn("locked", notes[0])
        self.assertEqual(len(self.check({"tool": "delete_shots", "shotIds": ["s5"]})[0]), 1)

    def test_a_new_scene_takes_a_deleted_ones_place(self):
        for place in ({"afterShotId": "s2"}, {"beforeShotId": "s2"}, {"afterShotId": "s1"}):
            clean, _ = self.check({"tool": "add_shot", "shot": {"title": "N", "prompt": "y"}, **place},
                                  {"tool": "delete_shots", "shotIds": ["s2"]})
            self.assertEqual(clean[1]["beforeShotId"], "s3")

    def test_a_soundtrack_board_warns_and_a_broken_chain_is_said(self):
        self.board["soundtrack"] = {"enabled": True}
        self.board["shots"][2]["startRef"] = {"kind": "chain", "from": "s2"}
        _, notes = self.check({"tool": "delete_shots", "shotIds": ["s2"]})
        self.assertTrue(any("5.17s earlier" in n for n in notes), notes)
        self.assertTrue(any("Shot 3 “T3” starts from the last frame" in n for n in notes), notes)

    def test_no_render_in_the_same_proposal(self):
        clean, _ = self.check({"tool": "delete_shots", "shotIds": ["s2"]}, {"tool": "start_render"})
        kept, dropped = _separate_render_from_edits(clean)
        self.assertTrue(dropped)
        self.assertEqual([a["tool"] for a in kept], ["delete_shots"])


if __name__ == "__main__":
    unittest.main()
