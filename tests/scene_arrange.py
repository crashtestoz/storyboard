"""Dragging and deleting scenes: clips and paths stay with their scenes.

Run:  python3 tests/scene_arrange.py
"""

from __future__ import annotations

import copy
import importlib.util
import itertools
import json
import sys
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import scene_swap as swap_tests  # noqa: E402
from server import scene_arrange  # noqa: E402
from server.app import build_server  # noqa: E402
from server.store import Store, default_shot, render_fingerprint, stale_reason  # noqa: E402


class ArrangeCase(swap_tests.SwapCase):
    """Intro, Trumpet, Verse (sings), Drums: all rendered and current."""

    SONG = False

    def arrange(self, *positions):
        return scene_arrange.arrange(self.store, self.slug, [self.ids[p - 1] for p in positions])

    def titles(self, board=None):
        return [s["title"] for s in (board or self.board())["shots"]]

    def folders(self):
        return sorted(p.name for p in (self.root / self.slug / "shots").iterdir())

    def check_clips(self, board):
        for n, shot in enumerate(board["shots"], 1):
            if not shot["outputs"]:
                self.assertFalse((self.root / self.slug / "shots" / f"{n:02d}" / "clip.mp4").exists())
                continue
            self.assertEqual(self.clip(n), shot["title"].encode() * 400)
            self.assertIn(f"/shots/{n:02d}/Jazz Night - scene {n:02d} - clip.mp4", shot["outputs"][0])
            for url in shot["outputs"] + [shot["thumb"]]:
                self.assertTrue((self.root / url[len("/media/"):].split("?")[0]).is_file(), url)


class Moving(ArrangeCase):
    def test_every_order_keeps_every_clip_with_its_scene(self):
        for order in itertools.permutations(range(4)):
            now = [s["id"] for s in self.board()["shots"]]
            board = scene_arrange.arrange(self.store, self.slug, [self.ids[i] for i in order])
            self.check_clips(board)
            self.assertEqual([stale_reason(s, board) for s in board["shots"]], [""] * 4, (now, order))
            self.assertEqual(self.folders(), ["01", "02", "03", "04"])

    def test_an_unrendered_scene_can_move_past_rendered_ones(self):
        board = self.board()
        board["shots"].append(dict(default_shot(board["defaults"]), title="New"))
        board = self.store.save(self.slug, board)
        self.ids = [s["id"] for s in board["shots"]]
        board = self.arrange(1, 5, 2, 3, 4)                           # how a mid-board scene is added by hand
        self.assertEqual(self.titles(board), ["Intro", "New", "Trumpet", "Verse", "Drums"])
        self.check_clips(board)

    def test_a_chained_scene_stays_current(self):
        board = self.board()
        shot = board["shots"][3]
        shot["startRef"] = {"kind": "chain", "from": self.ids[1], "label": "last frame of shot 2",
                            "resolved": f"{self.slug}/shots/02/frames/frame-0001.png"}
        shot["renderFingerprint"] = render_fingerprint(shot, board)
        self.store.save(self.slug, board)
        board = self.arrange(2, 1, 3, 4)
        self.assertEqual(board["shots"][3]["startRef"]["resolved"], f"{self.slug}/shots/01/frames/frame-0001.png")
        self.assertEqual(board["shots"][3]["startRef"]["label"], "last frame of shot 1")
        self.assertEqual(stale_reason(board["shots"][3], board), "")

    def test_the_same_order_changes_nothing(self):
        before = self.store.board_path(self.slug).read_text()
        self.arrange(1, 2, 3, 4)
        self.assertEqual(self.store.board_path(self.slug).read_text(), before)

    def test_everything_goes_back_when_a_folder_cannot_be_moved_or_the_board_saved(self):
        real, calls = Path.rename, []

        def failing(path, target):
            calls.append(path)
            if len(calls) == 5:
                raise OSError("no")
            return real(path, target)
        with patch.object(Path, "rename", failing), self.assertRaises(OSError):
            self.arrange(4, 2, 1)
        self.check_clips(self.board())
        self.assertEqual(self.folders(), ["01", "02", "03", "04"])
        with patch.object(Store, "save", side_effect=OSError("disk full")), self.assertRaises(OSError):
            self.arrange(4, 2, 1)
        self.assertEqual(self.titles(), ["Intro", "Trumpet", "Verse", "Drums"])
        self.check_clips(self.board())

    def test_an_order_from_an_old_page_and_locked_scenes_are_refused(self):
        with self.assertRaisesRegex(ValueError, "Reload"):
            scene_arrange.arrange(self.store, self.slug, [*self.ids, "gone"])
        with self.assertRaisesRegex(ValueError, "Reload"):
            self.arrange(1, 1, 2, 3)
        board = self.board()
        board["shots"][2]["locked"] = True
        self.store.save(self.slug, board)
        for order in ((1, 2, 4), (2, 3, 4), (3, 1, 2, 4)):
            with self.assertRaisesRegex(ValueError, "locked"):
                self.arrange(*order)
        self.check_clips(self.arrange(2, 1, 3, 4))                    # it keeps its own place


class Deleting(ArrangeCase):
    def test_later_clips_close_up_and_the_deleted_clip_is_kept(self):
        board = self.arrange(1, 3, 4)
        self.assertEqual(self.titles(board), ["Intro", "Verse", "Drums"])
        self.check_clips(board)
        self.assertEqual(self.folders(), ["01", "02", "03"])
        (kept,) = (self.root / self.slug / "work" / "deleted-scenes").iterdir()
        self.assertTrue(kept.name.startswith("02-trumpet-"))
        self.assertEqual((kept / "clip.mp4").read_bytes(), b"Trumpet" * 400)

    def test_a_scene_added_after_deleting_the_last_one_has_no_clip(self):
        board = self.arrange(1, 2, 3)
        board["shots"].append(dict(default_shot(board["defaults"]), title="New"))
        self.check_clips(self.store.save(self.slug, board))

    def test_a_picture_borrowed_from_the_deleted_scene_still_works(self):
        board = self.board()
        shot = board["shots"][3]
        shot["referenceImages"] = [{"path": f"{self.slug}/shots/02/frames/frame-0001.png"}]
        shot["renderFingerprint"] = render_fingerprint(shot, board)
        self.store.save(self.slug, board)
        board = self.arrange(1, 3, 4)
        path = board["shots"][2]["referenceImages"][0]["path"]
        self.assertEqual((self.root / path).read_bytes(), b"Trumpet")
        self.assertEqual(stale_reason(board["shots"][2], board), "")

    def test_all_can_be_deleted(self):
        self.assertEqual(self.arrange()["shots"], [])
        self.assertEqual(self.folders(), [])


class OnASongBoard(ArrangeCase):
    SONG = True

    def test_a_singing_scene_shows_as_changed_only_when_its_stretch_moves(self):
        board = self.arrange(2, 1, 3, 4)                              # both before the verse: it stays put
        self.assertEqual([bool(stale_reason(s, board)) for s in board["shots"]], [False] * 4)
        board = self.arrange(1, 3, 4)
        self.assertEqual([bool(stale_reason(s, board)) for s in board["shots"]], [False, True, False])
        self.check_clips(board)


class Changes(ArrangeCase):
    """What Storyboard AD and MCP ask for: delete these, move those."""

    def change(self, *changes):
        done = scene_arrange.change(self.store, self.slug, list(changes))
        self.check_clips(done["board"])
        return self.titles(done["board"]), done["summary"]

    def test_deletes_and_moves_happen_in_order_in_one_step(self):
        a, b, c, d = self.ids
        titles, summary = self.change({"delete": [b]}, {"move": [d, a], "after": c})
        self.assertEqual(titles, ["Verse", "Drums", "Intro"])
        self.assertIn("Deleted Shot 2 “Trumpet”", summary)
        self.assertIn("Shot 1 “Intro” is now shot 3", summary)
        self.assertEqual(len(list((self.root / self.slug / "work" / "board-backups").iterdir())), 1)

    def test_places(self):
        a, b, c, d = self.ids
        order = lambda change: scene_arrange.order_after(self.board()["shots"], [change])
        self.assertEqual(order({"move": [d], "before": a}), [d, a, b, c])
        self.assertEqual(order({"move": [a]}), [b, c, d, a])
        self.assertEqual(order({"move": [c, a, d, b]}), [c, a, d, b])

    def test_bad_changes_are_refused_and_nothing_moves(self):
        a, b, c, _ = self.ids
        for changes in ([], None, [{}], [{"delete": []}], [{"delete": a}], [{"delete": ["gone"]}], [{"delete": [a, a]}],
                        [{"delete": [a], "move": [b]}], [{"move": [a], "after": a}],
                        [{"move": [a], "after": b, "before": c}], [{"delete": [b]}, {"move": [a], "after": b}]):
            with self.assertRaises(ValueError, msg=changes):
                scene_arrange.change(self.store, self.slug, changes)
        self.assertEqual(self.titles(), ["Intro", "Trumpet", "Verse", "Drums"])

    def test_a_broken_chain_is_reported(self):
        board = self.board()
        board["shots"][2]["startRef"] = {"kind": "chain", "from": self.ids[1]}
        self.store.save(self.slug, board)
        shots = self.board()["shots"]
        a, b, c, d = self.ids
        self.assertIn("is deleted", scene_arrange.broken_chains(shots, [a, c, d])[0])
        self.assertIn("come after", scene_arrange.broken_chains(shots, [c, b, a, d])[0])
        self.assertEqual(scene_arrange.broken_chains(shots, [b, c, a, d]), [])
        self.assertIn("will not render", self.change({"delete": [b]})[1])


class OverHTTP(ArrangeCase):
    def setUp(self):
        super().setUp()
        self.using = False
        orch = SimpleNamespace(busy=True, stills_busy=False, uses=lambda slug: self.using)   # busy elsewhere
        self.server = build_server("127.0.0.1", 0, SimpleNamespace(store=self.store, orch=orch, data_dir=self.root))
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()
        super().tearDown()

    def send(self, method, path, body):
        req = Request(f"http://127.0.0.1:{self.server.server_port}/api/boards/{self.slug}{path}",
                      data=json.dumps(body).encode(), headers={"Content-Type": "application/json"}, method=method)
        try:
            with urlopen(req) as response:
                return response.status, json.loads(response.read())
        except HTTPError as error:
            body = json.loads(error.read() or b"{}")
            error.close()
            return error.code, body

    def test_the_page_gets_the_new_board(self):
        status, body = self.send("POST", "/arrange-shots", {"order": self.ids[::-1]})
        self.assertEqual(status, 200)
        self.assertEqual(self.titles(body["board"]), ["Drums", "Verse", "Trumpet", "Intro"])
        self.check_clips(body["board"])

    def test_mcp_deletes_moves_and_inserts(self):
        spec = importlib.util.spec_from_file_location("storyboard_mcp", Path(__file__).resolve().parents[1] / "mcp" / "server.py")
        mcp = importlib.util.module_from_spec(spec)
        # Read as the module loads; without it these calls go to the real app.
        address = f"http://127.0.0.1:{self.server.server_port}"
        with patch.dict("os.environ", {"SBV_MCP_URL": address}):
            spec.loader.exec_module(mcp)
        self.assertEqual(mcp.BASE_URL, address)
        tools = {t["name"]: t["fn"] for t in mcp.TOOLS}
        a, b, c, d = self.ids
        self.server.RequestHandlerClass.ctx.orch.busy = False              # inserting needs it idle

        def call(name, **args):
            out = tools[name]({"slug": self.slug, **args})
            self.check_clips(self.board())
            return [s["title"] for s in out["shots"]]

        self.assertEqual(call("sbv_delete_shots", shot_ids=[b]), ["Intro", "Verse", "Drums"])
        self.assertEqual(call("sbv_move_shots", shot_ids=[d], before_shot_id=a), ["Drums", "Intro", "Verse"])
        self.assertEqual(call("sbv_add_shot", shot={"title": "New"}, after_shot_id=d),
                         ["Drums", "New", "Intro", "Verse"])
        self.assertEqual(call("sbv_move_shots", shot_ids=[a]), ["Drums", "New", "Verse", "Intro"])
        tools["sbv_add_shot"]({"slug": self.slug, "shot": {"title": "Last"}, "after_shot_id": a})
        self.assertEqual(self.titles()[-1], "Last")
        with self.assertRaises(Exception):
            call("sbv_delete_shots", shot_ids=["gone"])

    def test_nothing_moves_while_this_board_is_rendering(self):
        self.using = True
        self.assertEqual(self.send("POST", "/arrange-shots", {"order": self.ids[::-1]})[0], 409)
        self.check_clips(self.board())

    def test_a_plain_save_cannot_detach_clips(self):
        page = self.board()
        for shots in (page["shots"][::-1], page["shots"][1:], page["shots"][:-1]):
            status, body = self.send("PUT", "", {**copy.deepcopy(page), "shots": shots})
            self.assertEqual(status, 409)
            self.assertIn("without them", body["error"])
        self.check_clips(self.board())

    def test_a_plain_save_still_edits_and_appends(self):
        page = self.board()
        page["shots"][1]["prompt"] = "edited"
        page["shots"].append(dict(default_shot(page["defaults"]), title="New"))
        status, body = self.send("PUT", "", page)
        self.assertEqual((status, body["board"]["shots"][1]["prompt"], len(body["board"]["shots"])), (200, "edited", 5))


del ArrangeCase

if __name__ == "__main__":
    unittest.main()
