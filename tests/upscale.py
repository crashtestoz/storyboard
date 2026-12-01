"""Upscaling a 768p board (server/upscale.py), measured on real video.

Run:  python3 tests/upscale.py

The Real-ESRGAN test runs only when the upscaler is installed
(setup/install-upscaler.sh); everything else needs just ffmpeg.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from server import upscale  # noqa: E402
from server.assemble import assemble  # noqa: E402
from server.title_overlay import output_size  # noqa: E402

FFMPEG = shutil.which("ffmpeg")
FFPROBE = shutil.which("ffprobe")


def clip(path: Path, size: str, seconds: float = 1.0, color: str = "0x808080") -> Path:
    subprocess.run([FFMPEG, "-y", "-loglevel", "error",
                    "-f", "lavfi", "-i", f"testsrc2=s={size}:r=24:d={seconds}" if color == "test" else f"color=c={color}:s={size}:r=24:d={seconds}",
                    "-f", "lavfi", "-i", f"sine=f=440:r=48000:d={seconds}",
                    "-shortest", "-pix_fmt", "yuv420p", str(path)], check=True)
    return path


def probe(video: Path) -> dict:
    out = subprocess.run([FFPROBE, "-v", "error", "-show_entries", "stream=codec_type,width,height",
                          "-of", "json", str(video)], capture_output=True, text=True, check=True).stdout
    streams = json.loads(out)["streams"]
    v = next(s for s in streams if s["codec_type"] == "video")
    return {"size": (v["width"], v["height"]), "audio": any(s["codec_type"] == "audio" for s in streams)}


def board(resolution: str, target: str = "1080", method: str = "ai") -> dict:
    return {"defaults": {"resolution": resolution},
            "assembly": {"upscale": {"target": target, "method": method}},
            "shots": []}


class Sizes(unittest.TestCase):
    def test_targets_from_768p(self):
        self.assertEqual(output_size(1344, 768, True, 1080), (1920, 1080))
        self.assertEqual(output_size(1344, 768, True, 1440), (2560, 1440))
        self.assertEqual(output_size(1344, 768, True, 2160), (3840, 2160))
        self.assertEqual(output_size(768, 1344, True, 2160), (2160, 3840))
        self.assertEqual(output_size(768, 768, True, 1440), (1440, 1440))
        # 2x clips joined at 2688x1536 land on the same frame.
        self.assertEqual(output_size(2688, 1536, True, 1080), (1920, 1080))

    def test_legacy_1080_export_unchanged(self):
        self.assertEqual(output_size(544, 960, True), (1080, 1920))
        self.assertEqual(output_size(960, 544, False), (960, 544))


class Settings(unittest.TestCase):
    def test_only_a_768p_board_upscales(self):
        self.assertEqual(upscale.settings(board("1344x768"))["short"], 1080)
        self.assertIsNone(upscale.settings(board("960x544")))
        self.assertIsNone(upscale.settings(board("1344x768", target="off")))
        self.assertTrue(upscale.ai(board("1344x768")))
        self.assertFalse(upscale.ai(board("1344x768", method="resize")))
        self.assertEqual(upscale.version_name(upscale.settings(board("1344x768", "2160", "resize"))),
                         "final-4K-resize.mp4")


@unittest.skipUnless(FFMPEG and FFPROBE, "needs ffmpeg")
class Files(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def fake_upscale(self, source: Path, size: str) -> Path:
        out = clip(upscale.upscaled_path(source), size, color="0x804080")
        out.with_suffix(".json").write_text(json.dumps(upscale._stamp(source)))
        return out

    def test_a_2x_clip_is_current_until_its_source_changes(self):
        src = clip(self.tmp / "clip.mp4", "64x36")
        self.assertIsNone(upscale.current(src))
        up = self.fake_upscale(src, "128x72")
        self.assertEqual(upscale.current(src), up)
        time.sleep(0.01)
        clip(src, "64x36", color="0x202020")       # re-rendered
        self.assertIsNone(upscale.current(src))

    def test_cut_is_joined_from_2x_clips_and_exported_at_the_target(self):
        a = clip(self.tmp / "a.mp4", "64x36")
        b = clip(self.tmp / "b.mp4", "64x36")
        parts = [("01 a", a), ("02 b", b)]
        brd = board("1344x768")
        inputs, w, h, problem = upscale.assembly_inputs(brd, parts, 64, 36)
        self.assertIn("2 scene(s) not upscaled", problem)
        self.fake_upscale(a, "128x72")
        self.fake_upscale(b, "128x72")
        inputs, w, h, problem = upscale.assembly_inputs(brd, parts, 64, 36)
        self.assertEqual((problem, w, h), ("", 128, 72))
        self.assertEqual(inputs[str(a)], str(upscale.upscaled_path(a)))

        out = self.tmp / "final.mp4"
        s = upscale.settings(brd)
        res = assemble(parts, out, w, h, options={"inputs": inputs, "exportShort": s["short"],
                                                  "upscaleVersion": s})
        self.assertTrue(res.ok, res.error)
        self.assertEqual(probe(out)["size"], (1920, 1080))
        # Kept beside it under its own name, and the copy survives the next cut.
        kept = self.tmp / "final-1080p-ai.mp4"
        self.assertTrue(kept.is_file())
        res2 = assemble(parts, out, 64, 36, options={})
        self.assertTrue(res2.ok, res2.error)
        self.assertEqual(probe(out)["size"], (64, 36))
        self.assertEqual(probe(kept)["size"], (1920, 1080))
        self.assertEqual([v["file"] for v in upscale.versions(self.tmp)], ["final-1080p-ai.mp4"])

    def test_resize_needs_no_2x_clips(self):
        a = clip(self.tmp / "a.mp4", "64x36")
        inputs, w, h, problem = upscale.assembly_inputs(board("1344x768", method="resize"), [("01 a", a)], 64, 36)
        self.assertEqual((inputs, w, h, problem), ({}, 64, 36, ""))

    @unittest.skipUnless(upscale.tool()["ok"], "AI upscaler not installed (setup/install-upscaler.sh)")
    def test_real_esrgan_doubles_a_clip_and_keeps_its_sound(self):
        src = clip(self.tmp / "clip.mp4", "96x54", seconds=0.25, color="test")
        seen = []
        ok, message = upscale.upscale_clip(src, on_progress=lambda d, t: seen.append((d, t)))
        self.assertTrue(ok, message)
        up = upscale.current(src)
        self.assertIsNotNone(up)
        info = probe(up)
        self.assertEqual(info["size"], (192, 108))
        self.assertTrue(info["audio"])
        self.assertEqual(seen[-1][0], seen[-1][1])
        self.assertGreater(seen[-1][1], 0)


@unittest.skipUnless(FFMPEG and FFPROBE, "needs ffmpeg")
class FrameAccurateCut(unittest.TestCase):
    """The cut keeps whole frames. Worked out from the container's duration
    (a few ms past the last frame when the audio runs on) minus trims stored
    to 4 decimals, about every other clip kept one frame too many, and the
    picture of Gwen - News Flash fell 13 frames behind its song by the end."""

    def test_kept_lengths_are_whole_planned_frames(self):
        from server.assemble import cut_timings
        tmp = Path(tempfile.mkdtemp())
        try:
            clips, trims, planned = [], {}, []
            for n, (frames, tail) in enumerate([(107, 0.0833), (124, 0.2083), (56, 0.25),
                                                (141, 0.4583), (124, 0.3333), (175, 0.5833)]):
                path = tmp / f"{n:02d}.mp4"
                subprocess.run([FFMPEG, "-y", "-loglevel", "error",
                                "-f", "lavfi", "-i", "testsrc2=s=64x36:r=24",
                                "-f", "lavfi", "-i", f"sine=f=440:r=32000:d={frames / 24 + 0.03}",
                                "-frames:v", str(frames), "-pix_fmt", "yuv420p", str(path)], check=True)
                clips.append(path)
                trims[str(path)] = [0, tail]
                planned.append(frames - round(tail * 24))
            timings, total = cut_timings(clips, {"trims": trims})
            self.assertEqual([d * 24 for _, d in timings], [float(p) for p in planned])
            self.assertAlmostEqual(total * 24, sum(planned), places=6)

            out = tmp / "final.mp4"
            res = assemble([(f"{i:02d}", c) for i, c in enumerate(clips)], out, 64, 36,
                           options={"trims": trims})
            self.assertTrue(res.ok, res.error)
            got = int(subprocess.run([FFPROBE, "-v", "error", "-select_streams", "v:0", "-count_packets",
                                      "-show_entries", "stream=nb_read_packets", "-of", "csv=p=0", str(out)],
                                     capture_output=True, text=True, check=True).stdout.strip())
            self.assertEqual(got, sum(planned))
        finally:
            shutil.rmtree(tmp)


if __name__ == "__main__":
    unittest.main(verbosity=2)
