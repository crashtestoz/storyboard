"""Per-shot fades, crossfades and the soundtrack on the assembled cut, measured on real video.

Run:  python3 tests/assemble_fade.py
"""

from __future__ import annotations

import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from server.assemble import assemble, assembly_fingerprint, board_options, board_parts  # noqa: E402
from server.store import Store  # noqa: E402

FFMPEG = shutil.which("ffmpeg")


def clip(path: Path, colour: str, seconds: float = 2.0) -> Path:
    subprocess.run([FFMPEG, "-y", "-loglevel", "error",
                    "-f", "lavfi", "-i", f"color=c={colour}:s=320x180:r=24:d={seconds}",
                    "-f", "lavfi", "-i", f"sine=f=440:r=48000:d={seconds}",
                    "-shortest", "-pix_fmt", "yuv420p", str(path)], check=True)
    return path


def luma(video: Path, at: float) -> float:
    """Mean brightness (0-255) of the frame at *at* seconds."""
    out = subprocess.run([FFMPEG, "-v", "error", "-ss", f"{at:.3f}", "-i", str(video),
                          "-frames:v", "1", "-vf", "signalstats,metadata=mode=print:file=-",
                          "-f", "null", "-"], capture_output=True, text=True).stdout
    for line in out.splitlines():
        if "lavfi.signalstats.YAVG=" in line:
            return float(line.split("=")[1])
    raise AssertionError("no luma reading\n" + out)


def audio_peak_db(video: Path, start: float, seconds: float) -> float:
    """Loudest sample (dBFS) in [start, start + seconds) of the cut's audio."""
    out = subprocess.run([FFMPEG, "-v", "info", "-ss", f"{start:.3f}", "-t", f"{seconds:.3f}",
                          "-i", str(video), "-vn", "-af", "volumedetect", "-f", "null", "-"],
                         capture_output=True, text=True).stderr
    for line in out.splitlines():
        if "max_volume:" in line:
            return float(line.split("max_volume:")[1].split("dB")[0])
    return -91.0   # no samples at all


def two_tone(path: Path, first: str, second: str, a: float, b: float) -> Path:
    """A clip that is *first* for *a* seconds and then *second* for *b*."""
    subprocess.run([FFMPEG, "-y", "-loglevel", "error",
                    "-f", "lavfi", "-i", f"color=c={first}:s=320x180:r=24:d={a}",
                    "-f", "lavfi", "-i", f"color=c={second}:s=320x180:r=24:d={b}",
                    "-f", "lavfi", "-i", f"sine=f=440:r=48000:d={a + b}",
                    "-filter_complex", "[0:v][1:v]concat=n=2:v=1:a=0[v]",
                    "-map", "[v]", "-map", "2:a", "-pix_fmt", "yuv420p", str(path)], check=True)
    return path


def lumas(video: Path) -> list[float]:
    """Mean brightness of every frame of *video*, in order."""
    out = subprocess.run([FFMPEG, "-v", "error", "-i", str(video),
                          "-vf", "signalstats,metadata=mode=print:file=-", "-f", "null", "-"],
                         capture_output=True, text=True).stdout
    return [float(line.split("=")[1]) for line in out.splitlines() if "signalstats.YAVG=" in line]


def tone(path: Path, seconds: float) -> Path:
    subprocess.run([FFMPEG, "-y", "-loglevel", "error", "-f", "lavfi",
                    "-i", f"sine=f=880:r=48000:d={seconds}", str(path)], check=True)
    return path


@unittest.skipUnless(FFMPEG, "ffmpeg not on PATH")
class ShotFadeTests(unittest.TestCase):
    """Each shot fades itself in from and out to black, and crossfades from the
    shot before it, over the scenes themselves, so the cut keeps its length.
    A shot's settings are [fade in, fade out, crossfade in] seconds."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        d = Path(self.tmp.name)
        self.dir = d
        # the last shot is grey so it can be told from the first
        self.a, self.b = clip(d / "a.mp4", "white"), clip(d / "b.mp4", "gray")
        self.parts = [("01 A", self.a), ("02 B", self.b)]
        self.out = d / "final.mp4"

    def tearDown(self):
        self.tmp.cleanup()

    def fades(self, a=(0, 0, 0), b=(0, 0, 0)):
        return {"fades": {str(self.a): list(a), str(self.b): list(b)}}

    def test_muted_shot_is_silent_in_the_cut(self):
        r = assemble(self.parts, self.out, 320, 180, options={"muted": [str(self.b)]})
        self.assertTrue(r.ok, r.error or r.log)
        self.assertAlmostEqual(r.seconds, 4.0, delta=0.15)        # picture kept
        self.assertGreater(audio_peak_db(self.out, 0.5, 1.0), -30)  # shot 1 still heard
        self.assertLess(audio_peak_db(self.out, 2.5, 1.0), -80)     # shot 2 silent

    def test_muting_changes_the_fingerprint_only_when_used(self):
        board = {"shots": [{"id": "a"}, {"id": "b"}]}
        before = assembly_fingerprint(board)
        board["shots"][1]["muteAudio"] = False
        self.assertEqual(assembly_fingerprint(board), before)
        board["shots"][1]["muteAudio"] = True
        self.assertNotEqual(assembly_fingerprint(board), before)

    def test_first_shot_in_and_last_shot_out_fade_the_cut_ends(self):
        r = assemble(self.parts, self.out, 320, 180, options=self.fades(a=(1, 0, 0), b=(0, 1, 0)))
        self.assertTrue(r.ok, r.error or r.log)
        self.assertAlmostEqual(r.seconds, 4.0, delta=0.15)        # no held frames added
        self.assertLess(luma(self.out, 0.0), 30)                  # black at the very start
        self.assertGreater(luma(self.out, 0.5), 60)               # scene 1 fading up
        self.assertLess(luma(self.out, 0.5), 200)
        self.assertGreater(luma(self.out, 1.5), 225)              # full after the fade
        self.assertLess(luma(self.out, r.seconds - 0.05), 30)     # black at the very end
        # sound fades with the picture
        full = audio_peak_db(self.out, 1.2, 0.6)
        self.assertGreater(full, -30)
        self.assertLess(audio_peak_db(self.out, 0.0, 0.1), full - 15)

    def test_a_shot_in_the_middle_can_fade_in_from_black(self):
        r = assemble(self.parts, self.out, 320, 180, options=self.fades(b=(1, 0, 0)))
        self.assertTrue(r.ok, r.error or r.log)
        self.assertAlmostEqual(r.seconds, 4.0, delta=0.15)
        self.assertGreater(luma(self.out, 1.9), 200)              # shot 1 untouched to its last frame
        self.assertLess(luma(self.out, 2.02), 30)                 # shot 2 starts from black
        self.assertGreater(luma(self.out, 3.5), 100)              # and is up by the end

    def test_a_shot_in_the_middle_can_fade_out_to_black(self):
        r = assemble(self.parts, self.out, 320, 180, options=self.fades(a=(0, 1, 0)))
        self.assertTrue(r.ok, r.error or r.log)
        self.assertGreater(luma(self.out, 0.5), 200)
        self.assertLess(luma(self.out, 1.95), 30)                 # shot 1's last frame is black
        self.assertGreater(luma(self.out, 2.3), 100)              # shot 2 is a hard cut from it

    def test_fade_longer_than_half_the_shot_is_shortened(self):
        r = assemble(self.parts[:1], self.out, 320, 180, options={"fades": {str(self.a): [3, 3, 0]}})
        self.assertTrue(r.ok, r.error)
        self.assertAlmostEqual(r.seconds, 2.0, delta=0.15)
        self.assertGreater(luma(self.out, 1.0), 180)              # peak at the midpoint

    def test_fade_only_the_start(self):
        r = assemble(self.parts, self.out, 320, 180, options=self.fades(a=(1, 0, 0)))
        self.assertTrue(r.ok, r.error)
        self.assertLess(luma(self.out, 0.0), 30)
        self.assertGreater(luma(self.out, r.seconds - 0.05), 100)  # ends on the grey shot

    def test_fade_only_the_end(self):
        r = assemble(self.parts, self.out, 320, 180, options=self.fades(b=(0, 1, 0)))
        self.assertTrue(r.ok, r.error)
        self.assertGreater(luma(self.out, 0.0), 200)               # opens on the white shot
        self.assertLess(luma(self.out, r.seconds - 0.05), 30)

    def test_a_shots_own_crossfade_blends_it_with_the_one_before(self):
        clip(self.a, "white", 2.5)
        options = {**self.fades(b=(0, 0, 0.5)), "trims": {str(self.a): [0, 0.5]}}
        r = assemble(self.parts, self.out, 320, 180, options=options)
        self.assertTrue(r.ok, r.error or r.log)
        self.assertAlmostEqual(r.seconds, 4.0, delta=0.05)         # the cut keeps its length
        self.assertGreater(luma(self.out, 1.9), 200)               # white up to the cut point
        mid = luma(self.out, 2.25)                                 # the blend is over the start of B
        self.assertTrue(130 < mid < 235, mid)                      # halfway between white and grey
        self.assertLess(luma(self.out, 2.6), 135)                  # then B alone

    def test_a_crossfade_leaves_every_shot_on_its_own_frame(self):
        # B turns from black to white 24 frames in. With a hard cut that is
        # frame 72 of the cut, and a crossfade must not move it by one frame:
        # on a music video the scene is singing to that frame's stretch of song.
        clip(self.a, "white", 3.0)
        b = two_tone(self.dir / "step.mp4", "black", "white", 1.0, 1.5)
        c = clip(self.dir / "c.mp4", "gray")
        parts = [("01 A", self.a), ("02 B", b), ("03 C", c)]

        def step(options):
            r = assemble(parts, self.out, 320, 180, options={
                **options, "trims": {str(self.a): [0, 1.0], str(b): [0, 0.5]},
            })
            self.assertTrue(r.ok, r.error or r.log)
            y = lumas(self.out)
            return len(y), next(i for i in range(50, len(y)) if y[i] > 150 > y[i - 1])

        hard = step({})
        self.assertEqual(hard, (144, 72))
        self.assertEqual(step({"fades": {str(b): [0, 0, 0.5]}}), hard)
        self.assertEqual(step({"fades": {str(b): [0, 0, 1.0], str(c): [0, 0, 0.5]}}), hard)

    def test_crossfade_shortens_to_the_moving_tail(self):
        # A is white, then black for its last half second, which is trimmed off.
        # Under B's crossfade A runs on into that black end, not a held white frame.
        a = two_tone(self.dir / "tail.mp4", "white", "black", 1.5, 0.5)
        options = {"trims": {str(a): [0, 0.5]}, "fades": {str(self.b): [0, 0, 1]}}
        r = assemble([("01 A", a), ("02 B", self.b)], self.out, 320, 180, options=options)
        self.assertTrue(r.ok, r.error or r.log)
        self.assertTrue(any("shortened to 0.50s" in entry for entry in r.log), r.log)
        y = lumas(self.out)
        self.assertEqual(len(y), 36 + 48)                          # 1.5 s kept + B, nothing taken off
        self.assertGreater(y[35], 200)                             # A's last kept frame is white
        self.assertLess(y[37], 60)                                 # then its black end, B barely in yet
        self.assertTrue(100 < y[47] < 135, y[47])                  # nearly all B by the end of the blend

    def test_crossfade_with_less_than_two_spare_frames_is_a_straight_cut(self):
        for spare_frames in (0, 1):
            with self.subTest(spare_frames=spare_frames):
                options = {**self.fades(b=(0, 0, 0.5)), "trims": {str(self.a): [0, spare_frames / 24]}}
                r = assemble(self.parts, self.out, 320, 180, options=options)
                self.assertTrue(r.ok, r.error or r.log)
                y = lumas(self.out)
                boundary = 48 - spare_frames
                self.assertEqual(len(y), 96 - spare_frames)
                self.assertGreater(y[boundary - 1], 200)
                self.assertLess(y[boundary], 135)
                self.assertTrue(any("replaced by a straight cut" in entry for entry in r.log), r.log)

    def test_the_first_shots_crossfade_is_ignored(self):
        r = assemble(self.parts, self.out, 320, 180, options=self.fades(a=(0, 0, 1)))
        self.assertTrue(r.ok, r.error)
        self.assertAlmostEqual(r.seconds, 4.0, delta=0.15)

    def test_hard_cuts_and_crossfades_mix_in_one_cut(self):
        clip(self.a, "white", 2.5)
        clip(self.b, "gray", 2.5)
        c = clip(self.dir / "c.mp4", "white")
        parts = self.parts + [("03 C", c)]
        options = {"trims": {str(self.a): [0, 0.5], str(self.b): [0, 0.5]},
                   "fades": {str(c): [0, 0, 0.5]}}
        r = assemble(parts, self.out, 320, 180, options=options)   # cut, then crossfade
        self.assertTrue(r.ok, r.error or r.log)
        self.assertAlmostEqual(r.seconds, 6.0, delta=0.05)
        self.assertGreater(luma(self.out, 1.9), 200)               # hard cut: white to grey
        self.assertLess(luma(self.out, 2.1), 160)
        options["fades"] = {str(self.b): [0, 0, 0.5]}
        r = assemble(parts, self.out, 320, 180, options=options)   # crossfade, then cut
        self.assertTrue(r.ok, r.error or r.log)
        self.assertAlmostEqual(r.seconds, 6.0, delta=0.05)

    def test_fades_with_crossfades_between_shots(self):
        clip(self.a, "white", 2.5)
        options = {**self.fades(a=(0.75, 0, 0), b=(0, 0.75, 0.5)), "trims": {str(self.a): [0, 0.5]}}
        r = assemble(self.parts, self.out, 320, 180, options=options)
        self.assertTrue(r.ok, r.error)
        self.assertAlmostEqual(r.seconds, 4.0, delta=0.05)
        self.assertLess(luma(self.out, 0.0), 30)
        self.assertLess(luma(self.out, r.seconds - 0.05), 30)

    def test_soundtrack_follows_a_shots_fade(self):
        bed = tone(self.dir / "bed.wav", 6.0)
        options = {"muted": [str(self.a), str(self.b)], "backgroundPath": str(bed),
                   "backgroundVolume": 1.0, **self.fades(b=(0, 1, 0))}
        r = assemble(self.parts, self.out, 320, 180, options=options)
        self.assertTrue(r.ok, r.error or r.log)
        under = audio_peak_db(self.out, 1.0, 0.5)                    # music under the cut
        self.assertGreater(under, -30)
        self.assertLess(audio_peak_db(self.out, 3.45, 0.1), under - 3)         # halfway down the fade
        self.assertLess(audio_peak_db(self.out, r.seconds - 0.06, 0.05), under - 20)  # gone at its end

    def test_picture_only_fades_keep_clip_audio_and_soundtrack_level(self):
        for number, source in enumerate((self.a, self.b), 1):
            folder = self.dir / "shots" / f"{number:02d}"
            folder.mkdir(parents=True)
            shutil.copyfile(source, folder / "clip.mp4")
        board = {"shots": [{"id": "a"}, {"id": "b", "fadeInSeconds": 0.75,
                                        "fadeOutSeconds": 0.75, "pictureOnlyFade": True}]}
        bed = tone(self.dir / "bed.wav", 6.0)
        for soundtrack in (False, True):
            with self.subTest(soundtrack=soundtrack):
                if soundtrack:
                    board["soundtrack"] = {"enabled": True, "source": "upload", "duck": False}
                    board["assembly"] = {"backgroundAudio": {"path": bed.name}, "backgroundVolume": 1.0}
                    for shot in board["shots"]:
                        shot["muteAudio"] = True
                result = assemble(board_parts(board, self.dir), self.out, 320, 180,
                                  options=board_options(board, self.dir, self.dir))
                self.assertTrue(result.ok, result.error or result.log)
                self.assertAlmostEqual(result.seconds, 4.0, delta=0.05)
                self.assertLess(luma(self.out, 2.08), 40)
                self.assertLess(luma(self.out, 3.92), 40)
                self.assertGreater(luma(self.out, 3.0), 90)
                full = audio_peak_db(self.out, 2.85, 0.2)
                self.assertGreater(full, -30)
                self.assertAlmostEqual(audio_peak_db(self.out, 2.1, 0.15), full, delta=1)
                self.assertAlmostEqual(audio_peak_db(self.out, 3.7, 0.15), full, delta=1)

    def test_off_by_default(self):
        r = assemble(self.parts, self.out, 320, 180, options={})
        self.assertTrue(r.ok, r.error)
        self.assertAlmostEqual(r.seconds, 4.0, delta=0.15)
        self.assertGreater(luma(self.out, 0.0), 200)

    def test_out_of_range_is_refused(self):
        r = assemble(self.parts, self.out, 320, 180, options=self.fades(a=(5, 0, 0)))
        self.assertFalse(r.ok)
        self.assertIn("fade in and fade out", r.error)
        r = assemble(self.parts, self.out, 320, 180, options=self.fades(b=(0, 0, 3)))
        self.assertFalse(r.ok)
        self.assertIn("crossfade", r.error)

    def test_a_crossfade_longer_than_the_shot_is_refused(self):
        r = assemble(self.parts, self.out, 320, 180, options=self.fades(b=(0, 0, 2)))
        self.assertFalse(r.ok)
        self.assertIn("too little video", r.error)

    def test_fingerprint_changes_only_when_a_shot_uses_one(self):
        board = {"shots": [{"id": "a"}, {"id": "b"}]}
        before = assembly_fingerprint(board)
        board["shots"][1]["fadeOutSeconds"] = 0
        self.assertEqual(assembly_fingerprint(board), before)
        for key in ("fadeInSeconds", "fadeOutSeconds", "crossfadeSeconds"):
            changed = {"shots": [{"id": "a"}, {"id": "b", key: 1}]}
            self.assertNotEqual(assembly_fingerprint(changed), before, key)

    def test_picture_only_changes_the_fingerprint_when_a_picture_fade_is_used(self):
        shot = {"id": "a"}
        board = {"shots": [shot]}
        no_fade = assembly_fingerprint(board)
        shot["pictureOnlyFade"] = True
        self.assertEqual(assembly_fingerprint(board), no_fade)
        shot["fadeInSeconds"] = 1
        picture_fade = assembly_fingerprint(board)
        shot["pictureOnlyFade"] = False
        self.assertNotEqual(assembly_fingerprint(board), picture_fade)
        audio_fade = assembly_fingerprint(board)
        del shot["pictureOnlyFade"]
        self.assertEqual(assembly_fingerprint(board), audio_fade)


class MigrationTests(unittest.TestCase):
    """The old project-wide cut settings move onto the shots they meant."""

    def board(self, **assembly):
        return {"assembly": dict(assembly), "shots": [{"id": "a"}, {"id": "b"}, {"id": "c"}]}

    def test_fades_go_to_the_first_and_last_shot_and_crossfade_to_all_but_the_first(self):
        b = self.board(fadeInBlackSeconds=1, fadeOutBlackSeconds=3, transitionSeconds=0.5,
                       audioFadeSeconds=0.1, normalizeAudio=True, backgroundVolume=0.6)
        Store._migrate_cut_settings(b)
        a, mid, last = b["shots"]
        self.assertEqual((a.get("fadeInSeconds"), a.get("fadeOutSeconds")), (1, None))
        self.assertEqual((last.get("fadeInSeconds"), last.get("fadeOutSeconds")), (None, 3))
        self.assertNotIn("fadeInSeconds", mid)
        self.assertEqual([s.get("crossfadeSeconds") for s in b["shots"]], [None, 0.5, 0.5])
        self.assertEqual(b["assembly"], {"backgroundVolume": 0.6})   # unrelated settings stay

    def test_the_older_single_fade_setting_covers_both_ends(self):
        b = self.board(fadeBlackSeconds=2)
        Store._migrate_cut_settings(b)
        self.assertEqual(b["shots"][0]["fadeInSeconds"], 2)
        self.assertEqual(b["shots"][-1]["fadeOutSeconds"], 2)

    def test_zero_and_nonsense_values_add_nothing(self):
        b = self.board(fadeInBlackSeconds=0, fadeOutBlackSeconds="x", transitionSeconds=True)
        Store._migrate_cut_settings(b)
        self.assertEqual(b["shots"], [{"id": "a"}, {"id": "b"}, {"id": "c"}])
        self.assertEqual(b["assembly"], {})

    def test_it_is_safe_to_run_twice_and_never_overwrites_a_shots_own_value(self):
        b = self.board(fadeInBlackSeconds=1)
        b["shots"][0]["fadeInSeconds"] = 0.25
        Store._migrate_cut_settings(b)
        Store._migrate_cut_settings(b)
        self.assertEqual(b["shots"][0]["fadeInSeconds"], 0.25)

    def test_boards_without_shots_or_assembly_are_left_alone(self):
        Store._migrate_cut_settings({})
        b = {"assembly": {"transitionSeconds": 1}, "shots": []}
        Store._migrate_cut_settings(b)
        self.assertEqual(b["assembly"], {})


if __name__ == "__main__":
    unittest.main()
