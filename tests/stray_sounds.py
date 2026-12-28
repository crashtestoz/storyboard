"""A stray sound H3 leaves at the start or end of a spoken scene is silenced in the cut.

Run:  python3 tests/stray_sounds.py
"""

from __future__ import annotations

import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from server.assemble import assemble, native_speech_clips, stray_sounds  # noqa: E402
from tests.assemble_fade import FFMPEG, audio_peak_db  # noqa: E402

BURST_THEN_SPEECH = "if(lt(t,0.2)+gt(t,0.6),0.2*sin(2*PI*300*t),0)"
SPEECH_AT_ONCE = "if(lt(t,0.9)+gt(t,1.2),0.2*sin(2*PI*300*t),0)"
ROOM_TONE = "if(lt(t,0.2)+gt(t,0.6),0.2,0.003)*sin(2*PI*300*t)"
BLIP_AT_END = "if(between(t,0.6,1.5)+gt(t,1.88),0.2*sin(2*PI*300*t),0)"
LATE_LAST_WORD = "if(between(t,0.6,1.5)+between(t,1.7,1.88),0.2*sin(2*PI*300*t),0)"
SILENT_START = "if(gt(t,0.6),0.2*sin(2*PI*300*t),0)"


@unittest.skipUnless(FFMPEG and shutil.which("ffprobe"), "ffmpeg is needed")
class StraySounds(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)

    def clip(self, name: str, sound: str) -> Path:
        path = self.dir / f"{name}.mp4"
        subprocess.run([FFMPEG, "-y", "-loglevel", "error",
                        "-f", "lavfi", "-i", "color=c=blue:s=320x180:r=24:d=2",
                        "-f", "lavfi", "-i", f"aevalsrc='{sound}':s=48000:d=2",
                        "-pix_fmt", "yuv420p", str(path)], check=True)
        return path

    def cut(self, clips: list[Path], **options) -> tuple[Path, object]:
        out = self.dir / "final.mp4"
        res = assemble([(c.stem, c) for c in clips], out, 320, 180, options=options)
        self.assertTrue(res.ok, res.error)
        return out, res

    def test_burst_is_silenced_and_the_line_kept(self):
        a, b = self.clip("a", BURST_THEN_SPEECH), self.clip("b", BURST_THEN_SPEECH)
        out, res = self.cut([a, b], nativeSpeech=[str(a), str(b)])
        for start in (0.0, 2.0):
            self.assertLess(audio_peak_db(out, start + 0.03, 0.5), -50)
            self.assertGreater(audio_peak_db(out, start + 0.62, 0.05), -20)
        self.assertAlmostEqual(res.seconds, 4.0, places=2)
        self.assertEqual(sum("stray sound" in line for line in res.log), 2)

    def test_blip_at_the_end_is_silenced(self):
        a, b = self.clip("a", BLIP_AT_END), self.clip("b", BLIP_AT_END)
        out, res = self.cut([a, b], nativeSpeech=[str(a), str(b)])
        for start in (0.0, 2.0):
            self.assertLess(audio_peak_db(out, start + 1.6, 0.39), -50)
            self.assertGreater(audio_peak_db(out, start + 1.4, 0.08), -20)
        self.assertAlmostEqual(res.seconds, 4.0, places=2)

    def test_trimmed_scene(self):
        a = self.clip("a", BURST_THEN_SPEECH)
        out, _ = self.cut([a], nativeSpeech=[str(a)], trims={str(a): (0.125, 0.0)})
        self.assertLess(audio_peak_db(out, 0.0, 0.4), -50)
        self.assertGreater(audio_peak_db(out, 0.5, 0.05), -20)

    def test_other_openings_are_left_alone(self):
        for name, sound in (("speech", SPEECH_AT_ONCE), ("room", ROOM_TONE), ("silent", SILENT_START),
                            ("last-word", LATE_LAST_WORD)):
            with self.subTest(name):
                self.assertEqual(stray_sounds(self.clip(name, sound)), (0.0, None))

    def test_clip_without_native_speech_keeps_its_sound(self):
        a = self.clip("a", BURST_THEN_SPEECH)
        out, _ = self.cut([a])
        self.assertGreater(audio_peak_db(out, 0.05, 0.1), -20)

    def test_only_scenes_h3_spoke(self):
        shots = []
        for i, (line, source) in enumerate((("Hi", "native"), ("", "native"), ("Hi", "tts")), 1):
            folder = self.dir / "shots" / f"{i:02d}"
            folder.mkdir(parents=True)
            (folder / "clip.mp4").write_bytes(b"x" * 2048)
            shots.append({"dialogue": line, "renderedDialogueSource": source})
        self.assertEqual([Path(p).parent.name for p in native_speech_clips({"shots": shots}, self.dir)], ["01"])


if __name__ == "__main__":
    unittest.main()
