#!/usr/bin/env python3
"""Singing to the soundtrack (server/song_sync.py).

A scene with a sung line performs to its own stretch of an uploaded song:
checks which stretch that is, that the prompt labels the song as the clip's
reused audio track, that the stretch (not the voice clip) is what gets sent,
and that the render fingerprint follows the song and the scene's position.

Run:  python3 tests/song_sync.py
"""

from __future__ import annotations

import copy
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from server import song_sync                                        # noqa: E402
from server.backends.base import ShotPaths                          # noqa: E402
from server.backends.vpipe_backend import _ref2va_references, _resolved_prompt  # noqa: E402
from server.store import render_fingerprint                         # noqa: E402


def board(**soundtrack):
    cast = [{"id": "c1", "name": "Gwen", "image": {"path": "b/refs/gwen.png"},
             "description": "A woman with platinum curls.", "voice": {"path": "b/refs/gwen.wav"}}]

    def shot(sid, frames, **more):
        base = {"id": sid, "frames": frames, "characterIds": ["c1"], "prompt": "Gwen sings on a stage.",
                "dialogueSource": "native", "dialogue": "", "muteAudio": True}
        base.update(more)
        return base

    shots = [
        shot("intro", 124),                                    # 0.000 - 5.167, nobody sings
        shot("verse", 192, trimOut=0.5, dialogue="Born on a Tuesday."),      # 5.167 - 12.667
        shot("chorus", 192, trimIn=0.25, dialogue="Nothing on me."),         # 12.667 - 20.417
    ]
    return {
        "characters": cast, "shots": shots, "defaults": {"model": "ref2va"},
        "assembly": {"backgroundAudio": {"path": "b/refs/song.wav", "contentHash": "abc123"}},
        "soundtrack": {"enabled": True, "source": "upload", "lipSync": True, **soundtrack},
    }


def ir(b, s):
    return _resolved_prompt(s, b, model="ref2va", fmt="h3-ir")


class Window(unittest.TestCase):
    def test_generated_length_and_edit_length_are_distinct(self):
        b = board()
        intro, verse, chorus = b["shots"]
        intro.update(frames=30)
        verse.update(frames=100, trimIn=0.1, trimOut=0.125)
        original = copy.deepcopy(b)
        self.assertEqual(song_sync.cut_start("verse", b), 39 / 24)
        self.assertEqual(song_sync.window(verse, b)["seconds"], round(107 / 24, 4))
        self.assertEqual(song_sync.window(verse, b)["start"], round((39 - 2) / 24, 4))
        self.assertEqual(song_sync.cut_start("chorus", b), (39 + 107 - 2 - 3) / 24)
        self.assertEqual(b, original)
        key = render_fingerprint(verse, b)
        intro["trimOut"] = 9 / 24
        self.assertEqual(song_sync.cut_start("verse", b), 30 / 24)
        self.assertNotEqual(render_fingerprint(verse, b), key)

    def test_cache_compatibility_only_within_the_same_video_frame(self):
        from server.store import _song_start_key
        b = board()
        intro, verse, _ = b["shots"]
        intro.update(trimOut=0.0833)
        start = song_sync.window(verse, b)["start"]
        self.assertEqual(_song_start_key(verse, b, start), round(124 / 24 - .0833, 4))
        intro.update(frames=30)
        start = song_sync.window(verse, b)["start"]
        self.assertEqual(_song_start_key(verse, b, start), round(37 / 24, 4))

    def test_locked_source_and_frozen_clip_take_precedence(self):
        b = board()
        intro = b["shots"][0]
        intro.update(frames=30, locked=True, outputs=["clip.mp4"], renderedWith={"frames": 56})
        self.assertEqual(song_sync.cut_start("verse", b), 56 / 24)
        intro.update(sourceVideo={"fps": 24, "startFrame": 0, "endFrame": 30})
        b["assembly"]["lockSourceTiming"] = True
        self.assertEqual(song_sync.cut_start("verse", b), 30 / 24)

    def test_trims_do_not_drift_over_a_long_cut(self):
        b = board()
        b["shots"] = [dict(id=str(i), frames=39, trimIn=0.0833, trimOut=0.1) for i in range(101)]
        self.assertEqual(song_sync.cut_start("100", b), 3500 / 24)

    def test_start_is_where_the_clip_falls_in_the_song(self):
        b = board()
        verse = song_sync.window(b["shots"][1], b)
        self.assertAlmostEqual(verse["start"], 124 / 24, places=3)
        self.assertAlmostEqual(verse["seconds"], 8.0, places=3)
        # The chorus is cut in 0.25 s late, so its first frame is 0.25 s earlier in the song.
        chorus = song_sync.window(b["shots"][2], b)
        self.assertAlmostEqual(chorus["start"], 124 / 24 + 7.5 - 0.25, places=3)

    def test_the_longest_scene_stays_within_the_reference_audio_limit(self):
        # 362 frames run 15.083 s; H3 rejects reference audio over 15 s.
        b = board()
        b["shots"][1]["frames"] = 362
        self.assertEqual(song_sync.window(b["shots"][1], b)["seconds"], 15.0)

    def test_a_crossfade_moves_no_scene_in_the_song(self):
        # It used to pull its scene, and every scene after it, earlier by its
        # length: three 1 s crossfades put a music video's lip-sync 3 s out.
        b = board()
        before = [song_sync.cut_start(s["id"], b) for s in b["shots"]]
        window = song_sync.window(b["shots"][2], b)
        for shot in b["shots"][1:]:
            shot["crossfadeSeconds"] = 1.0
        self.assertEqual([song_sync.cut_start(s["id"], b) for s in b["shots"]], before)
        self.assertEqual(song_sync.window(b["shots"][2], b), window)
        self.assertAlmostEqual(window["start"], 124 / 24 + 7.5 - 0.25, places=3)

    def test_only_sung_lines_on_an_uploaded_lip_sync_soundtrack(self):
        b = board()
        self.assertIsNone(song_sync.window(b["shots"][0], b))           # no line
        recorded = dict(b["shots"][1], dialogueSource="recording")
        self.assertIsNone(song_sync.window(recorded, b))                # dubbed afterwards
        heard = dict(b["shots"][1], muteAudio=False)
        self.assertIsNone(song_sync.window(heard, b))                   # a spoken line that is kept
        for off in ({"lipSync": False}, {"enabled": False}, {"source": "generate"}):
            self.assertIsNone(song_sync.window(board(**off)["shots"][1], board(**off)), off)
        nofile = board()
        nofile["assembly"] = {}
        self.assertIsNone(song_sync.window(nofile["shots"][1], nofile))


class Prompt(unittest.TestCase):
    def test_native_frames_never_displace_a_song(self):
        from server.h3_inputs import route
        b = board()
        shot = b["shots"][1]
        shot.update(characterIds=[], nativeFrames=True, startRef={"path": "stage.png"})
        model, why = route(shot, b)
        self.assertEqual(model, "ref2va")
        self.assertIn("Soundtrack", why)
        self.assertIn("fully_copy", ir(b, shot))

    def test_the_song_is_the_reused_audio_track(self):
        b = board()
        text = ir(b, b["shots"][1])
        self.assertIn("[reference generation + audio reuse]", text)
        self.assertIn("<Audio 1> is the song that plays through the whole video; its lead vocal "
                      "is sung by <Subject 1> (S1).", text)
        self.assertIn("<Audio 1>: fully_copy - <Audio 1> is reused 1:1", text)
        self.assertIn("<Subject 1> (S1) sings the lead vocal of <Audio 1> throughout", text)
        self.assertIn("<d>[English] Born on a Tuesday.</d>", text)
        self.assertIn("overall_soundscape:\nThe complete audio track is <Audio 1>, copied unchanged.", text)
        self.assertTrue(text.rstrip().endswith("non_diegetic_music:\nN/A"))

    def test_a_vocal_that_comes_in_late_keeps_the_lips_closed_until_then(self):
        b = board()
        b["shots"][1]["dialogueAt"] = 3.7
        text = ir(b, b["shots"][1])
        self.assertIn("During the first 3.7 seconds of the video the song in <Audio 1> has no lead vocal: "
                      "<Subject 1> keeps lips closed and does not sing.", text)
        self.assertIn("From about 00:03.700 to the end, <Subject 1> (S1) sings the lead vocal of <Audio 1>", text)
        self.assertNotIn("throughout, lips and jaw", text)
        self.assertIn("<d>[English] Born on a Tuesday.</d>", text)
        # A time outside the clip is ignored, as for a spoken line.
        b["shots"][1]["dialogueAt"] = 60
        self.assertIn("sings the lead vocal of <Audio 1> throughout", ir(b, b["shots"][1]))

    def test_no_spoken_line_timing_or_voice_clone(self):
        b = board()
        text = ir(b, b["shots"][1])
        for phrase in ("says:", "At about 00:", "voice-timbre", "speaks one line", "closes their lips"):
            self.assertNotIn(phrase, text)

    def test_a_scene_whose_own_audio_is_kept_still_speaks(self):
        b = board()
        b["shots"][1]["muteAudio"] = False
        text = ir(b, b["shots"][1])
        self.assertIn("says: <d>[English] Born on a Tuesday.</d>", text)
        self.assertNotIn("fully_copy", text)

    def test_off_leaves_the_spoken_line_as_it_was(self):
        b = board(lipSync=False)
        text = ir(b, b["shots"][1])
        self.assertIn("says: <d>[English] Born on a Tuesday.</d>", text)
        self.assertNotIn("audio reuse", text)
        self.assertNotIn("fully_copy", text)

    def test_a_scene_without_a_line_is_untouched(self):
        b = board()
        self.assertEqual(ir(b, b["shots"][0]), ir(board(lipSync=False), b["shots"][0]))

    def test_an_instrumental_scene_plays_to_the_song_with_lips_closed(self):
        b = board()
        b["shots"][0]["songInstrumental"] = True
        text = ir(b, b["shots"][0])
        self.assertIn("[reference generation + audio reuse]", text)
        self.assertIn("this part of it is instrumental music with no vocal", text)
        self.assertIn("<Audio 1>: fully_copy", text)
        self.assertIn("keeps lips closed throughout and never mouths along", text)
        self.assertNotIn("<d>", text)
        self.assertNotIn("sings the lead vocal", text)

    def test_a_scene_sung_by_a_chorus_plays_to_the_song_with_the_cast_silent(self):
        b = board()
        b["shots"][0]["songVocalBy"] = "the women dancers"
        b["shots"][0]["songVocalWords"] = "The day is new."
        text = ir(b, b["shots"][0])
        self.assertIn("[reference generation + audio reuse]", text)
        self.assertIn("the vocal in this part of it is sung by the women dancers (S1)", text)
        self.assertIn("<Audio 1>: fully_copy", text)
        self.assertIn("The women dancers (S1) sing the vocal of <Audio 1> together", text)
        self.assertIn("<d>[English] The day is new.</d>", text)
        self.assertIn("never sings or speaks: lips closed throughout while the women dancers sing", text)
        self.assertNotIn("instrumental music with no vocal", text)
        self.assertNotIn("Nobody speaks", text)
        self.assertIsNotNone(song_sync.window(b["shots"][0], b))
        before = render_fingerprint(b["shots"][0], b)
        b["shots"][0]["songVocalWords"] = "Another line."
        self.assertNotEqual(render_fingerprint(b["shots"][0], b), before)

    def test_the_chorus_field_does_nothing_to_a_scene_with_a_line(self):
        b = board()
        b["shots"][1]["songVocalBy"] = "the women dancers"
        self.assertEqual(ir(b, b["shots"][1]), ir(board(), board()["shots"][1]))
        self.assertEqual(render_fingerprint(b["shots"][1], b), render_fingerprint(board()["shots"][1], board()))

    def test_the_instrumental_flag_does_nothing_to_a_scene_with_a_line(self):
        b = board()
        b["shots"][1]["songInstrumental"] = True
        self.assertEqual(ir(b, b["shots"][1]), ir(board(), board()["shots"][1]))


class References(unittest.TestCase):
    def setUp(self):
        # Resolved: references come back as real paths, and macOS temp folders are symlinked.
        self.tmp = Path(tempfile.mkdtemp()).resolve()
        refs = self.tmp / "b" / "refs"
        refs.mkdir(parents=True)
        (refs / "gwen.png").write_bytes(b"png")
        (refs / "gwen.wav").write_bytes(b"wav")
        # 20 s: silent for the first 10, a tone for the rest.
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i",
                        "aevalsrc='0.5*sin(2*PI*440*t)*gte(t,10)':d=20:s=48000",
                        str(refs / "song.wav")], check=True)
        self.addCleanup(lambda: __import__("shutil").rmtree(self.tmp, ignore_errors=True))

    def paths(self, n):
        d = self.tmp / "b" / "shots" / f"{n:02d}"
        d.mkdir(parents=True, exist_ok=True)
        return ShotPaths(workspace=self.tmp, abs_dir=d, rel_dir=f"b/shots/{n:02d}", data_dir=self.tmp)

    def loudness(self, path, start, seconds):
        out = subprocess.run(["ffmpeg", "-v", "info", "-ss", str(start), "-t", str(seconds), "-i", str(path),
                              "-af", "volumedetect", "-f", "null", "-"], capture_output=True, text=True).stderr
        return float(out.split("mean_volume:")[1].split("dB")[0])

    def test_tone_lands_on_the_same_frame_as_the_assembled_edit(self):
        import wave
        b = board()
        intro, verse, _ = b["shots"]
        intro.update(frames=30, trimOut=0.1)
        verse.update(frames=220, trimIn=0.1, trimOut=0)
        _ref2va_references(verse, b, self.paths(2))
        with wave.open(str(self.paths(2).abs_dir / song_sync.SEGMENT_NAME)) as wav:
            self.assertEqual(wav.getsampwidth(), 2)
            samples = memoryview(wav.readframes(wav.getnframes())).cast("h")
            onset = next(i for i, sample in enumerate(samples) if abs(sample) > 500)
            onset /= wav.getframerate() * wav.getnchannels()
        # 39 generated frames less two at the tail, then two trimmed off the verse.
        self.assertAlmostEqual(onset + (39 - 2 - 2) / 24, 10, delta=1 / 24)

    def test_the_scene_sends_its_stretch_of_the_song_not_the_voice_clip(self):
        b = board()
        refs = _ref2va_references(b["shots"][1], b, self.paths(2))
        segment = self.paths(2).abs_dir / song_sync.SEGMENT_NAME
        self.assertEqual(refs, [str(self.tmp / "b/refs/gwen.png"), str(segment)])
        length = float(subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration",
                                       "-of", "csv=p=0", str(segment)], capture_output=True, text=True).stdout)
        self.assertAlmostEqual(length, 8.0, places=2)
        # The verse covers 5.167-13.167 s of the song: the tone starts 4.83 s into the stretch.
        self.assertLess(self.loudness(segment, 0, 4.5), -60)
        self.assertGreater(self.loudness(segment, 5.2, 2.5), -20)

    def test_an_instrumental_scene_sends_its_stretch_of_the_song(self):
        b = board()
        b["shots"][0]["songInstrumental"] = True
        refs = _ref2va_references(b["shots"][0], b, self.paths(1))
        self.assertEqual(refs, [str(self.tmp / "b/refs/gwen.png"),
                                str(self.paths(1).abs_dir / song_sync.SEGMENT_NAME)])
        self.assertEqual(song_sync.window(b["shots"][0], b)["start"], 0.0)
        # Off, the flag sends nothing: no song to play to.
        off = board(lipSync=False)
        off["shots"][0]["songInstrumental"] = True
        self.assertEqual(_ref2va_references(off["shots"][0], off, self.paths(1)),
                         [str(self.tmp / "b/refs/gwen.png")])

    def test_off_sends_the_voice_clip_as_before(self):
        b = board(lipSync=False)
        self.assertEqual(_ref2va_references(b["shots"][1], b, self.paths(2)),
                         [str(self.tmp / "b/refs/gwen.png"), str(self.tmp / "b/refs/gwen.wav")])

    def test_a_missing_song_file_stops_the_render_with_a_reason(self):
        b = board()
        (self.tmp / "b/refs/song.wav").unlink()
        with self.assertRaisesRegex(ValueError, "could not be cut from the soundtrack"):
            _ref2va_references(b["shots"][1], b, self.paths(2))

    def test_a_stretch_past_the_end_of_the_song_is_padded(self):
        b = board()
        b["shots"][0]["frames"] = 362            # pushes the chorus to 22.6-30.6 s, past the 20 s song
        segment = song_sync.extract(song_sync.window(b["shots"][2], b), self.tmp, self.tmp / "late.wav")
        length = float(subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration",
                                       "-of", "csv=p=0", str(segment)], capture_output=True, text=True).stdout)
        self.assertAlmostEqual(length, 8.0, places=2)

    def test_short_scene_pads_the_reference_without_borrowing_the_next_lyric(self):
        b = board()
        shot = b["shots"][2]
        shot["frames"] = 39
        window = song_sync.window(shot, b)
        self.assertEqual(window["seconds"], 1.625)
        segment = song_sync.extract(window, self.tmp, self.tmp / "short.wav")
        self.assertIsNotNone(segment)
        pcm = subprocess.check_output([
            "ffmpeg", "-v", "error", "-i", str(segment), "-ar", "32000", "-ac", "2", "-f", "f32le", "-",
        ])
        self.assertEqual(len(pcm), 2 * 32000 * 2 * 4)
        self.assertTrue(any(pcm[:32000 * 2 * 4]))
        self.assertFalse(any(pcm[int(1.65 * 32000) * 2 * 4:]))


class Fingerprint(unittest.TestCase):
    def test_follows_the_setting_the_song_and_the_scene_position(self):
        b = board()
        on = render_fingerprint(b["shots"][2], b)
        self.assertNotEqual(on, render_fingerprint(board(lipSync=False)["shots"][2], board(lipSync=False)))

        other_song = copy.deepcopy(b)
        other_song["assembly"]["backgroundAudio"]["contentHash"] = "def456"
        self.assertNotEqual(on, render_fingerprint(other_song["shots"][2], other_song))

        moved = copy.deepcopy(b)
        moved["shots"][1]["trimOut"] = 1.0       # an earlier scene got shorter
        self.assertNotEqual(on, render_fingerprint(moved["shots"][2], moved))
        # ... which does not touch a scene before the change.
        self.assertEqual(render_fingerprint(b["shots"][1], b) != render_fingerprint(moved["shots"][1], moved),
                         False)

    def test_a_scene_without_a_line_keeps_its_fingerprint(self):
        b, off = board(), board(lipSync=False)
        self.assertEqual(render_fingerprint(b["shots"][0], b), render_fingerprint(off["shots"][0], off))

    def test_marking_a_scene_instrumental_makes_it_a_new_render(self):
        b = board()
        before = render_fingerprint(b["shots"][0], b)
        b["shots"][0]["songInstrumental"] = True
        self.assertNotEqual(render_fingerprint(b["shots"][0], b), before)


if __name__ == "__main__":
    unittest.main(verbosity=2)
