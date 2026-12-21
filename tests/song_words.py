"""The sung-words report, its cache, the AD's words turn, and the warning
when a proposal moves scenes along the song. Whisper itself is not run here:
the words are made up and the driver is a stand-in.

Run:  python3 tests/song_words.py
"""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from server import listen, song_words  # noqa: E402
from server.storyboard_chat import WORDS_CAPABILITY_PROMPT, chat, validate_actions, frames_for_cut  # noqa: E402
from server.store import default_board, default_shot  # noqa: E402


def words(*lines: tuple[float, str], step: float = 0.3) -> dict:
    """Each line's words one *step* apart, starting at its time."""
    out = []
    for at, text in lines:
        for i, w in enumerate(text.split()):
            out.append({"w": w, "start": round(at + i * step, 2), "end": round(at + (i + 1) * step, 2)})
    return {"file": "song.mp3", "model": "test", "seconds": 30.0, "words": out}


#: A verse line, a chorus line, the same chorus line again.
SONG = words((0.4, "I used to make things up"), (8.0, "Can I get a high five?"),
             (18.0, "Can I get a high five?"))


def board(*scenes: tuple[int, str]) -> dict:
    """A board that sings to its song: (kept frames, line) per scene, trimming H3 padding."""
    b = default_board("Song")
    b["soundtrack"] = {"enabled": True, "source": "upload", "lipSync": True}
    b["assembly"] = {"backgroundAudio": {"path": "song.mp3", "contentHash": "h"}}
    b["shots"] = []
    for i, (frames, line) in enumerate(scenes):
        s = dict(default_shot(b["defaults"]), id=f"s{i}", title=f"Scene {i + 1}",
                 muteAudio=True, **frames_for_cut(frames / 24))
        if line:
            s.update(dialogue=line, dialogueSource="native")
        b["shots"].append(s)
    return b


class Report(unittest.TestCase):
    def test_a_scene_on_its_words_matches(self):
        text = song_words.report(SONG, board((144, "I used to make things up"), (36, ""),
                                             (108, "Can I get a high five?"), (132, ""),
                                             (108, "Can I get a high five?"), (192, "")))
        self.assertIn('Scene 1 0:00.0–0:06.0: sings "I used to make things up" → I@0:00.4', text)
        self.assertIn('Scene 5 0:17.5–0:22.0: sings "Can I get a high five?" → Can@0:18.0', text)
        self.assertIn("Scenes whose line is not sung in their stretch: none.", text)
        self.assertNotIn("DOES NOT MATCH", text)

    def test_a_scene_off_its_words_says_where_they_are_sung_nearest_it(self):
        # Scene 3 sits between the two choruses, nearer the second (0:18.0)
        # than the first (0:08.0).
        text = song_words.report(SONG, board((144, "I used to make things up"), (192, ""),
                                             (48, "Can I get a high five?"), (336, "")))
        self.assertIn("Scene 3 0:14.0–0:16.0", text)
        self.assertIn("DOES NOT MATCH: its line is sung at 0:18.0–0:19.8", text)
        self.assertIn("Scenes whose line is not sung in their stretch: scene 3.", text)

    def test_a_line_not_in_the_song_is_said_to_be_missing(self):
        text = song_words.report(SONG, board((158, "Somebody say password")))
        self.assertIn("its line was not heard anywhere in the song", text)

    def test_the_scenes_must_cover_the_song(self):
        text = song_words.report(SONG, board((144, "I used to make things up"), (96, "")))
        self.assertIn("so 0:20.0 of it has no scene", text)
        self.assertIn("Sung after the last scene ends: Can@0:18.0", text)

    def test_a_choir_scene_with_nothing_heard_is_not_a_mismatch(self):
        b = board((158, "I used to make things up"), (24, ""))
        b["shots"][1].update(songVocalBy="the choir", songVocalWords="Wi-Fi!")
        text = song_words.report(SONG, b)
        self.assertIn('choir sings "Wi-Fi!" → (no words) — no words heard here', text)
        self.assertIn("not sung in their stretch: none.", text)

    def test_a_late_entry_suggests_dialogue_at(self):
        text = song_words.report(SONG, board((158, "I used to make things up"), (90, ""),
                                             (17 * 15 + 5, "Can I get a high five?")))
        self.assertNotIn("consider dialogueAt", text.split("Scene 3")[0])
        late = words((8.0, "Can I get a high five?"))               # 8 s of no singing first
        b = board((300, "Can I get a high five?"))
        self.assertIn("the singing starts 8.0s into the scene; consider dialogueAt", song_words.report(late, b))
        b["shots"][0]["dialogueAt"] = 7.6
        self.assertNotIn("consider dialogueAt", song_words.report(late, b))


FAKE_DRIVER = """
import json, sys
json.dump({"model": "fake", "seconds": 3.0, "words": [{"w": "hi", "start": 1.0, "end": 1.2}]},
          open(sys.argv[2], "w"))
"""


class Cache(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.song = self.dir / "song.mp3"
        self.song.write_bytes(b"not really audio")
        self.driver = self.dir / "driver.py"
        self.driver.write_text(FAKE_DRIVER)
        self.tool = {"ok": True, "python": sys.executable, "message": ""}

    def tearDown(self):
        self.tmp.cleanup()

    def test_a_song_is_heard_once_and_read_from_the_project_after(self):
        with patch.object(song_words, "DRIVER", self.driver), patch.object(song_words, "tool", return_value=self.tool):
            first = song_words.analyse(self.song, self.dir)
            self.assertEqual(first["words"][0]["w"], "hi")
            self.assertEqual(len(list((self.dir / "work" / "listen").glob("words-*.json"))), 1)
            self.driver.write_text("raise SystemExit(3)")
            self.assertEqual(song_words.analyse(self.song, self.dir), first)
            self.song.write_bytes(b"a different take")
            with self.assertRaises(RuntimeError):
                song_words.analyse(self.song, self.dir)

    def test_not_installed_says_so(self):
        info = {"ok": False, "python": "", "message": "Whisper (faster-whisper) is not installed in vendor/.venv"}
        with patch.object(song_words, "tool", return_value=info), self.assertRaises(RuntimeError) as err:
            song_words.analyse(self.song, self.dir)
        self.assertIn("not installed", str(err.exception))


class FakeLLM:
    label, model = "Test model", "test-1"

    def __init__(self, replies):
        self.replies, self.calls = list(replies), []

    def health(self):
        return True, ""

    def complete(self, system, user, *, timeout=120.0, max_tokens=None):
        self.calls.append((system, user))
        return self.replies.pop(0) if len(self.replies) > 1 else self.replies[0]


class WordsTurn(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        (self.dir / "song.mp3").write_bytes(b"x")
        self.board = board((158, "I used to make things up"))
        self.ok = {"ok": True, "python": sys.executable, "message": ""}
        self.off = {"ok": False, "python": "", "models": "", "message": "not installed"}

    def tearDown(self):
        self.tmp.cleanup()

    def ask(self, model, tool=None, analyse=None):
        with patch.object(listen, "tool", return_value=self.off), \
             patch.object(song_words, "tool", return_value=tool or self.ok), \
             patch.object(song_words, "analyse", **(analyse or {"return_value": SONG})) as heard:
            result = chat(model, self.board, "Is the lip-sync on the right words?",
                          data_dir=self.dir, project_dir=self.dir)
        return result, heard

    def test_the_ad_asks_for_the_words_and_answers_with_the_report(self):
        model = FakeLLM([json.dumps({"message": "", "actions": [], "words": True}),
                         json.dumps({"message": "Scene 1 is on its words.", "actions": []})])
        result, heard = self.ask(model)
        self.assertEqual(result["message"], "Scene 1 is on its words.")
        self.assertIn(WORDS_CAPABILITY_PROMPT, model.calls[0][0])
        self.assertIn("SUNG WORDS REPORT", model.calls[1][1])
        self.assertIn('Scene 1 0:00.0–0:06.6: sings "I used to make things up"', model.calls[1][1])
        heard.assert_called_once()

    def test_a_words_request_filed_under_actions_is_still_heard(self):
        model = FakeLLM([json.dumps({"message": "", "actions": [{"tool": "words"}]}),
                         json.dumps({"message": "Done.", "actions": []})])
        self.ask(model)
        self.assertIn("SUNG WORDS REPORT", model.calls[1][1])

    def test_a_failure_is_passed_on_instead_of_guessed(self):
        model = FakeLLM([json.dumps({"message": "", "words": True}), json.dumps({"message": "I could not."})])
        self.ask(model, analyse={"side_effect": RuntimeError("Whisper stopped.")})
        self.assertIn("HEARING THE WORDS FAILED: Whisper stopped.", model.calls[1][1])

    def test_not_offered_without_whisper_or_without_a_song(self):
        model = FakeLLM([json.dumps({"message": "No.", "words": True})])
        _, heard = self.ask(model, tool={"ok": False, "python": "", "message": "no"})
        self.assertNotIn(WORDS_CAPABILITY_PROMPT, model.calls[0][0])
        self.assertEqual(len(model.calls), 1)
        heard.assert_not_called()
        self.board["assembly"] = {}
        model = FakeLLM([json.dumps({"message": "No.", "words": True})])
        self.ask(model)
        self.assertNotIn(WORDS_CAPABILITY_PROMPT, model.calls[0][0])


class SlidingWarning(unittest.TestCase):
    """Any proposal that moves scenes along the song says so, not just an insert."""

    def setUp(self):
        self.board = board((158, "I used to make things up"), (90, ""), (192, "Can I get a high five?"),
                           (124, "Can I get a high five?"))
        self.board["shots"][3]["outputs"] = ["/media/x/shots/04/clip.mp4"]

    def notes_for(self, actions):
        notes: list[str] = []
        validate_actions(actions, self.board, notes=notes)
        return " ".join(notes)

    def test_shortening_a_scene_warns_about_the_scenes_after_it(self):
        text = self.notes_for([{"tool": "update_shot", "shotId": "s1", "fields": {"cutSeconds": 2.0}}])
        self.assertIn("from scene 3 on, the scenes will start 1.75s earlier in the song", text)
        self.assertIn("2 of them perform to the song (3, 4", text)
        self.assertIn("1 rendered scene performing to the song (4, by current number) will need rendering again", text)
        self.board["shots"][2]["outputs"] = ["/media/x/shots/03/clip.mp4"]
        text = self.notes_for([{"tool": "update_shot", "shotId": "s1", "fields": {"cutSeconds": 2.0}}])
        self.assertIn("All of them are rendered and will need rendering again.", text)

    def test_a_change_that_keeps_the_later_scenes_in_place_says_nothing(self):
        # Scene 2 shorter by 1.75 s and a new 1.75 s scene after it.
        text = self.notes_for([{"tool": "update_shot", "shotId": "s1", "fields": {"cutSeconds": 2.0}},
                               {"tool": "add_shot", "afterShotId": "s1",
                                "shot": {"title": "Fill", "prompt": "x", "frames": 56, "trimOut": 0.5833}}])
        self.assertNotIn("plays to a soundtrack", text)

    def test_a_prompt_change_says_nothing(self):
        text = self.notes_for([{"tool": "update_shot", "shotId": "s1", "fields": {"prompt": "A new prompt."}}])
        self.assertNotIn("plays to a soundtrack", text)

    def test_an_insert_still_warns(self):
        text = self.notes_for([{"tool": "add_shot", "afterShotId": "s0",
                                "shot": {"title": "New", "prompt": "x", "frames": 56}}])
        self.assertIn("from scene 2 on, the scenes will start", text)


if __name__ == "__main__":
    unittest.main()
