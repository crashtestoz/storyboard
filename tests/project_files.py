#!/usr/bin/env python3
"""Files the Storyboard AD writes into a project folder (server/project_files.py)
and the ACE-Step presets it builds (server/acestep_preset.py).

Run:  python3 tests/project_files.py
"""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from server import acestep_preset, captions, project_files  # noqa: E402
from server.project_files import clean_rel_path  # noqa: E402

LYRICS = """**[Intro - short 4 bar instrumental, no vocals]**

[Verse 1 - female vocal]
One line here
Two lines here
---
[Chorus - female vocal]
Three lines here
Four lines here
"""


class PathRules(unittest.TestCase):
    def test_paths_inside_the_project(self):
        self.assertEqual(clean_rel_path("music/song.txt"), "music/song.txt")
        self.assertEqual(clean_rel_path("./music\\song lyrics (v2).txt"), "music/song lyrics (v2).txt")
        self.assertEqual(clean_rel_path("/music/song.json"), "music/song.json")
        self.assertEqual(clean_rel_path("music", folder=True), "music")

    def test_paths_that_are_refused(self):
        for bad in ("../x.txt", "music/../../x.txt", "shots/01/clip.txt", "storyboard.json",
                    "music/.hidden.txt", "music/song.mp3", "music/song", "", "a/b/c/d/e.txt",
                    "music/so;ng.txt", None, 3):
            self.assertIsNone(clean_rel_path(bad), bad)
        self.assertIsNone(clean_rel_path("music/notes.txt", folder=True))
        self.assertIsNone(clean_rel_path("Shots", folder=True))


class Writing(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_write_makes_folders_and_refuses_to_overwrite(self):
        done = project_files.write_text(self.dir, "music/song.txt", "la la\n")
        self.assertTrue(done["created"])
        self.assertEqual((self.dir / "music/song.txt").read_text(), "la la\n")
        with self.assertRaises(FileExistsError):
            project_files.write_text(self.dir, "music/song.txt", "new\n")
        self.assertEqual((self.dir / "music/song.txt").read_text(), "la la\n")

    def test_overwrite_keeps_a_backup(self):
        project_files.write_text(self.dir, "music/song.txt", "old\n")
        done = project_files.write_text(self.dir, "music/song.txt", "new\n", overwrite=True)
        self.assertEqual((self.dir / "music/song.txt").read_text(), "new\n")
        self.assertTrue(done["backup"].startswith("work/file-backups/music__song."))
        self.assertEqual((self.dir / done["backup"]).read_text(), "old\n")
        same = project_files.write_text(self.dir, "music/song.txt", "new\n", overwrite=True)
        self.assertTrue(same["unchanged"])

    def test_bad_json_and_oversize_are_refused(self):
        with self.assertRaises(ValueError):
            project_files.write_text(self.dir, "music/p.json", "{not json")
        with self.assertRaises(ValueError):
            project_files.write_text(self.dir, "music/big.txt", "x" * (project_files.MAX_BYTES + 1))
        with self.assertRaises(ValueError):
            project_files.write_text(self.dir, "../escape.txt", "x")

    def test_make_folder_and_listing(self):
        self.assertTrue(project_files.make_folder(self.dir, "music")["created"])
        self.assertFalse(project_files.make_folder(self.dir, "music")["created"])
        (self.dir / "storyboard.json").write_text("{}")
        (self.dir / "shots/01").mkdir(parents=True)
        (self.dir / "shots/01/clip.mp4").write_text("")
        project_files.write_text(self.dir, "music/song.txt", "x")
        listed = project_files.listing(self.dir)
        self.assertEqual(listed, ["music/", "music/song.txt"])


class Preset(unittest.TestCase):
    def test_build_fills_the_template(self):
        preset, summary, notes = acestep_preset.build({
            "caption": "Female vocals. A swinging small jazz combo with walking bass and brushes.",
            "lyrics": LYRICS, "bpm": "130", "keyscale": "bb Major", "timesignature": "4/4",
            "duration": 30, "negativePrompt": "Male vocals, a man singing."})
        self.assertIsNotNone(preset)
        self.assertEqual(set(preset), set(acestep_preset.TEMPLATE))
        self.assertEqual((preset["bpm"], preset["keyscale"], preset["timesignature"], preset["duration"]),
                         (130, "Bb major", "4", 30))
        self.assertEqual(preset["audio_cover_strength"], 1.0)
        self.assertNotIn("*", preset["lyrics"])
        self.assertNotIn("---", preset["lyrics"])
        self.assertTrue(preset["lyrics"].startswith("[Intro - short 4 bar instrumental, no vocals]\n\n[Verse 1"))
        self.assertTrue(preset["lm_negative_prompt"].startswith("Male vocals, a man singing."))
        self.assertIn(acestep_preset.QUALITY_NEGATIVE, preset["lm_negative_prompt"])
        self.assertIn("4 sung lines", summary)
        self.assertEqual(notes, [])
        json.loads(acestep_preset.to_text(preset))

    def test_too_many_lines_for_the_length_is_noted(self):
        lyrics = "[Verse 1]\n" + "\n".join(f"Line {i}" for i in range(40))
        preset, _, notes = acestep_preset.build({"caption": "Female vocals. Upbeat pop with bright synths.",
                                                 "lyrics": lyrics, "duration": 120})
        self.assertIsNotNone(preset)
        self.assertTrue(any("skip or cram" in n for n in notes), notes)

    def test_missing_caption_or_lyrics(self):
        self.assertIsNone(acestep_preset.build({"lyrics": LYRICS})[0])
        self.assertIsNone(acestep_preset.build({"caption": "Female vocals. A jazz combo plays.", "lyrics": "[Verse]"})[0])
        preset, summary, _ = acestep_preset.build({"caption": "Slow ambient piano with soft strings.", "instrumental": True})
        self.assertTrue(preset["instrumental"])
        self.assertIn("instrumental", summary)


class Captions(unittest.TestCase):
    def test_times_in_any_spelling(self):
        for value, seconds in ((95.5, 95.5), ("95.5", 95.5), ("1:35.5", 95.5), ("01:35,500", 95.5),
                               ("0:01:35.5", 95.5), ("[01:35.50]", 95.5)):
            self.assertAlmostEqual(captions.parse_time(value), seconds, msg=value)
        for bad in ("soon", -1, None, True, "1:75"):
            self.assertIsNone(captions.parse_time(bad), bad)

    def test_srt_follows_the_gwen_caption_rules(self):
        srt, summary, notes = captions.build([
            {"start": "0:12.0", "text": "Second line"},
            {"start": 0, "text": "[Instrumental intro]"},
            {"start": "0:06.46", "text": "First line"},
            {"start": "0:40", "text": "Last line"},
            {"start": "0:43", "text": "[Instrumental ending]"},
            {"start": "later", "text": "no time"},
        ], song_end="0:50")
        self.assertEqual(srt.split("\n\n")[0], "1\n00:00:00,000 --> 00:00:06,210\n[Instrumental intro]")
        self.assertIn("2\n00:00:06,460 --> 00:00:11,750\nFirst line", srt)      # until 0.25 s before the next
        self.assertIn("3\n00:00:12,000 --> 00:00:17,500\nSecond line", srt)     # at most 5.5 s
        self.assertIn("4\n00:00:40,000 --> 00:00:42,750\nLast line", srt)
        self.assertIn("5\n00:00:43,000 --> 00:00:50,000\n[Instrumental ending]", srt)
        self.assertIn("5 captions (3 sung)", summary)
        self.assertEqual(len(notes), 1, notes)

    def test_nothing_usable(self):
        self.assertIsNone(captions.build([{"text": "no time"}])[0])
        self.assertIsNone(captions.build("not a list")[0])


class RefsFolder(unittest.TestCase):
    def test_lists_pictures_and_videos_in_refs(self):
        from server.store import Store
        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp) / "data"
            store = Store(workspace=Path(tmp) / "ws", data_dir=data)
            refs = store.refs_dir("songs")
            refs.mkdir(parents=True)
            for name in ("stage.png", "Band.JPG", "voice.wav", ".hidden.png", "clip.mp4"):
                (refs / name).write_bytes(b"x")
            (refs / "old").mkdir()
            files = store.refs_files("songs")
            self.assertEqual([f["label"] for f in files], ["Band.JPG", "clip.mp4", "stage.png"])
            stage = files[-1]
            self.assertEqual(stage["path"], str((refs / "stage.png").relative_to(data)))
            self.assertEqual(stage["url"], "/media/" + stage["path"])
            self.assertEqual([f["kind"] for f in files], ["image", "video", "image"])
            self.assertEqual(store.refs_files("nothing-here"), [])


if __name__ == "__main__":
    unittest.main()
