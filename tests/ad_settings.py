"""The AD's reach into the page's settings: board settings (update_settings),
and the scene and cast fields the editor has that it lacked (who speaks, dub
mode, chained start frame, sound effects, a voice clip's transcript).

Run:  python3 tests/ad_settings.py
"""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from server import ad_settings  # noqa: E402
from server.store import Store, default_shot, render_fingerprint  # noqa: E402
from server.storyboard_chat import (  # noqa: E402
    CHAT_SYSTEM_PROMPT, _separate_render_from_edits, compact_board_context, validate_actions,
)


class Board(unittest.TestCase):
    """Three rendered, current scenes on a 960x544 board, two cast members."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.store = Store(workspace=root, data_dir=root)
        self.slug, board = self.store.create("Settings")
        board["characters"] = [{"id": "c1", "name": "Gwen", "description": ""},
                               {"id": "c2", "name": "Sam", "description": ""}]
        board["shots"] = [dict(default_shot(board["defaults"]), title=t, characterIds=["c1", "c2"])
                          for t in ("One", "Two", "Three")]
        board["shots"][0]["soundEffects"] = [
            {"path": "uploads/whoosh.wav", "url": "/media/uploads/whoosh.wav", "label": "whoosh.wav", "at": 1.0, "volume": 1}]
        self.store.save(self.slug, board)
        board = self.store.load(self.slug)
        for n, shot in enumerate(board["shots"], 1):
            shot.update(status="done", outputs=[f"/media/{self.slug}/shots/{n:02d}/clip.mp4"])
            shot["renderFingerprint"] = render_fingerprint(shot, board)
        self.store.save(self.slug, board)
        self.board = self.store.load(self.slug)
        self.ids = [s["id"] for s in self.board["shots"]]

    def tearDown(self):
        self.tmp.cleanup()

    def check(self, *actions):
        notes: list[str] = []
        return validate_actions(list(actions), self.board, notes=notes), notes


class Settings(Board):
    def test_each_name_lands_where_the_page_control_writes_it(self):
        (action,), notes = self.check({"tool": "update_settings", "settings": {
            "draft": True, "lipSync": True, "soundtrackVolume": 0.3, "titleText": " Hey it's GWEN ",
            "titleGold": "GWEN", "titlePosition": "top", "duckDb": 9, "musicSeed": 42}})
        self.assertEqual(action["set"], {
            "defaults.draft": True, "soundtrack.lipSync": True, "assembly.backgroundVolume": 0.3,
            "assembly.textOverlay.text": "Hey it's GWEN", "assembly.textOverlay.highlight": "GWEN",
            "assembly.textOverlay.position": "top", "soundtrack.duckDb": 9.0, "soundtrack.seed": 42})
        self.assertEqual(list(action["settings"]), ["draft", "lipSync", "soundtrackVolume", "titleText",
                                                    "titleGold", "titlePosition", "duckDb", "musicSeed"])

    def test_a_value_the_control_could_not_hold_is_left_out_with_the_reason(self):
        (action,), notes = self.check({"tool": "update_settings", "settings": {
            "draft": "yes", "soundtrackVolume": 5, "resolution": "1000x1000", "videoEngine": "sora",
            "titleText": "x" * 81, "lock": True, "steps": 8}})
        self.assertEqual(action["settings"], {"steps": 8})
        self.assertEqual(len(notes), 6, notes)  # five values out of range, one unknown name
        self.assertIn("The setting lock was left out: it is not one the AD can change.", notes)

    def test_nothing_valid_means_no_action(self):
        actions, notes = self.check({"tool": "update_settings", "settings": {"draft": 1}})
        self.assertEqual(actions, [])
        self.assertTrue(notes)

    def test_upscaling_needs_a_768p_board(self):
        actions, notes = self.check({"tool": "update_settings", "settings": {"upscale": "1440"}})
        self.assertEqual(actions, [])
        self.assertIn("768p", notes[0])
        (action,), _ = self.check({"tool": "update_settings", "settings": {"resolution": "1344x768", "upscale": "1440"}})
        self.assertEqual(action["settings"]["upscale"], "1440")

    def test_seedvr2_stops_at_2k(self):
        (action,), notes = self.check({"tool": "update_settings", "settings": {
            "resolution": "1344x768", "upscaleMethod": "seedvr2", "upscale": "2160"}})
        self.assertEqual(action["set"]["assembly.upscale.target"], "1440")
        self.assertTrue(any("2K" in n for n in notes))

    def test_the_1080p_export_is_for_boards_under_768p(self):
        (action,), _ = self.check({"tool": "update_settings", "settings": {"export1080": True}})
        self.assertTrue(action["set"]["assembly.upscale1080"])
        self.board["defaults"]["resolution"] = "1344x768"
        actions, notes = self.check({"tool": "update_settings", "settings": {"export1080": True}})
        self.assertEqual(actions, [])

    def test_the_raw_render_mix_for_seedvr2(self):
        (action,), notes = self.check({"tool": "update_settings", "settings": {"upscaleRawBlend": 30}})
        self.assertEqual(action["set"], {"assembly.upscale.rawBlend": 30})
        self.assertNotIn("outdates", action)  # a quick mix at assembly; nothing renders again
        self.assertEqual(notes, [])
        for bad in (101, -5, 33.5, True, "half"):
            actions, notes = self.check({"tool": "update_settings", "settings": {"upscaleRawBlend": bad}})
            self.assertEqual(actions, [], bad)
            self.assertIn("upscaleRawBlend", notes[0])
        self.board["assembly"] = {"upscale": {"target": "1080", "method": "ai"}}
        (action,), notes = self.check({"tool": "update_settings", "settings": {"upscaleRawBlend": 40}})
        self.assertEqual(action["set"], {"assembly.upscale.rawBlend": 40})
        self.assertTrue(any("only takes effect with the SeedVR2" in n for n in notes))
        (action,), notes = self.check({"tool": "update_settings", "settings": {
            "upscaleMethod": "seedvr2", "upscaleRawBlend": 40}})
        self.assertFalse(any("SeedVR2" in n for n in notes))
        self.assertEqual(ad_settings.current({})["upscaleRawBlend"], 50)
        self.assertEqual(ad_settings.current(
            {"assembly": {"upscale": {"rawBlend": 0}}})["upscaleRawBlend"], 0)
        self.assertIn("upscaleRawBlend", CHAT_SYSTEM_PROMPT)

    def test_the_proposal_says_which_rendered_scenes_go_out_of_date(self):
        (action,), notes = self.check({"tool": "update_settings", "settings": {"resolution": "1344x768"}})
        self.assertEqual(action["outdates"], [1, 2, 3])
        self.assertIn("3 rendered scenes out of date: scenes 1, 2 and 3", notes[-1])
        (action,), notes = self.check({"tool": "update_settings", "settings": {"titleText": "Hi", "duck": False}})
        self.assertNotIn("outdates", action)
        self.assertEqual(notes, [])

    def test_the_ad_sees_the_current_values(self):
        self.board["soundtrack"] = {"enabled": True, "source": "upload", "lipSync": True}
        self.board["assembly"] = {"textOverlay": {"enabled": True, "text": "Hi"}}
        settings = compact_board_context(self.board)["settings"]
        self.assertEqual(settings["lipSync"], True)
        self.assertEqual(settings["titleText"], "Hi")
        self.assertEqual(settings["duckDb"], 12)              # the page's default
        self.assertEqual(settings["soundtrackVolume"], 0.15)
        self.assertNotIn("resolution", settings)              # already in "format"

    def test_offered_in_the_prompt_and_applied_with_other_edits(self):
        self.assertIn('{"tool":"update_settings","settings":', CHAT_SYSTEM_PROMPT)
        kept, removed = _separate_render_from_edits([
            {"tool": "update_settings", "settings": {"draft": True}, "set": {"defaults.draft": True}},
            {"tool": "start_render"}])
        self.assertTrue(removed)
        self.assertEqual([a["tool"] for a in kept], ["update_settings"])

    def test_apply_matches_the_paths(self):
        after = ad_settings.apply(self.board, {"assembly.textOverlay.text": "Hi", "defaults.draft": True})
        self.assertEqual(after["assembly"]["textOverlay"]["text"], "Hi")
        self.assertTrue(after["defaults"]["draft"])
        self.assertNotIn("textOverlay", self.board.get("assembly") or {})


class SceneFields(Board):
    def test_the_speaker_has_to_be_in_the_scene(self):
        (action,), _ = self.check({"tool": "update_shot", "shotId": self.ids[1], "fields": {"speakerId": "c2"}})
        self.assertEqual(action["fields"], {"speakerId": "c2"})
        actions, notes = self.check({"tool": "update_shot", "shotId": self.ids[1],
                                     "fields": {"speakerId": "c2", "characterIds": ["c1"]}})
        self.assertNotIn("speakerId", actions[0]["fields"])
        self.assertIn("one of the scene's characters", notes[0])

    def test_dub_mode(self):
        (action,), _ = self.check({"tool": "update_shot", "shotId": self.ids[1],
                                   "fields": {"dubMode": "replace", "title": "Two"}})
        self.assertEqual(action["fields"]["dubMode"], "replace")
        actions, _ = self.check({"tool": "update_shot", "shotId": self.ids[1], "fields": {"dubMode": "loud"}})
        self.assertEqual(actions, [])

    def test_a_chain_starts_from_an_earlier_scene_only(self):
        (action,), _ = self.check({"tool": "update_shot", "shotId": self.ids[2], "fields": {"chainFrom": self.ids[0]}})
        self.assertEqual(action["fields"]["startRef"],
                         {"kind": "chain", "from": self.ids[0], "label": "last frame of shot 1"})
        actions, notes = self.check({"tool": "update_shot", "shotId": self.ids[0], "fields": {"chainFrom": self.ids[2]}})
        self.assertEqual(actions, [])
        self.assertIn("earlier scene", notes[0])

    def test_removing_a_chain_keeps_a_picked_start_frame(self):
        self.board["shots"][2]["startRef"] = {"kind": "chain", "from": self.ids[1]}
        (action,), _ = self.check({"tool": "update_shot", "shotId": self.ids[2], "fields": {"chainFrom": ""}})
        self.assertIsNone(action["fields"]["startRef"])
        self.board["shots"][2]["startRef"] = {"path": "uploads/still.png"}
        actions, _ = self.check({"tool": "update_shot", "shotId": self.ids[2], "fields": {"chainFrom": ""}})
        self.assertEqual(actions, [])

    def test_sound_effects_reuse_a_file_already_on_the_board(self):
        (action,), notes = self.check({"tool": "update_shot", "shotId": self.ids[2], "fields": {"soundEffects": [
            {"path": "uploads/whoosh.wav", "at": 2.5, "volume": 9},
            {"path": "uploads/new.wav", "at": 1}]}})
        self.assertEqual(action["fields"]["soundEffects"], [
            {"path": "uploads/whoosh.wav", "url": "/media/uploads/whoosh.wav", "label": "whoosh.wav",
             "at": 2.5, "volume": 1.0}])
        self.assertIn("Sound effects tab", notes[0])
        (action,), _ = self.check({"tool": "update_shot", "shotId": self.ids[0], "fields": {"soundEffects": []}})
        self.assertEqual(action["fields"]["soundEffects"], [])

    def test_a_locked_scene_takes_sound_effects_and_nothing_else(self):
        self.board["shots"][0]["locked"] = True
        (action,), _ = self.check({"tool": "update_shot", "shotId": self.ids[0], "fields": {"soundEffects": []}})
        self.assertEqual(action["fields"], {"soundEffects": []})
        actions, notes = self.check({"tool": "update_shot", "shotId": self.ids[0],
                                     "fields": {"soundEffects": [], "title": "New"}})
        self.assertEqual(actions, [])
        self.assertIn("locked", notes[0])

    def test_a_new_scene_can_chain_and_name_its_speaker(self):
        (action,), _ = self.check({"tool": "add_shot", "shot": {
            "title": "Four", "characterIds": ["c1"], "speakerId": "c1", "chainFrom": self.ids[2]}})
        self.assertEqual(action["shot"]["speakerId"], "c1")
        self.assertEqual(action["shot"]["startRef"]["from"], self.ids[2])

    def test_the_ad_sees_them(self):
        self.board["shots"][2].update(startRef={"kind": "chain", "from": self.ids[1]}, speakerId="c2", dubMode="replace")
        shots = compact_board_context(self.board)["shots"]
        self.assertEqual(shots[2]["chainFrom"], self.ids[1])
        self.assertEqual((shots[2]["speakerId"], shots[2]["dubMode"]), ("c2", "replace"))
        self.assertEqual(shots[0]["soundEffects"], [{"path": "uploads/whoosh.wav", "label": "whoosh.wav", "at": 1.0, "volume": 1}])
        self.assertNotIn("dubMode", shots[1])

    def test_a_voice_transcript(self):
        (action,), _ = self.check({"tool": "update_character", "characterId": "c1", "fields": {"voiceText": "Hi there."}})
        self.assertEqual(action["fields"], {"voiceText": "Hi there."})


if __name__ == "__main__":
    unittest.main()
