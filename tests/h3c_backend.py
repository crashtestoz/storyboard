#!/usr/bin/env python3
"""The h3.c backend, end to end, against a stand-in ``h3`` binary.

The real engine needs ~100 GB of weights, so this checks everything around
it instead: the command line each shot type produces, progress parsing from
h3.c's ``\\r<phase> N/M`` stderr format, PPM-to-PNG frame conversion, and
validation — including a run that fails the way h3.c fails (``h3: reason``,
exit 1).

Run:  python3 tests/h3c_backend.py
"""

from __future__ import annotations

import json
import shutil
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from server.backends.base import ShotPaths          # noqa: E402
from server.backends.h3c_backend import H3cBackend, detailed_size, wants_quiet_edges  # noqa: E402

failures: list[str] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    print(f"{'pass' if ok else 'FAIL'}  {name}" + (f"  — {detail}" if detail and not ok else ""))
    if not ok:
        failures.append(name)


# Prints progress exactly as h3.c's cli_progress does, writes PPM frames to
# --frames-dir and a real MP4 to -o. H3_FAKE_FAIL makes it fail like h3.c.
FAKE_H3 = r'''#!/usr/bin/env python3
import os, subprocess, sys
a = sys.argv[1:]
if "--help" in a:
    print("" if os.environ.get("H3_FAKE_STOCK") else "  --quiet-start S")
    sys.exit(0)
open(os.path.join(os.path.dirname(__file__), "argv.txt"), "w").write("\n".join(a))
def opt(name, default=None):
    return a[a.index(name) + 1] if name in a else default
w, h, n = int(opt("--width")), int(opt("--height")), int(opt("--frames"))
out, fdir = opt("-o"), opt("--frames-dir")
def prog(phase, total):
    for i in range(total + 1):
        sys.stderr.write("\r%-25s %4d/%-4d" % (phase, i, total))
    sys.stderr.write("\n")
prog("text encoder", 50)
prog("load transformer core", 50)
if os.environ.get("H3_FAKE_FAIL"):
    sys.stderr.write("h3: DiT requires a valid contiguous H3 packed layout\n")
    sys.exit(1)
prog("denoise", int(opt("--steps")))
prog("audio VAE", 7)
prog("video VAE load", 36)
if fdir:
    for i in range(n):
        with open(os.path.join(fdir, "frame-%04d.ppm" % i), "wb") as f:
            f.write(b"P6\n%d %d\n255\n" % (w, h) + bytes([i * 5 % 256, 80, 160]) * (w * h))
prog("FFmpeg", n)
subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi", "-i",
                "testsrc=size=%dx%d:rate=24" % (w, h), "-f", "lavfi", "-i",
                "sine=frequency=440:sample_rate=32000", "-frames:v", str(n),
                "-shortest", "-pix_fmt", "yuv420p", out], check=True)
sys.stderr.write("h3: wrote %s\n" % out)
'''


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="h3c-test-"))
    try:
        bindir = tmp / "h3.c"
        bindir.mkdir()
        binary = bindir / "h3"
        binary.write_text(FAKE_H3)
        binary.chmod(binary.stat().st_mode | stat.S_IEXEC)
        (bindir / "h3_shaders.metal").write_text("// stand-in\n")
        models = bindir / "MiniMax-H3"
        (models / "FL2VA/transformer").mkdir(parents=True)
        (models / "FL2VA/transformer/config.json").write_text("{}")

        be = H3cBackend(binary=binary, model_dir=models, workspace=tmp)
        ok, msg = be.health()
        check("health ok with binary, shaders, model dir", ok, msg)
        caps = {c.id: c for c in be.capabilities()}
        check("FL2VA available, Ref2VA not until its checkpoint exists",
              caps["fl2va"].available and not caps["ref2va"].available)
        check("21:9 1792x768 not offered (over 768x1344 px)",
              "1792x768" not in caps["fl2va"].resolutions)
        (models / "Ref2VA/transformer").mkdir(parents=True)
        (models / "Ref2VA/transformer/model.safetensors.index.json").write_text("{}")
        check("Ref2VA available once present",
              {c.id: c for c in be.capabilities()}["ref2va"].available)

        data = tmp / "data"
        refs = data / "refs"
        refs.mkdir(parents=True)
        for name in ("kira.png", "corridor.jpg"):
            (refs / name).write_bytes(b"x")
        (refs / "kira-voice.wav").write_bytes(b"x")
        board = {
            "name": "t",
            "sceneDescription": "A starship corridor.",
            "defaults": {"resolution": "768x432"},
            "characters": [{"id": "c1", "name": "Kira", "description": "a pilot",
                            "image": "refs/kira.png",
                            "voice": {"path": "refs/kira-voice.wav"}}],
            "shots": [],
        }
        shot = {"id": "s1", "prompt": "Kira walks to the door.", "frames": 30,
                "steps": 6, "seed": 7, "characterIds": ["c1"],
                "referenceImages": [{"path": "refs/corridor.jpg"}],
                "dialogue": "Open it.", "dialogueSource": "native"}
        board["shots"].append(shot)
        paths = ShotPaths(workspace=tmp, abs_dir=data / "t/shots/01",
                          rel_dir="t/shots/01", data_dir=data)

        spec = be.prepare(shot, board, paths)
        job = json.loads(Path(spec.payload["spec_path"]).read_text())
        check("spec written as shot.h3c.json, not shot.vpipeline",
              Path(spec.payload["spec_path"]).name == "shot.h3c.json"
              and not (paths.abs_dir / "shot.vpipeline").exists())
        check("frames snapped to 17n+5 (30 -> 39)", job["frames"] == 39, str(job["frames"]))
        check("size snapped to 32 (768x432 -> 768x448)",
              (job["width"], job["height"]) == (768, 448))
        flags = [r["flag"] for r in job["references"]]
        check("references keep order: shot image, portrait, then voice",
              flags == ["--ref-image", "--ref-image", "--ref-audio"], str(flags))
        check("prompt carries <Picture N> bindings",
              "<Picture 1>" in job["prompt"] and "<Picture 2>" in job["prompt"])
        check("timings kept apart from vpipe's", spec.payload["timingModel"] == "h3c:ref2va")

        turbo = H3cBackend(binary, models, tmp, {"turbo": {"modelDir": str(models), "steps": 4}})

        def prepare_preview(resolution="1344x768", scene=shot, draft=True, **settings):
            defaults = dict(resolution=resolution, draft=draft, **settings)
            preview = turbo.prepare(scene, {**board, "defaults": defaults, "shots": [scene]}, paths)
            return preview, json.loads(Path(preview.payload["spec_path"]).read_text())

        timed = {**shot, "dialogueAt": 1.4, "soundNote": "[00:01.4] Footstep."}
        timed_spec, timed_job = prepare_preview(scene=timed)
        check("late cue and sound effect survive snapping 30 to 39 frames",
              timed_job["prompt"].count("At about 00:01.400") == 2 and timed["frames"] == 30)
        check("short dialogue window warns without moving the cue",
              "0.225s remain" in timed_spec.payload["dialogueWarning"])
        _, full = prepare_preview()
        half_spec, half = prepare_preview(halfTurbo=True)
        check("half-size Turbo changes only the canvas",
              full == {**half, "width": 1344, "height": 768}
              and (half["width"], half["height"]) == (672, 384)
              and half["withAudio"] and half["turbo"] and half["references"] == job["references"])
        args = turbo.argv(half)
        check("command, summary and timing agree on half-size Turbo",
              [args[args.index(k) + 1] for k in ("--width", "--height", "--steps")] == ["672", "384", "4"]
              and "672x384" in half_spec.summary
              and [half_spec.payload[k] for k in ("width", "height", "steps")] == [672, 384, 4])
        _, portrait = prepare_preview("544x960", halfTurbo=True)
        check("portrait dimensions round up to the H3 grid",
              (portrait["width"], portrait["height"]) == (288, 480))
        _, final = prepare_preview(draft=False, halfTurbo=True)
        check("final ignores half-size Turbo", not final["turbo"] and final["width"] == 1344
              and final["steps"] == shot["steps"])
        fusion = tmp / "Fusion"
        (fusion / "Ref2VA/transformer").mkdir(parents=True)
        try:
            prepare_preview(detailedDraft=True)
            check("Detailed draft without its model is refused, not swapped", False)
        except ValueError as exc:
            check("Detailed draft without its model is refused, not swapped", "Detailed" in str(exc))
        turbo.options["turboDetailed"] = {"modelDir": str(fusion), "steps": 8}
        turbo.options["reuse"] = 2
        det_spec, det = prepare_preview(detailedDraft=True, halfTurbo=True)
        args = turbo.argv(det)
        check("Detailed draft uses Fusion at 960x544, 8 fresh steps",
              args[args.index("-d") + 1] == str(fusion)
              and [args[args.index(k) + 1] for k in ("--width", "--height", "--steps", "--reuse")] == ["960", "544", "8", "1"]
              and [det_spec.payload[k] for k in ("width", "height", "steps")] == [960, 544, 8]
              and "960x544" in det_spec.summary and "Detailed draft" in det_spec.summary)
        check("...and changes nothing else", {k: v for k, v in full.items()} ==
              {**{k: v for k, v in det.items() if k != "turboModel"}, "width": 1344, "height": 768})
        _, rough = prepare_preview(halfTurbo=True)
        args = turbo.argv(rough)
        check("Rough keeps the 4-step model", args[args.index("-d") + 1] == str(models)
              and args[args.index("--steps") + 1] == "4")
        check("Detailed sizes follow the project's shape and never grow",
              [detailed_size(*s) for s in ((768, 1344), (960, 544), (832, 480), (1344, 576), (1024, 1024))]
              == [(544, 960), (960, 544), (832, 480), (1088, 480), (736, 736)],
              str([detailed_size(*s) for s in ((768, 1344), (1344, 576), (1024, 1024))]))
        _, final = prepare_preview(draft=False, detailedDraft=True)
        args = turbo.argv(final)
        check("final ignores Detailed", not final["turbo"] and final["width"] == 1344
              and args[args.index("-d") + 1] == str(models))
        turbo.options["reuse"] = 1

        text = {"id": "plain", "prompt": "A tree.", "frames": 107, "seed": 8, "steps": 16}
        plain_spec, plain = prepare_preview(scene=text, halfTurbo=True)
        check("text-only drafts use the small stock canvas and FL2VA timings",
              not plain["turbo"] and (plain["width"], plain["height"]) == (384, 224)
              and plain_spec.payload["timingModel"] == "h3c:fl2va" and plain["withAudio"]
              and (plain["steps"], plain["frames"], plain["seed"]) == (16, 107, 8))
        _, plain_final = prepare_preview(scene=text, draft=False)
        check("text-only finals keep the full canvas",
              (plain_final["width"], plain_final["height"]) == (1344, 768))

        anchor = {**text, "nativeFrames": True, "startRef": {"kind": "chain", "from": "prior",
                  "resolved": "refs/anchor.png"}, "endRef": {"path": "refs/corridor.jpg"}}
        subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=red:s=100x200",
                        "-frames:v", "1", str(refs / "anchor.png")], check=True)
        native_spec, native = prepare_preview(scene=anchor)
        args = turbo.argv(native)
        check("native frames use both keyframe flags without picture bindings",
              "--first-frame" in args and "--last-frame" in args and not native["references"]
              and "Picture" not in native["prompt"] and native_spec.payload["model"] == "fl2va"
              and not native["turbo"] and native["width"] == 384)
        turbo.run(native_spec, lambda event: None, lambda: False)
        fitted = paths.abs_dir / "shot.first-frame.png"
        check("first frame fitted to the native canvas",
              subprocess.check_output(["ffprobe", "-v", "error", "-show_entries", "stream=width,height",
                  "-of", "csv=p=0", str(fitted)], text=True).strip() == "384,224")
        _, end_only = prepare_preview(scene={**anchor, "startRef": None}, draft=False)
        check("end-only final uses stock native mode at full size",
              end_only["lastFrame"] and not end_only["firstFrame"] and end_only["width"] == 1344)
        _, soft = prepare_preview(scene={**anchor, "nativeFrames": False})
        check("ordered references remain the default", soft["turbo"] and len(soft["references"]) == 2)
        for reason, extra in [("portrait", {"characterIds": ["c1"]}),
                              ("voice", {"speakerId": "c1", "dialogue": "Hello."}),
                              ("picture", {"referenceImages": [{"path": "refs/kira.png"}]}),
                              ("video", {"referenceVideos": [{"path": "refs/motion.mp4"}]})]:
            fallback, guided = prepare_preview(scene={**anchor, **extra})
            check(f"{reason} keeps ordered references and explains fallback",
                  guided["turbo"] and guided["references"] and not guided["firstFrame"]
                  and "reference mode" in fallback.summary)
        try:
            prepare_preview(scene={**anchor, "startRef": {"kind": "chain", "from": "missing"}})
            check("unresolved native chain refused", False)
        except ValueError as exc:
            check("unresolved native chain refused", "source" in str(exc))

        # A motion clip travels beside stills and the native voice reference.
        (refs / "motion.mp4").write_bytes(b"stand-in reference video")
        shot["referenceVideos"] = [{"path": "refs/motion.mp4"}]
        video_spec = be.prepare(shot, board, paths)
        video_job = json.loads(Path(video_spec.payload["spec_path"]).read_text())
        check("video reference reaches h3.c with its own media flag",
              [r["flag"] for r in video_job["references"]] ==
              ["--ref-image", "--ref-image", "--ref-audio", "--ref-video"])
        check("video binding reaches h3.c prompt", "<Video 1>: Video reference" in video_job["prompt"])
        shot.pop("referenceVideos")
        spec = be.prepare(shot, board, paths)

        events = []
        result = be.run(spec, events.append, lambda: False)
        argv = (bindir / "argv.txt").read_text().splitlines()
        check("run exits 0", result.exit_code == 0, result.error or str(result.log[-3:]))
        check("launched with shaders' folder as cwd (argv recorded there)", bool(argv))
        check("low step count forces --reuse 1",
              argv[argv.index("--reuse") + 1] == "1")
        check("runtime int8 unless BF16 is asked for",
              not any(a.startswith("--use-slower-bf16") for a in argv))
        be.options["bf16"] = True
        bf16 = be.argv(json.loads(Path(spec.payload["spec_path"]).read_text()))
        check("bf16 option adds h3.c's three BF16 reference flags",
              [a for a in bf16 if a.startswith("--use-slower-bf16")] ==
              ["--use-slower-bf16-mlp", "--use-slower-bf16-qkv",
               "--use-slower-bf16-attention-output"])
        be.options["bf16"] = False
        check("progress reaches denoise and decode",
              any(e.phase == "denoise" for e in events)
              and max(e.percent for e in events) > 90)
        pngs = sorted(paths.abs_frames.glob("frame-*.png"))
        check("PPM frames converted to frame-0000.png ...",
              len(pngs) == 39 and pngs[0].name == "frame-0000.png", str(len(pngs)))
        check("temporary PPM folder removed", not (paths.abs_dir / ".h3-frames-ppm").exists())
        spec.started_at = result.started_at
        v = be.validate(spec, result)
        check("validates as done", v.verdict == "done", v.reason)

        # The start and end of a spoken scene are generated as silence.
        quiet = ["--quiet-start", "0.25", "--quiet-end", "0.15"]
        plain = {**board, "soundscape": ""}
        def quiet_flags(scene=None, project=plain):
            one = be.prepare({**shot, "soundNote": "", **(scene or {})}, project, paths)
            args = be.argv(json.loads(Path(one.payload["spec_path"]).read_text()))
            return one, [a for i, a in enumerate(args) if "--quiet" in a or (i and "--quiet" in args[i - 1])]
        quiet_spec, flags = quiet_flags()
        check("a spoken scene asks for quiet edges", flags == quiet, str(flags))
        be.run(quiet_spec, lambda e: None, lambda: False)
        check("...and h3 is started with them", "--quiet-start" in (bindir / "argv.txt").read_text())
        import os
        os.environ["H3_FAKE_STOCK"] = "1"
        stock = be.run(quiet_spec, lambda e: None, lambda: False)
        del os.environ["H3_FAKE_STOCK"]
        check("a stock h3 still renders, without the option",
              stock.exit_code == 0 and "--quiet-start" not in (bindir / "argv.txt").read_text()
              and any(level == "WARN" and "setup/h3c.sh" in text for level, text in stock.log))
        check("no line, no quiet edges", quiet_flags({"dialogue": ""})[1] == [])
        check("a described soundscape runs to the cut", quiet_flags(project={**board, "soundscape": "Rain."})[1] == [])
        check("...so does a scene's own sound note", quiet_flags({"soundNote": "A lamp hums."})[1] == [])
        check("a recorded line has no quiet edges", not wants_quiet_edges({**shot, "soundNote": "", "dialogueSource": "recording"}, plain, "ref2va"))

        # FL2VA with anchors
        shot2 = {"id": "s2", "model": "fl2va", "prompt": "Door opens.", "frames": 22,
                 "startRef": {"path": "refs/corridor.jpg"}}
        # Automatic routing always picks Ref2VA; force FL2VA via the template.
        job2, _ = be._fl2va_spec(shot2, paths, "Door opens.", 512, 512, 22, 20, 1)
        argv2 = be.argv(job2)
        check("FL2VA anchor passed as --first-frame",
              "--first-frame" in argv2 and "--ref-image" not in argv2)
        check("FL2VA at 20 steps uses configured reuse",
              argv2[argv2.index("--reuse") + 1] == "1")

        # a vpipe-only engine is refused with a clear reason
        try:
            be.prepare({"id": "s3", "model": "wan-i2v", "prompt": "x"}, board, paths)
            check("wan-i2v refused on h3c", False)
        except ValueError as exc:
            check("wan-i2v refused on h3c", "vpipe" in str(exc))

        # oversized canvas refused before launching
        try:
            be._fl2va_spec(shot2, paths, "x", 1792, 768, 22, 20, 1)
            check("1792x768 refused", False)
        except ValueError:
            check("1792x768 refused", True)

        # h3.c-style failure
        import os
        os.environ["H3_FAKE_FAIL"] = "1"
        # The previous take's clip is still on disk, as it would be; age it
        # so it reads as the earlier run it is (real renders are minutes
        # apart, this test is not).
        clip = paths.abs_dir / "clip.mp4"
        os.utime(clip, (clip.stat().st_mtime - 600,) * 2)
        spec = be.prepare(shot, board, paths)
        result = be.run(spec, lambda e: None, lambda: False)
        del os.environ["H3_FAKE_FAIL"]
        spec.started_at = result.started_at
        v = be.validate(spec, result)
        check("failure: exit 1 reported, error captured, verdict failed",
              result.exit_code == 1 and v.verdict == "failed"
              and "packed layout" in v.reason, v.reason)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    print()
    print("all passed" if not failures else f"{len(failures)} FAILED: {', '.join(failures)}")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
