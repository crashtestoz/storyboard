"""Clips kept when only a scene's render options change.

Run:  python3 tests/scene_versions.py
"""

from __future__ import annotations

import json
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from urllib.error import HTTPError
from urllib.request import Request, urlopen

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from server import scene_arrange, scene_swap, scene_versions  # noqa: E402
from server.app import build_server  # noqa: E402
from server.backends.base import RunResult, JobSpec, Validation  # noqa: E402
from server.orchestrator import Orchestrator  # noqa: E402
from server.store import Store, default_shot, render_fingerprint, stale_reason  # noqa: E402


class FakeEngine:
    """Writes a clip that says what it was rendered from, or misbehaves."""

    id, label = "fake", "Fake"

    def __init__(self):
        self.renders, self.behave, self.during = [], {}, None

    def health(self):
        return True, ""

    def capability(self, _model):
        return None

    def capabilities(self):
        return []

    def cancel(self):
        pass

    def prepare(self, shot, board, paths):
        if self.behave.get(shot["title"]) == "unprepared":
            raise ValueError("no reference")
        defaults = board["defaults"]
        say = f"{shot['title']}|{shot['prompt']}|{defaults['resolution']}|{shot['steps']}|{shot['seed']}" \
              f"|{bool(defaults.get('draft'))}"
        paths.abs_dir.mkdir(parents=True, exist_ok=True)
        return JobSpec(shot_id=shot["id"], expected_outputs=[paths.abs_dir / "clip.mp4"],
                       frames_dir=paths.abs_dir / "frames",
                       payload={"say": say, "title": shot["title"], "steps": shot["steps"],
                                **dict(zip(("width", "height"), map(int, defaults["resolution"].split("x")))),
                                "draft": bool(defaults.get("draft"))})

    def run(self, spec, on_event, cancelled):
        how = self.behave.get(spec.payload["title"])
        self.renders.append(spec.payload["say"])
        if self.during:
            self.during()
        if how == "stopped":
            return RunResult(cancelled=True)
        if how != "empty":
            spec.frames_dir.mkdir(exist_ok=True)
            for n in range(1, 9):
                (spec.frames_dir / f"frame-{n:04d}.png").write_bytes(f"{spec.payload['say']} {n}".encode())
            spec.expected_outputs[0].write_bytes(spec.payload["say"].encode())
        return RunResult(exit_code=0, started_at=1, ended_at=61)

    def validate(self, spec, _result):
        how = self.behave.get(spec.payload["title"])
        if how in ("broken", "empty"):
            return Validation(verdict="failed", reason="black frames")
        return Validation(verdict="review" if how == "review" else "done")


class Case(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.store = Store(workspace=self.root, data_dir=self.root)
        self.engine = FakeEngine()
        self.orch = Orchestrator(self.engine, self.store, workspace=self.root, data_dir=self.root)
        self.orch._assemble = lambda slug: None
        self.slug, board = self.store.create("Jazz Night")
        board["defaults"]["resolution"] = "960x544"
        board["shots"] = [dict(default_shot(board["defaults"]), title=t, prompt=f"{t} plays.", steps=16, seed=7)
                          for t in ("One", "Two", "Three")]
        self.store.save(self.slug, board)
        self.ids = [s["id"] for s in self.board()["shots"]]
        self.render()
        self.engine.renders.clear()

    def tearDown(self):
        self.tmp.cleanup()

    def board(self):
        return self.store.load(self.slug)

    def shot(self, n=1):
        return self.board()["shots"][n - 1]

    def render(self, *numbers):
        self.orch.start(self.slug, [self.ids[n - 1] for n in numbers] or None)
        self.orch._thread.join(20)
        self.assertFalse(self.orch.busy)
        self.assertEqual(self.orch._error, "")

    def change(self, n=None, **fields):
        """As a save from the page: the board, then the versions."""
        board = self.board()
        (board["shots"][n - 1] if n else board["defaults"]).update(fields)
        board = self.store.save(self.slug, board)
        return scene_versions.sync(self.store, self.slug, board)[1]

    def says(self, n=1):
        """What the scene's clip was rendered from, in all the places it is read."""
        shot, folder = self.shot(n), self.root / self.slug / "shots" / f"{n:02d}"
        if not shot["outputs"]:
            self.assertFalse((folder / "clip.mp4").exists())
            return None
        text = (folder / "clip.mp4").read_text()
        for url in shot["outputs"]:
            self.assertIn(f"/shots/{n:02d}/Jazz Night - scene {n:02d} - clip.mp4", url)
            self.assertEqual(self.file(url).read_text(), text)
        self.assertTrue(self.file(shot["thumb"]).read_text().startswith(text))
        self.assertTrue(self.file(shot["logUrl"]).is_file())
        return text

    def file(self, url):
        return self.root / url[len("/media/"):].split("?")[0]

    def kept(self, n=1):
        board = self.board()
        return scene_versions.versions(self.store, self.slug, board, board["shots"][n - 1])


class SwitchingOptions(Case):
    def test_late_running_snapshot_recovers_verified_clip_and_thumbnail(self):
        board = self.board()
        shot = board["shots"][0]
        expected = {key: shot[key] for key in ("outputs", "thumb", "renderFingerprint")}
        shot.update(status="running", outputs=[], thumb=None, renderFingerprint=None,
                    prompt="An edit after the render.", heldVersion="older")
        self.store.save(self.slug, board)
        restored = self.shot()
        self.assertEqual(restored["status"], "done")
        self.assertTrue(self.file(restored["thumb"]).is_file())
        self.assertEqual({key: restored[key] for key in expected}, expected)
        self.assertEqual(restored["prompt"], "An edit after the render.")
        self.assertNotIn("heldVersion", restored)

        (self.root / self.slug / "shots/01/clip.mp4").write_bytes(b"another take")
        self.store.save(self.slug, board)
        self.assertFalse(self.shot()["outputs"])

    def test_half_turbo_only_switches_drafts_with_references(self):
        ref = self.root / self.slug / "refs/test.png"
        ref.parent.mkdir(exist_ok=True)
        ref.write_bytes(b"portrait")
        self.change(1, referenceImages=[{"path": str(ref.relative_to(self.root))}])
        self.change(draft=True)
        self.render()
        self.change(halfTurbo=True)
        self.assertTrue(stale_reason(self.shot(), self.board()))
        self.assertFalse(stale_reason(self.shot(2), self.board()))
        self.render(1)
        self.assertEqual(self.change(halfTurbo=False), [self.ids[0]])
        self.assertEqual(self.change(halfTurbo=True), [self.ids[0]])

        self.change(detailedDraft=True)
        self.assertTrue(stale_reason(self.shot(), self.board()))
        self.assertFalse(stale_reason(self.shot(2), self.board()))
        self.render(1)
        self.assertTrue(self.shot()["renderedOptions"]["detailedDraft"])
        self.assertEqual(self.change(detailedDraft=False), [self.ids[0]])   # Rough comes back
        self.assertEqual(self.change(detailedDraft=True), [self.ids[0]])    # and Detailed again

    def test_switch_model_restores_clips_and_render_all_skips_them(self):
        original = self.says()
        self.assertEqual(self.change(model="ltx-2.5"), self.ids)
        self.assertIsNone(self.says())
        self.assertEqual(self.kept()[0]["options"]["model"], "ref2va")
        self.render()
        ltx_key = self.shot()["renderFingerprint"]
        self.assertEqual(self.change(model="ref2va"), self.ids)
        self.assertEqual(self.says(), original)
        self.assertEqual(self.shot()["renderedOptions"]["model"], "ref2va")
        self.render()
        self.change(model="ltx-2.5")
        self.assertEqual(self.shot()["renderFingerprint"], ltx_key)
        self.render()
        self.assertEqual(len(self.engine.renders), 3)

    def test_editing_for_another_model_keeps_the_original_clip(self):
        original = self.says()
        self.change(model="ltx-2.5")
        self.change(1, prompt="Waves on the shore.")
        self.render(1)
        ltx = self.says()
        self.change(model="ref2va")
        self.assertEqual(self.says(), original)
        self.assertTrue(stale_reason(self.shot(), self.board()))
        self.change(model="ltx-2.5")
        self.assertEqual(self.says(), ltx)
        self.assertFalse(stale_reason(self.shot(), self.board()))
        self.assertEqual(len(self.engine.renders), 1)

    def ltx_as_recorded_before(self, steps=20):
        """An LTX clip from when the scene's own steps were still hashed."""
        self.change(model="ltx-2.5")
        self.change(1, steps=steps)
        self.render(1)
        board = json.loads(self.store.board_path(self.slug).read_text())
        shot = board["shots"][0]
        shot["renderFingerprint"] = render_fingerprint(shot, board, _steps=steps)
        shot["renderedOptions"]["steps"] = steps
        shot["renderedWith"]["steps"] = 8
        return board, shot

    def test_ltx_steps_do_not_ask_for_a_new_render(self):
        self.change(model="ltx-2.5")
        self.render(1)
        for steps in (20, 40, 8):
            self.change(1, steps=steps)
            self.assertFalse(stale_reason(self.shot(), self.board()))
        self.change(1, seed=8)
        self.assertTrue(stale_reason(self.shot(), self.board()))

    def test_other_models_still_count_steps(self):
        self.change(1, steps=20)
        self.assertTrue(stale_reason(self.shot(), self.board()))

    def test_older_ltx_clip_stays_current(self):
        board, shot = self.ltx_as_recorded_before()
        self.assertFalse(stale_reason(shot, board))
        self.store.board_path(self.slug).write_text(json.dumps(board))
        healed = self.board()
        self.assertEqual(healed["shots"][0]["renderFingerprint"], render_fingerprint(healed["shots"][0], healed))
        self.change(1, steps=30)
        self.assertFalse(stale_reason(self.shot(), self.board()))

    def test_ltx_clip_really_made_at_other_steps_is_changed(self):
        board, shot = self.ltx_as_recorded_before()
        shot["renderedWith"]["steps"] = 20
        self.assertTrue(stale_reason(shot, board))

    def test_older_kept_ltx_clip_comes_back_and_is_not_deleted(self):
        board, shot = self.ltx_as_recorded_before()
        said = self.says()
        scene_versions.file_away(self.store, self.slug, board, shot, 1)
        board["defaults"]["model"] = "ref2va"
        self.store.save(self.slug, board)
        self.change(model="ref2va")
        old = [v for v in self.kept() if v["options"]["model"] == "ltx-2.5"]
        self.assertEqual([v["options"]["steps"] for v in old], [20])
        self.change(model="ltx-2.5")
        self.assertEqual(self.says(), said)
        self.assertFalse(stale_reason(self.shot(), self.board()))
        self.assertEqual(self.change(), [])         # settled: it does not swap again

    def test_new_ltx_render_keeps_older_versions_of_the_same_content(self):
        board, shot = self.ltx_as_recorded_before()
        scene_versions.file_away(self.store, self.slug, board, shot, 1)
        self.store.save(self.slug, board)
        self.assertEqual(scene_versions.prune(self.store, self.slug, self.board(), self.shot()), 0)

    def test_steps_there_and_back_without_rendering(self):
        self.assertEqual(self.change(1, steps=20), [])
        self.assertTrue(stale_reason(self.shot(), self.board()))
        self.assertEqual(self.says(), "One|One plays.|960x544|16|7|False")      # still there to watch
        self.render(1)
        self.assertEqual(self.says(), "One|One plays.|960x544|20|7|False")
        self.assertEqual([v["options"]["steps"] for v in self.kept()], [16])
        self.assertEqual(self.change(1, steps=16), [self.ids[0]])
        self.assertEqual(self.says(), "One|One plays.|960x544|16|7|False")
        self.assertEqual((self.shot()["status"], stale_reason(self.shot(), self.board())), ("done", ""))
        self.assertEqual([v["options"]["steps"] for v in self.kept()], [20])
        self.assertEqual(self.change(1, steps=20), [self.ids[0]])
        self.assertEqual(self.says(), "One|One plays.|960x544|20|7|False")
        self.assertEqual(len(self.engine.renders), 1)

    def test_resolution_and_draft_bring_every_scene_back_and_render_all_skips_them(self):
        for field, value, back in (("resolution", "1280x704", "960x544"), ("draft", True, False)):
            self.engine.renders.clear()
            self.change(**{field: value})
            self.render()
            self.assertEqual(len(self.engine.renders), 3)
            self.assertEqual(self.change(**{field: back}), self.ids)
            self.render()
            self.assertEqual(len(self.engine.renders), 3, field)
            for n in (1, 2, 3):
                self.assertIn("|960x544|16|7|False", self.says(n))

    def test_a_change_render_all_sees_first_is_found_there(self):
        self.change(1, steps=20)
        self.render(1)
        board = self.board()
        board["shots"][0]["steps"] = 16                       # saved, but not through the page
        self.store.save(self.slug, board)
        self.render()
        self.assertEqual(len(self.engine.renders), 1)
        self.assertIn("|16|", self.says())

    def test_more_than_two_versions(self):
        for steps in (20, 24, 30):
            self.change(1, steps=steps)
            self.render(1)
        for steps in (16, 24, 20, 30, 16):
            self.assertEqual(self.change(1, steps=steps), [self.ids[0]])
            self.assertIn(f"|{steps}|", self.says())
            self.assertEqual(len(self.kept()), 3)

    def test_only_the_frames_that_are_needed_are_kept(self):
        self.change(1, steps=20)
        self.render(1)
        (folder,) = (self.root / self.slug / "scene-versions" / self.ids[0]).iterdir()
        frames = sorted(p.name for p in (folder / "frames").iterdir())
        self.assertLess(len(frames), 4)
        self.assertIn("frame-0008.png", frames)
        self.assertFalse(list(folder.glob("Jazz Night*")))    # the clip once, not twice

    def test_the_final_video_is_out_of_date_after_a_switch(self):
        self.change(1, steps=20)
        self.render(1)
        board = self.board()
        board["finalVideo"] = {"settingsFingerprint": "x", "parts": []}
        self.store.save(self.slug, board)
        self.change(1, steps=16)
        self.assertEqual(self.board()["finalVideo"]["settingsFingerprint"], "")

    def test_upscaled_and_dubbed_copies_come_back_too(self):
        folder = self.root / self.slug / "shots" / "01"
        for name in ("clip-x2.mp4", "clip-x2.json", "clip-dubbed.mp4"):
            (folder / name).write_text(name)
        (folder / "dialogue.wav").write_text("line")
        board = self.board()
        board["shots"][0].update(dubUrl=f"/media/{self.slug}/shots/01/clip-dubbed.mp4?t=1", dubAppliedMode="mix")
        self.store.save(self.slug, board)
        self.change(1, steps=20)
        self.render(1)
        self.assertFalse(self.shot()["dubUrl"] and "clip-dubbed" in self.shot()["dubUrl"]
                         and not self.file(self.shot()["dubUrl"]).is_file())
        self.assertTrue((folder / "dialogue.wav").is_file())
        self.change(1, steps=16)
        self.assertEqual((folder / "clip-x2.mp4").read_text(), "clip-x2.mp4")
        self.assertEqual(self.file(self.shot()["dubUrl"]).read_text(), "clip-dubbed.mp4")
        self.assertEqual(self.shot()["dubAppliedMode"], "mix")

    def test_a_clip_from_before_this_feature(self):
        board = self.board()
        for shot in board["shots"]:
            shot.pop("renderedOptions")
        self.store.save(self.slug, board)
        self.change(1, steps=20)
        self.render(1)
        self.assertEqual(self.kept()[0]["options"]["steps"], 16)
        self.change(resolution="1280x704")
        self.render(2)
        self.assertEqual(self.kept(2)[0]["needs"], {"resolution": "960x544"})
        self.change(resolution="960x544")
        self.assertIn("|960x544|", self.says(2))

    def test_a_locked_scene_is_left_alone(self):
        self.change(1, steps=20)
        self.render(1)
        self.change(1, locked=True)
        before = self.says()
        self.assertEqual(self.change(1, steps=16), [])
        self.assertEqual(self.says(), before)


class ChangingContent(Case):
    def test_undoing_an_edit_brings_the_clip_back_until_the_new_one_is_rendered(self):
        self.change(1, steps=20)
        self.render(1)
        self.change(1, prompt="One dances.")
        self.assertEqual([v["sameContent"] for v in self.kept()], [False])
        self.assertEqual(self.change(1, prompt="One plays.", steps=16), [self.ids[0]])
        self.assertIn("One plays.|960x544|16", self.says())
        self.change(1, prompt="One dances.")
        self.render(1)
        self.assertEqual(self.says(), "One|One dances.|960x544|16|7|False")
        self.assertEqual(self.kept(), [])
        self.assertFalse((self.root / self.slug / "scene-versions" / self.ids[0]).exists())

    def test_nothing_is_deleted_by_a_render_that_is_not_good(self):
        for how in ("review", "broken", "stopped", "empty", "unprepared"):
            with self.subTest(how):
                self.engine.behave = {}
                self.change(1, prompt="One plays.", steps=16)
                self.render(1)
                self.change(1, prompt="One dances.")
                self.engine.behave = {"One": how}
                self.render(1)
                self.change(1, prompt="One plays.")
                self.assertIn("One plays.|960x544|16", self.says())
                self.assertEqual(self.shot()["status"], "done")

    def test_an_edit_during_the_render_does_not_cost_the_other_versions(self):
        self.change(1, steps=20)

        def edit():
            board = self.board()
            board["shots"][0]["prompt"] = "One sleeps."
            self.store.save(self.slug, board)
        self.engine.during = edit
        self.render(1)
        self.engine.during = None
        self.assertIn("One plays.|960x544|20", self.says())
        self.assertEqual(self.change(1, prompt="One plays.", steps=16), [self.ids[0]])


class RendersThatDoNotFinish(Case):
    def test_the_earlier_clip_is_put_back(self):
        for how, status in (("stopped", "done"), ("empty", "failed"), ("unprepared", "failed")):
            with self.subTest(how):
                self.engine.behave = {"One": how}
                self.change(1, steps=20)
                self.render(1)
                self.assertIn("|16|", self.says())
                self.assertEqual(self.shot()["status"], status)
                self.assertNotIn("heldVersion", self.shot())
                self.change(1, steps=16)
                self.assertEqual(self.shot()["status"], "done")       # it is what the board asks for again
                self.assertEqual(self.kept(), [])

    def test_stopping_puts_back_the_scenes_not_reached(self):
        self.change(resolution="1280x704")
        self.engine.during = self.orch._cancel.set
        self.render()
        self.assertEqual(len(self.engine.renders), 1)
        for n in (1, 2, 3):
            self.assertIn("|960x544|", self.says(n))

    def test_the_app_quitting_mid_render(self):
        self.change(1, steps=20)
        self.orch._prime_batch(self.slug, [self.ids[0]])      # and never ran
        self.assertIsNone(self.says())
        self.assertEqual(scene_versions.sync(self.store, self.slug, self.board())[1], [self.ids[0]])
        self.assertIn("|16|", self.says())

    def test_rendering_the_same_settings_again(self):
        self.engine.behave = {"One": "stopped"}
        self.render(1)
        self.assertIn("|16|", self.says())
        self.engine.behave = {}
        self.render(1)
        self.assertEqual(self.kept(), [])
        for how in ("broken", "review"):                      # a worse take: the good one can be picked
            self.engine.behave = {"One": how}
            self.render(1)
            self.assertEqual(self.shot()["status"], "failed" if how == "broken" else "review")
            (good,) = self.kept()
            scene_versions.use(self.store, self.slug, self.ids[0], good["key"])
            self.assertEqual(self.shot()["status"], "done")
            self.assertIn("|16|", self.says())
            self.assertEqual([v["status"] for v in self.kept()], [] if how == "broken" else ["review"])


class LinkedScenes(Case):
    def setUp(self):
        super().setUp()
        board = self.board()
        board["shots"][1]["startRef"] = {"kind": "chain", "from": self.ids[0], "label": "last frame of shot 1"}
        self.store.save(self.slug, board)
        self.render(2)
        self.engine.renders.clear()
        self.assertEqual(stale_reason(self.shot(2), self.board()), "")

    def test_both_scenes_go_back_together(self):
        self.change(1, steps=20)
        self.render(1)
        self.assertTrue(stale_reason(self.shot(2), self.board()))
        self.render(2)
        self.assertTrue(self.kept(2)[0]["otherStartFrame"])
        self.assertEqual(self.change(1, steps=16), self.ids[:2])
        self.assertEqual([stale_reason(self.shot(n), self.board()) for n in (1, 2)], ["", ""])
        self.assertEqual(self.change(1, steps=20), self.ids[:2])
        self.assertEqual([stale_reason(self.shot(n), self.board()) for n in (1, 2)], ["", ""])
        self.assertEqual(len(self.engine.renders), 2)

    def test_moving_and_inserting_scenes(self):
        def rearranged(act):
            self.change(1, steps=16)
            self.change(2, steps=16)
            self.change(2, steps=20)
            if not any(v["options"]["steps"] == 20 for v in self.kept(2)) and stale_reason(self.shot(2), self.board()):
                self.render(2)
            act()
            ids = [s["id"] for s in self.board()["shots"]]
            n = ids.index(self.ids[1]) + 1
            self.assertEqual(stale_reason(self.shot(n), self.board()), "")
            self.assertEqual(self.change(n, steps=16), [self.ids[1]])
            self.assertEqual(stale_reason(self.shot(n), self.board()), "")
            self.assertIn("Two|Two plays.|960x544|16", self.says(n))
            self.assertEqual(self.change(n, steps=20), [self.ids[1]])
            self.assertIn("Two|Two plays.|960x544|20", self.says(n))
        rearranged(lambda: scene_arrange.arrange(self.store, self.slug, [self.ids[i] for i in (2, 0, 1)]))

    def test_renaming_the_project(self):
        self.change(2, steps=20)
        self.render(2)
        self.slug, board = self.store.rename(self.slug, "Blues Night")
        self.assertEqual([stale_reason(s, board) for s in board["shots"]], ["", "", ""])
        self.assertEqual(self.change(2, steps=16), [self.ids[1]])
        shot = self.shot(2)
        self.assertEqual(stale_reason(shot, self.board()), "")
        self.assertIn("|16|", self.file(shot["outputs"][0]).read_text())
        self.assertIn("Blues Night - scene 02", shot["outputs"][0])


class MovingAndDeleting(Case):
    def test_versions_follow_their_scene_and_go_with_a_deleted_one(self):
        self.change(3, steps=20)
        self.render(3)
        scene_arrange.arrange(self.store, self.slug, [self.ids[2], self.ids[0], self.ids[1]])
        self.assertEqual(self.change(1, steps=16), [self.ids[2]])
        self.assertIn("Three|Three plays.|960x544|16", self.says(1))
        scene_arrange.arrange(self.store, self.slug, [self.ids[0], self.ids[1]])
        self.assertFalse((self.root / self.slug / "scene-versions" / self.ids[2]).exists())
        (gone,) = (self.root / self.slug / "work" / "deleted-scenes").iterdir()
        self.assertEqual(len(list((gone / "versions").iterdir())), 1)


    def test_the_ad_swapping_two_scenes(self):
        board = self.board()                                  # scene 2 uses a picture from scene 1's folder
        board["shots"][1]["referenceImages"] = [{"path": f"{self.slug}/shots/01/frames/frame-0001.png"}]
        self.store.save(self.slug, board)
        self.render(2)
        self.change(2, steps=20)
        self.render(2)
        scene_swap.swap(self.store, self.slug, self.ids[0], self.ids[2])
        self.assertEqual(self.change(2, steps=16), [self.ids[1]])
        self.assertEqual(stale_reason(self.shot(2), self.board()), "")


class SeedTakes(Case):
    def test_adopting_a_take_keeps_the_clip_it_replaces(self):
        self.orch.start_seed_sweep(self.slug, self.ids[0], seeds=[99])
        self.orch._thread.join(20)
        self.orch.adopt_seed_take(self.slug, self.ids[0], 99)
        self.assertIn("|99|", self.says())
        self.assertEqual(self.shot()["renderedOptions"]["seed"], 99)
        self.assertEqual(self.change(1, seed=7), [self.ids[0]])
        self.assertIn("|16|7|", self.says())
        self.assertEqual(self.change(1, seed=99), [self.ids[0]])
        self.assertIn("|99|", self.says())


class OverHttp(Case):
    def setUp(self):
        super().setUp()
        self.server = build_server("127.0.0.1", 0, SimpleNamespace(
            store=self.store, orch=self.orch, data_dir=self.root))
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        super().tearDown()

    def call(self, method, path, body=None):
        req = Request(f"http://127.0.0.1:{self.server.server_address[1]}/api/boards/{self.slug}{path}",
                      data=json.dumps(body).encode() if body is not None else None, method=method)
        try:
            with urlopen(req) as res:
                return res.status, json.loads(res.read())
        except HTTPError as exc:
            return exc.code, json.loads(exc.read())

    def test_the_page_is_told_what_came_back(self):
        page = self.call("GET", "")[1]["board"]
        page["shots"][0]["steps"] = 20
        self.assertEqual(self.call("PUT", "", page)[1]["switched"], {})
        self.render(1)
        page = self.call("GET", "")[1]["board"]
        page["shots"][0]["steps"] = 16
        res = self.call("PUT", "", page)[1]
        self.assertEqual(list(res["switched"]), [self.ids[0]])
        got = res["switched"][self.ids[0]]
        self.assertIn("|16|", self.file(got["outputs"][0]).read_text())
        self.assertNotIn(self.ids[0], json.dumps(self.orch.status()["runs"]))
        # The page's own copy still has the 20-step clip; saving it changes nothing.
        self.assertEqual(self.call("PUT", "", page)[1]["switched"], {})
        self.assertIn("|16|", self.says())

    def test_list_use_and_delete(self):
        page = self.call("GET", "")[1]["board"]
        page["shots"][0]["steps"] = 20
        self.call("PUT", "", page)
        self.render(1)
        path = f"/shots/{self.ids[0]}/versions"
        listed = self.call("GET", path)[1]
        self.assertEqual(listed["current"]["steps"], 20)
        (version,) = listed["versions"]
        self.assertTrue(self.file(version["clipUrl"]).is_file())
        self.assertTrue(self.file(version["thumbUrl"]).is_file())
        code, res = self.call("POST", f"{path}/{version['key']}/use", {})
        self.assertEqual(code, 200)
        self.assertEqual(res["switched"][self.ids[0]]["steps"], 16)
        self.assertIn("|16|", self.says())
        (version,) = self.call("GET", path)[1]["versions"]
        self.assertEqual(version["options"]["steps"], 20)
        self.assertEqual(self.call("DELETE", f"{path}/{version['key']}")[0], 200)
        self.assertEqual(self.call("GET", path)[1]["versions"], [])
        self.assertEqual(self.call("DELETE", f"{path}/{version['key']}")[0], 404)
        self.assertEqual(self.call("DELETE", f"{path}/..")[0], 400)

    def test_a_version_that_does_not_fit_the_board_is_refused(self):
        self.change(resolution="1280x704")
        self.render(1)
        path = f"/shots/{self.ids[0]}/versions"
        (version,) = self.call("GET", path)[1]["versions"]
        code, res = self.call("POST", f"{path}/{version['key']}/use", {})
        self.assertEqual((code, "resolution" in res["error"]), (409, True))
        self.change(1, prompt="Other.")
        self.assertEqual(self.call("POST", f"{path}/{version['key']}/use", {})[0], 409)
        self.assertIn("|1280x704|", self.says())


if __name__ == "__main__":
    unittest.main()
