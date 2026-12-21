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
from unittest import mock
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from server import upscale  # noqa: E402
from server.assemble import assemble, board_options, board_parts, final_path, version_stale_reasons  # noqa: E402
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


class SeedVR2Settings(unittest.TestCase):
    def test_seedvr2_is_per_scene_and_stops_at_2k(self):
        s = upscale.settings(board("1344x768", "2160", "seedvr2"))
        self.assertEqual((s["target"], s["short"], s["label"]), ("1440", 1440, "2K"))
        self.assertEqual(upscale.version_name(s), "final-2K-seedvr2.mp4")
        self.assertTrue(upscale.per_scene(board("1344x768", "1080", "seedvr2")))
        self.assertFalse(upscale.ai(board("1344x768", "1080", "seedvr2")))   # not after each render
        self.assertFalse(upscale.per_scene(board("1344x768", "1080", "resize")))
        self.assertEqual(upscale.settings(board("1344x768", "2160", "ai"))["short"], 2160)

    def test_a_board_without_a_method_takes_seedvr2_only_when_installed(self):
        brd = board("1344x768", "2160")
        del brd["assembly"]["upscale"]["method"]
        with mock.patch.object(upscale, "seedvr2_tool", return_value={"ok": True}):
            self.assertEqual(upscale.settings(brd)["method"], "seedvr2")
            self.assertEqual(upscale.settings(brd)["target"], "1440")
            self.assertEqual(upscale.settings(board("1344x768", "1080", "ai"))["method"], "ai")
        with mock.patch.object(upscale, "seedvr2_tool", return_value={"ok": False}):
            self.assertEqual(upscale.settings(brd)["method"], "ai")

    def test_frame_size_follows_the_short_side(self):
        self.assertEqual(upscale.seedvr2_size(1344, 768, 1440), (2520, 1440))
        self.assertEqual(upscale.seedvr2_size(768, 1344, 1080), (1080, 1890))

    def test_batches_take_the_whole_clip_when_memory_allows(self):
        # As tested by eye: 124 frames in one batch of 125, 141 in two of 73.
        self.assertEqual(upscale.seedvr2_batches(124, 125), (125, 0))
        self.assertEqual(upscale.seedvr2_batches(141, 125), (73, 3))
        self.assertEqual(upscale.seedvr2_batches(192, 125), (101, 3))
        self.assertEqual(upscale.seedvr2_batches(192, 97), (69, 3))
        for frames in range(1, 400, 7):
            for cap in (21, 45, 97, 125):
                size, overlap = upscale.seedvr2_batches(frames, cap)
                self.assertEqual(size % 4, 1)
                self.assertLessEqual(size, cap if frames > cap else size)
                k = 1 if not overlap else -(-(frames - overlap) // (size - overlap))
                self.assertGreaterEqual(k * size - (k - 1) * overlap, frames)

    def test_the_batch_shrinks_with_free_memory(self):
        self.assertEqual(upscale.seedvr2_max_batch(128), 125)
        self.assertEqual(upscale.seedvr2_max_batch(98), 81)
        self.assertEqual(upscale.seedvr2_max_batch(50), 0)
        self.assertGreater(upscale.seedvr2_max_batch(98, 1080), 81)
        free = upscale.free_memory_gib()
        self.assertTrue(0 < free < 4096, free)

    def test_too_little_memory_says_so_without_running(self):
        if not upscale.seedvr2_tool()["ok"]:
            self.skipTest("SeedVR2 not installed")
        tmp = Path(tempfile.mkdtemp())
        try:
            src = clip(tmp / "clip.mp4", "64x36")
            ok, message = upscale.seedvr2_clip(src, 1440, free_gib=30)
            self.assertFalse(ok)
            self.assertIn("not enough free memory", message)
            self.assertEqual([p.name for p in tmp.iterdir()], ["clip.mp4"])
        finally:
            shutil.rmtree(tmp)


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

    def test_a_kept_version_is_marked_out_of_date_when_the_board_moves_on(self):
        # gwen-saved, 2026-12-20: fades were added after the 1080p SeedVR2 cut
        # was kept, upscaling was turned off, and the kept file still looked
        # like the current cut.
        for n in (1, 2):
            (self.tmp / "shots" / f"{n:02d}").mkdir(parents=True)
            clip(self.tmp / "shots" / f"{n:02d}" / "clip.mp4", "1344x768", 0.5)
        brd = board("1344x768", method="resize")
        brd["shots"] = [{"id": "s1"}, {"id": "s2"}]

        def cut(b: dict) -> None:
            res = assemble(board_parts(b, self.tmp), final_path(self.tmp), 1344, 768,
                           options=board_options(b, self.tmp, self.tmp.parent))
            self.assertTrue(res.ok, res.error)
            b["finalVideo"] = res.to_json("/media/x/final.mp4")

        def stale(b: dict) -> dict:
            return version_stale_reasons(b, self.tmp, self.tmp.parent)

        cut(brd)
        kept = "final-1080p-resize.mp4"
        self.assertTrue((self.tmp / "final-1080p-resize.json").is_file())
        self.assertEqual(stale(brd), {})
        # Turning the upscale off says nothing about the version.
        brd["assembly"]["upscale"]["target"] = "off"
        self.assertEqual(stale(brd), {})
        brd["shots"][0]["fadeInSeconds"] = 2
        self.assertEqual(stale(brd), {kept: "cut settings, trims or soundtrack changed"})
        del brd["shots"][0]["fadeInSeconds"]
        self.assertEqual(stale(brd), {})
        time.sleep(0.01)
        clip(self.tmp / "shots" / "02" / "clip.mp4", "1344x768", 0.5, color="0x202020")
        self.assertIn("re-rendered", stale(brd)[kept])

        # Kept before these records: judged as final.mp4 while it is the same
        # file, and as older than the cut once final.mp4 is rebuilt without it.
        brd["assembly"]["upscale"]["target"] = "1080"
        cut(brd)
        (self.tmp / "final-1080p-resize.json").unlink()
        self.assertEqual(stale(brd), {})
        brd["assembly"]["upscale"]["target"] = "off"
        cut(brd)
        self.assertEqual(stale(brd), {kept: "built before the current cut, with settings that were not recorded"})

    def test_youtube_copy_preserves_the_complete_upscaled_cut(self):
        source = clip(self.tmp / "scene.mp4", "64x36", color="test")
        master = self.tmp / "final.mp4"
        project = board("1344x768", method="resize")
        result = assemble([("01 Scene", source)], master, 64, 36,
                          options=board_options(project, self.tmp, self.tmp))
        self.assertTrue(result.ok, result.error)
        upload = self.tmp / "final-youtube.mp4"
        self.assertFalse(upload.exists())

        project["assembly"]["youtubeCopy"] = True
        options = board_options(project, self.tmp, self.tmp)
        result = assemble([("01 Scene", source)], master, 64, 36, options=options)
        self.assertTrue(result.ok, result.error)
        self.assertEqual(result.youtube_path, upload, result.log)
        self.assertEqual(probe(upload), probe(master))
        self.assertEqual(probe(upload), {"size": (1920, 1080), "audio": True})
        self.assertTrue(result.to_json("/media/project/final.mp4?t=1")["youtubeUrl"].startswith(
            "/media/project/final-youtube.mp4?t="))
        with upload.open("rb") as stream:
            header = stream.read(8192)
        self.assertLess(header.index(b"moov"), header.index(b"mdat"))
        self.assertNotIn(b"elst", header[:header.index(b"mdat")])

        old_copy = upload.stat().st_mtime_ns
        result = assemble([("01 Scene", source), ("02 Missing", None)], master, 64, 36, options=options)
        self.assertTrue(result.ok, result.error)
        self.assertTrue(result.partial)
        self.assertIn("skipped", result.youtube_error)
        self.assertEqual(upload.stat().st_mtime_ns, old_copy)

    def test_a_seedvr2_clip_is_its_own_file_and_sets_the_join_size(self):
        a = clip(self.tmp / "a.mp4", "64x36")
        brd = board("1344x768", "1440", "seedvr2")
        brd["assembly"]["upscale"]["rawBlend"] = 0         # SeedVR2's clip as it is
        s = upscale.settings(brd)
        inputs, w, h, problem = upscale.assembly_inputs(brd, [("01 a", a)], 64, 36)
        self.assertIn("1 scene(s) not upscaled", problem)
        self.fake_upscale(a, "128x72")                      # a Real-ESRGAN 2x does not count
        self.assertIsNone(upscale.current(a, s))
        out = clip(upscale.upscaled_path(a, s), "256x144", color="0x408040")
        self.assertEqual(out.name, "a-seedvr2-1440.mp4")
        out.with_suffix(".json").write_text(json.dumps(upscale._stamp(a, s)))
        self.assertEqual(upscale.current(a, s), out)
        self.assertIsNone(upscale.current(a, upscale.settings(board("1344x768", "1080", "seedvr2"))))
        inputs, w, h, problem = upscale.assembly_inputs(brd, [("01 a", a)], 64, 36)
        self.assertEqual((problem, w, h, inputs[str(a)]), ("", 2560, 1440, str(out)))
        self.assertEqual(upscale.missing({**brd, "shots": []}, self.tmp), [])

    def test_the_raw_render_is_mixed_into_seedvr2s_clip(self):
        a = clip(self.tmp / "a.mp4", "64x36", color="0x000000")       # black raw render
        brd = board("1344x768", "1080", "seedvr2")
        brd["shots"] = [{"id": "s1"}]
        s = upscale.settings(brd)
        self.assertEqual(s["rawBlend"], upscale.RAW_BLEND_DEFAULT)
        self.assertIn("50% raw render mixed in", upscale.describe(s))
        up = clip(upscale.upscaled_path(a, s), "128x72", color="0xC8C8C8")   # light SeedVR2 clip
        up.with_suffix(".json").write_text(json.dumps(upscale._stamp(a, s)))
        self.assertIsNone(upscale.blend_current(a, s))
        inputs, w, h, problem = upscale.assembly_inputs(brd, [("01 a", a)], 64, 36)
        self.assertIn("1 scene(s) without the raw render mixed in", problem)

        ok, message = upscale.blend_clip(a, s)
        self.assertTrue(ok, message)
        mixed = upscale.blend_current(a, s)
        self.assertEqual(mixed.name, "a-seedvr2-1080-raw50.mp4")
        info = probe(mixed)
        self.assertEqual(info["size"], (128, 72))
        self.assertTrue(info["audio"])
        luma = subprocess.run([FFMPEG, "-v", "error", "-i", str(mixed), "-vf", "signalstats,metadata=print:file=-",
                               "-frames:v", "1", "-f", "null", "-"], capture_output=True, text=True).stdout
        y = float(next(l for l in luma.splitlines() if "YAVG" in l).split("=")[1])
        self.assertTrue(100 < y < 140, y)                    # half way between black and 0xC8
        inputs, w, h, problem = upscale.assembly_inputs(brd, [("01 a", a)], 64, 36)
        self.assertEqual((problem, inputs[str(a)]), ("", str(mixed)))

        # A new SeedVR2 clip makes the mix stale; another amount replaces the old file.
        time.sleep(0.01)
        clip(up, "128x72", color="0xB0B0B0")
        up.with_suffix(".json").write_text(json.dumps(upscale._stamp(a, s)))
        self.assertIsNone(upscale.blend_current(a, s))
        brd["assembly"]["upscale"]["rawBlend"] = 30
        s30 = upscale.settings(brd)
        with mock.patch("server.assemble.shot_clip", return_value=a):
            self.assertEqual(upscale.blend_missing(brd, self.tmp), [(1, a)])
        self.assertTrue(upscale.blend_clip(a, s30)[0])
        self.assertFalse(mixed.exists())
        self.assertEqual(upscale.blend_current(a, s30).name, "a-seedvr2-1080-raw30.mp4")

    def test_raw_blend_is_only_for_seedvr2_and_kept_in_range(self):
        brd = board("1344x768", "1080", "seedvr2")
        for given, want in ((0, 0), (75, 75), (150, 100), (-5, 0), ("40", 40), ("x", 50), (True, 50)):
            brd["assembly"]["upscale"]["rawBlend"] = given
            self.assertEqual(upscale.settings(brd)["rawBlend"], want, given)
        self.assertEqual(upscale.settings(board("1344x768", "1080", "ai"))["rawBlend"], 0)

    @unittest.skipUnless(os.environ.get("SBV_TEST_SEEDVR2") and upscale.seedvr2_tool()["ok"],
                         "set SBV_TEST_SEEDVR2=1 to run SeedVR2 itself (loads a 7 GB model)")
    def test_seedvr2_upscales_a_clip_in_overlapping_batches_and_keeps_its_sound(self):
        src = clip(self.tmp / "clip.mp4", "96x54", seconds=1.0, color="test")   # 24 frames
        seen, lines = [], []
        ok, message = upscale.seedvr2_clip(src, 108, on_progress=lambda d, t: seen.append((d, t)),
                                           log=lines.append, batch_cap=13)
        self.assertTrue(ok, message + "\n" + "\n".join(lines))
        s = {"method": "seedvr2", "short": 108}
        up = upscale.current(src, s)
        self.assertIsNotNone(up)
        info = probe(up)
        self.assertEqual(info["size"], (192, 108))
        self.assertTrue(info["audio"])
        frames = subprocess.run([FFPROBE, "-v", "error", "-count_packets", "-select_streams", "v",
                                 "-show_entries", "stream=nb_read_packets", "-of", "csv=p=0", str(up)],
                                capture_output=True, text=True).stdout.strip()
        self.assertEqual(frames, "24")
        self.assertTrue(any("overlap" in line for line in lines), lines)
        self.assertEqual(seen[-1], (24, 24))
        self.assertFalse(any(p.name.startswith(".seedvr2-") for p in self.tmp.iterdir()))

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
