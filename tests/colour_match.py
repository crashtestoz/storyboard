"""A chained scene's opening colour matched to the scene before it at the
join, then eased back to its own (server/colour_match.py), measured on real
video.

Run:  python3 tests/colour_match.py
"""

from __future__ import annotations

import shutil
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from server import colour_match  # noqa: E402
from server.assemble import (  # noqa: E402
    assemble, assembly_fingerprint, chained_to_previous, colour_matched_clips,
)
from tests.assemble_fade import clip, lumas  # noqa: E402

FFMPEG = shutil.which("ffmpeg")
FPS = 24


@unittest.skipUnless(FFMPEG, "ffmpeg not on PATH")
class AtTheJoin(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.before = clip(self.dir / "a.mp4", "0x828282", 2.0)     # luma ~130
        self.after = clip(self.dir / "b.mp4", "0x777777", 3.0)      # luma ~120: H3's darker start

    def tearDown(self):
        self.tmp.cleanup()

    def cut(self, **options):
        out = self.dir / "final.mp4"
        res = assemble([("01 a", self.before), ("02 b", self.after)], out, 320, 180, options=options)
        self.assertTrue(res.ok, res.error + "\n" + "\n".join(res.log))
        return lumas(out), res

    def test_the_chained_scene_opens_on_the_colour_it_continues_from(self):
        y, res = self.cut(colourMatch=[str(self.after)])
        last_before, first_after = y[2 * FPS - 1], y[2 * FPS]
        self.assertLess(abs(first_after - last_before), 1.0, (last_before, first_after))
        self.assertTrue(any("colour matched" in line for line in res.log), res.log)

    def test_it_eases_back_to_its_own_colour(self):
        y, _ = self.cut(colourMatch=[str(self.after)])
        own = lumas(self.after)[0]
        middle = y[2 * FPS + round(colour_match.EASE * FPS / 2)]
        self.assertLess(own + 1, middle)                               # still on its way back
        self.assertLess(abs(y[2 * FPS + round((colour_match.EASE + 0.2) * FPS)] - own), 0.6)

    def test_every_frame_stays_where_it_was(self):
        plain, _ = self.cut()
        matched, _ = self.cut(colourMatch=[str(self.after)])
        self.assertEqual(len(matched), len(plain))
        self.assertEqual(len(matched), 5 * FPS)

    def test_without_it_the_jump_stays(self):
        y, res = self.cut()
        self.assertGreater(abs(y[2 * FPS] - y[2 * FPS - 1]), 8)
        self.assertFalse(any("colour matched" in line for line in res.log))

    def test_a_fade_to_black_at_the_join_is_left_alone(self):
        fades = {str(self.before): [0, 0.5, 0]}
        y, res = self.cut(colourMatch=[str(self.after)], fades=fades)
        self.assertFalse(any("colour matched" in line for line in res.log))

    def test_with_a_crossfade_too(self):
        fades = {str(self.after): [0, 0, 0.5]}
        y, res = self.cut(colourMatch=[str(self.after)], fades=fades)
        self.assertEqual(len(y), 5 * FPS)
        self.assertLess(abs(y[2 * FPS] - y[2 * FPS - 1]), 1.0)

    def test_frames_that_differ_this_much_are_not_drift(self):
        self.after = clip(self.dir / "c.mp4", "0x303030", 3.0)
        y, res = self.cut(colourMatch=[str(self.after)])
        self.assertFalse(any("colour matched" in line for line in res.log))
        self.assertGreater(abs(y[2 * FPS] - y[2 * FPS - 1]), 30)


class Correction(unittest.TestCase):
    def test_matching_frames_need_nothing(self):
        same = [(130.0, 40.0), (128.0, 5.0), (127.0, 6.0)]
        self.assertIsNone(colour_match.correction(same, same))
        nearly = [(130.5, 40.2), (128.0, 5.0), (127.0, 6.0)]
        self.assertIsNone(colour_match.correction(same, nearly))

    def test_the_move_for_each_plane(self):
        fix = colour_match.correction([(133.0, 40.0), (134.0, 6.0), (117.0, 5.0)],
                                      [(124.0, 44.0), (135.5, 6.6), (116.0, 5.0)])
        (ym, yg, yw), (um, ug, uw), _ = fix["planes"]
        self.assertEqual((ym, yw), (124.0, 133.0))
        self.assertAlmostEqual(yg, 40 / 44)
        self.assertAlmostEqual(ug, 6 / 6.6)
        self.assertAlmostEqual(fix["luma"], 9.0)

    def test_spread_is_held_to_a_sane_range(self):
        fix = colour_match.correction([(120.0, 80.0), (128.0, 5.0), (128.0, 5.0)],
                                      [(110.0, 20.0), (128.0, 5.0), (128.0, 5.0)])
        self.assertEqual(fix["planes"][0][1], colour_match.MAX_GAIN)


class WhichScenes(unittest.TestCase):
    def board(self, *refs):
        shots = [{"id": f"s{n}"} for n in range(1, 5)]
        for n, source in refs:
            shots[n - 1]["startRef"] = {"kind": "chain", "from": f"s{source}"}
        return {"shots": shots}

    def test_only_a_scene_chained_from_the_one_just_before(self):
        board = self.board((2, 1), (4, 1))
        self.assertEqual(chained_to_previous(board), ["s2"])

    def test_a_frame_picked_by_hand_is_not_a_chain(self):
        board = self.board()
        board["shots"][1]["startRef"] = {"kind": "frame", "path": "x.png"}
        self.assertEqual(chained_to_previous(board), [])

    def test_the_fingerprint_changes_only_for_boards_with_one(self):
        plain = self.board((4, 1))
        self.assertEqual(assembly_fingerprint(plain), assembly_fingerprint(self.board()))
        self.assertNotEqual(assembly_fingerprint(self.board((2, 1))), assembly_fingerprint(self.board()))

    @unittest.skipUnless(FFMPEG, "ffmpeg not on PATH")
    def test_both_scenes_need_a_clip(self):
        with tempfile.TemporaryDirectory() as tmp:
            project = Path(tmp)
            board = self.board((2, 1), (3, 2))
            for n in (2, 3):
                (project / "shots" / f"{n:02d}").mkdir(parents=True)
                clip(project / "shots" / f"{n:02d}" / "clip.mp4", "0x808080", 1.0)
            self.assertEqual(colour_matched_clips(board, project),
                             [str(project / "shots" / "03" / "clip.mp4")])


if __name__ == "__main__":
    unittest.main()
