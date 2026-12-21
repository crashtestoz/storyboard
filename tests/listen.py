"""The song listener's report, cache and the AD's listening turn. Demucs
itself is not run here: the levels are made up, the driver is a stand-in.

Run:  python3 tests/listen.py
"""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from server import listen  # noqa: E402
from server.storyboard_chat import LISTEN_CAPABILITY_PROMPT, chat  # noqa: E402
from server.store import default_board, default_shot  # noqa: E402

HOP = 0.1


def levels(seconds: float, *on: tuple[float, float], loud: float = 0.2, quiet: float = 0.0) -> list[float]:
    """A track that is *loud* inside each (start, end) and *quiet* elsewhere."""
    return [loud if any(a <= i * HOP < b for a, b in on) else quiet for i in range(round(seconds / HOP))]


def song(seconds: float = 30.0) -> dict:
    """Singing 5-20 s; bass all the way; a horn at 0-4 s and 22-26 s; no piano."""
    stems = {
        "vocals": levels(seconds, (5, 20), loud=0.3),
        "drums": levels(seconds, (0, seconds), loud=0.25),
        "bass": levels(seconds, (0, seconds), loud=0.2),
        "guitar": levels(seconds, (10, 14), loud=0.1),
        "piano": levels(seconds, quiet=0.0004),          # only the residue of the mix
        "other": levels(seconds, (0, 4), (22, 26), loud=0.1),
    }
    return {"file": "song.mp3", "seconds": seconds, "hop": HOP, "stems": stems,
            "mix": [sum(v[i] for v in stems.values()) for i in range(round(seconds / HOP))]}


class Mapping(unittest.TestCase):
    def test_a_named_sound_goes_to_the_track_that_holds_it(self):
        for name, stem in {"trumpet": "other", "Muted Trumpet": "other", "saxophone": "other",
                           "double bass": "bass", "bass": "bass", "bass drum": "drums", "brushes": "drums",
                           "hi-hat": "drums", "piano": "piano", "keys": "piano", "acoustic guitar": "guitar",
                           "her voice": "vocals", "strings": "other"}.items():
            self.assertEqual(listen.stem_for(name), stem, name)


class Reading(unittest.TestCase):
    def test_where_each_track_plays(self):
        t = listen.tracks(song())
        self.assertEqual(t["vocals"]["plays"], [(5.0, 20.0)])
        self.assertEqual(t["other"]["plays"], [(0.0, 4.0), (22.0, 26.0)])
        self.assertEqual(t["bass"]["plays"], [(0.0, 30.0)])
        self.assertTrue(t["other"]["heard"])

    def test_a_track_with_only_residue_is_not_an_instrument(self):
        t = listen.tracks(song())
        self.assertFalse(t["piano"]["heard"])
        self.assertEqual(t["piano"]["plays"], [])

    def test_short_gaps_between_notes_do_not_split_a_phrase(self):
        a = song()
        a["stems"]["other"] = levels(30, (0, 1.5), (2.0, 4), loud=0.1)      # half a second between two notes
        self.assertEqual(listen.tracks(a)["other"]["plays"], [(0.0, 4.0)])

    def test_a_blip_is_not_a_phrase(self):
        a = song()
        a["stems"]["other"] = levels(30, (0, 4), (15, 15.2), loud=0.1)
        self.assertEqual(listen.tracks(a)["other"]["plays"], [(0.0, 4.0)])


class Report(unittest.TestCase):
    def setUp(self):
        self.scenes = [{"number": 1, "start": 0.0, "end": 5.0, "title": "Intro"},
                       {"number": 2, "start": 5.0, "end": 20.0, "title": "Verse"},
                       {"number": 3, "start": 20.0, "end": 26.0, "title": "Trumpet close-up"},
                       {"number": 4, "start": 31.0, "end": 35.0, "title": "Past the end"}]
        self.text = listen.report(song(), ["trumpet", "bass", "piano"], self.scenes)

    def test_singing_and_the_instrumental_stretches(self):
        self.assertIn("SINGING: 0:05.0–0:20.0.", self.text)
        self.assertIn("NO SINGING (instrumental): 0:00.0–0:05.0, 0:20.0–0:30.0.", self.text)

    def test_a_sound_without_its_own_track_says_which_track_timed_it(self):
        line = next(l for l in self.text.splitlines() if l.startswith("- trumpet"))
        self.assertIn("every other instrument together", line)
        self.assertIn("Plays 27% of the song: 0:00.0–0:04.0, 0:22.0–0:26.0", line)
        self.assertIn("Playing with no singing over it: 0:00.0–0:04.0, 0:22.0–0:26.0", line)

    def test_an_instrument_that_hardly_stops_is_described_by_its_rests(self):
        a = song()
        a["stems"]["bass"] = levels(30, (0, 12), (14, 30), loud=0.2)
        line = next(l for l in listen.report(a, ["bass"]).splitlines() if l.startswith("- bass"))
        self.assertIn("Plays nearly throughout (93% of the song); rests: 0:12.0–0:14.0", line)

    def test_a_sound_that_is_not_in_the_song_is_said_to_be_missing(self):
        line = next(l for l in self.text.splitlines() if l.startswith("- piano"))
        self.assertIn("almost none in this song", line)
        self.assertIn("files piano comping under guitar", line)
        self.assertIn("0:10.0–0:14.0", line)

    def test_each_scene_is_scored_against_each_sound(self):
        rows = {int(l.split()[2]): l for l in self.text.splitlines() if l.startswith("- scene")}
        self.assertIn("singing 0%, trumpet 80%/80%, bass 100%/100%", rows[1])
        self.assertIn("singing 100%, trumpet 0%/0%", rows[2])
        self.assertIn("singing 0%, trumpet 67%/67%", rows[3])
        self.assertNotIn("piano", rows[3])                       # not heard: nothing to score
        self.assertIn("after the song has ended", rows[4])

    def test_no_names_means_every_instrument(self):
        text = listen.report(song())
        for name in ("- drums", "- bass", "- guitar", "- piano", "- other instruments"):
            self.assertIn(name, text)

    def test_scenes_come_from_the_board_end_to_end(self):
        board = default_board("Song")
        board["shots"] = [dict(default_shot(board["defaults"]), frames=124, trimOut=4/24, title="A"),
                          dict(default_shot(board["defaults"]), frames=124, trimOut=1 + 4/24, crossfadeSeconds=1.0, title="B"),
                          dict(default_shot(board["defaults"]), frames=56, trimOut=8/24, title="C")]
        self.assertEqual([(s["start"], s["end"]) for s in listen.scenes_of(board)],
                         [(0.0, 5.0), (5.0, 9.0), (9.0, 11.0)])


FAKE_DRIVER = '''import json, sys
from pathlib import Path
count = Path(sys.argv[2]).parent.parent / "runs.txt"
Path(sys.argv[2]).write_text(json.dumps({"seconds": 1.0, "hop": 0.1, "mix": [0.1] * 10,
                                         "stems": {"vocals": [0.1] * 10}}))
'''


class Cache(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.song = self.dir / "song.mp3"
        self.song.write_bytes(b"not really audio")
        self.driver = self.dir / "driver.py"
        self.driver.write_text(FAKE_DRIVER)
        self.tool = {"ok": True, "python": sys.executable, "models": str(self.dir), "message": ""}

    def tearDown(self):
        self.tmp.cleanup()

    def test_a_song_is_measured_once_and_read_from_the_project_after(self):
        with patch.object(listen, "DRIVER", self.driver), patch.object(listen, "tool", return_value=self.tool):
            first = listen.analyse(self.song, self.dir)
            self.assertEqual(first["file"], "song.mp3")
            self.assertEqual(len(list((self.dir / "work" / "listen").glob("*.json"))), 1)
            self.driver.write_text("raise SystemExit(3)")           # a second run would fail
            self.assertEqual(listen.analyse(self.song, self.dir), first)
            self.song.write_bytes(b"a different take")              # new content: heard again
            with self.assertRaises(RuntimeError):
                listen.analyse(self.song, self.dir)

    def test_a_failed_listen_says_why(self):
        self.driver.write_text('import sys; print("[ERROR] ffmpeg could not read the song", file=sys.stderr); sys.exit(2)')
        with patch.object(listen, "DRIVER", self.driver), patch.object(listen, "tool", return_value=self.tool):
            with self.assertRaisesRegex(RuntimeError, "ffmpeg could not read the song"):
                listen.analyse(self.song, self.dir)

    def test_not_installed_says_how_to_install_it(self):
        info = listen.tool(self.dir)
        self.assertFalse(info["ok"])
        self.assertIn("setup/add.sh listener", info["message"])
        with patch.object(listen, "tool", return_value=info):
            with self.assertRaisesRegex(RuntimeError, "not installed"):
                listen.analyse(self.song, self.dir)

    def test_the_song_is_the_upload_or_else_the_generated_music(self):
        board = {"assembly": {"backgroundAudio": {"path": "song.mp3"}}, "soundtrack": {"enabled": True, "source": "upload"}}
        self.assertEqual(listen.song_file(board, self.dir, self.dir), self.song)
        board = {"soundtrack": {"enabled": True, "source": "generate"}}
        self.assertIsNone(listen.song_file(board, self.dir, self.dir))
        (self.dir / "soundtrack.wav").write_bytes(b"x")
        self.assertEqual(listen.song_file(board, self.dir, self.dir), self.dir / "soundtrack.wav")
        self.assertIsNone(listen.song_file({}, self.dir, self.dir))


class FakeLLM:
    label, model = "Test model", "test-1"

    def __init__(self, replies):
        self.replies, self.calls = list(replies), []

    def health(self):
        return True, ""

    def complete(self, system, user, *, timeout=120.0, max_tokens=None):
        self.calls.append((system, user))
        return self.replies.pop(0) if len(self.replies) > 1 else self.replies[0]


class ListeningTurn(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        (self.dir / "song.mp3").write_bytes(b"x")
        self.board = default_board("Jazz")
        self.board["shots"] = [dict(default_shot(self.board["defaults"]), frames=124, trimOut=4/24, title="Intro")]
        self.board["assembly"] = {"backgroundAudio": {"path": "song.mp3"}}
        self.ok = {"ok": True, "python": sys.executable, "models": "", "message": ""}

    def tearDown(self):
        self.tmp.cleanup()

    def ask(self, model, **patches):
        with patch.object(listen, "tool", return_value=patches.get("tool", self.ok)), \
             patch.object(listen, "analyse", **patches.get("analyse", {"return_value": song()})) as analyse:
            result = chat(model, self.board, "Where does the trumpet play?",
                          data_dir=self.dir, project_dir=self.dir)
        return result, analyse

    def test_the_ad_asks_to_listen_and_answers_with_the_report(self):
        model = FakeLLM([json.dumps({"message": "", "listen": ["trumpet"]}),
                         json.dumps({"message": "The trumpet plays at 0:00 and 0:22.", "actions": []})])
        result, analyse = self.ask(model)
        self.assertEqual(result["message"], "The trumpet plays at 0:00 and 0:22.")
        self.assertEqual(len(model.calls), 2)
        self.assertIn(LISTEN_CAPABILITY_PROMPT, model.calls[0][0])
        self.assertIn("SOUNDTRACK LISTENING REPORT", model.calls[1][1])
        self.assertIn("- trumpet", model.calls[1][1])
        self.assertIn('- scene 1 (0:00.0–0:05.0) "Intro"', model.calls[1][1])
        analyse.assert_called_once()

    def test_listen_true_or_one_name_is_understood(self):
        for asked in (True, "bass", []):
            model = FakeLLM([json.dumps({"message": "", "listen": asked}), json.dumps({"message": "Done."})])
            self.ask(model)
            self.assertIn("SOUNDTRACK LISTENING REPORT", model.calls[1][1], asked)

    def test_a_listen_request_filed_under_actions_is_still_heard(self):
        # What Qwen4 wrote in 8 of 12 tries when the message also asked for a change.
        for actions in ([{"tool": "listen", "listen": ["bass"]}],
                        [{"tool": "__listen", "listen": ["bass"]}],
                        [{"tool": "listen", "sounds": ["bass"]}],
                        [{"tool": "listen"}],
                        [{"tool": "listen", "listen": ["bass"], "readFiles": ["song.txt"]}],
                        [{"tool": "listen", "listen": ["bass"]}, {"tool": "readFiles", "readFiles": ["song.txt"]}]):
            model = FakeLLM([json.dumps({"message": "I'll listen.", "actions": actions}),
                             json.dumps({"message": "The bass stops at 0:22.", "actions": []})])
            result, analyse = self.ask(model)
            self.assertEqual(result["message"], "The bass stops at 0:22.", actions)
            self.assertIn("SOUNDTRACK LISTENING REPORT", model.calls[1][1], actions)
            analyse.assert_called_once()

    def test_a_real_action_beside_a_misfiled_request_is_kept(self):
        from server.storyboard_chat import _parse_reply
        parsed = _parse_reply(json.dumps({"message": "", "actions": [
            {"tool": "update_shot", "shotId": "s1", "fields": {"title": "Bass"}},
            {"tool": "readFiles", "readFiles": "a.txt"}], "readFiles": ["b.txt"]}))
        self.assertEqual(parsed["actions"], [{"tool": "update_shot", "shotId": "s1", "fields": {"title": "Bass"}}])
        self.assertEqual(parsed["readFiles"], ["b.txt", "a.txt"])
        self.assertIsNone(parsed["listen"])

    def test_a_failed_listen_is_passed_on_instead_of_guessed(self):
        model = FakeLLM([json.dumps({"message": "", "listen": []}), json.dumps({"message": "I could not listen."})])
        self.ask(model, analyse={"side_effect": RuntimeError("The song could not be analysed: no audio.")})
        self.assertIn("LISTENING FAILED: The song could not be analysed: no audio.", model.calls[1][1])
        self.assertIn("do not guess", model.calls[1][1])

    def test_not_offered_without_the_listener_or_without_a_song(self):
        reply = json.dumps({"message": "No.", "listen": ["trumpet"]})
        model = FakeLLM([reply])
        _, analyse = self.ask(model, tool={"ok": False, "python": "", "models": "", "message": "not installed"})
        self.assertNotIn(LISTEN_CAPABILITY_PROMPT, model.calls[0][0])
        self.assertEqual(len(model.calls), 1)                       # the listen key is ignored
        analyse.assert_not_called()
        self.board["assembly"] = {}
        model = FakeLLM([reply])
        self.ask(model)
        self.assertNotIn(LISTEN_CAPABILITY_PROMPT, model.calls[0][0])


if __name__ == "__main__":
    unittest.main()
