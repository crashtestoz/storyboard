"""Reference video integration checks without model inference."""
import copy
import json
import io
from types import SimpleNamespace
import sys
import tempfile
import unittest
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from server.backends.base import ShotPaths
from server.backends.vpipe_backend import VpipeBackend, _reference_bindings, _ref2va_references, _resolved_prompt
from server.backends.h3c_backend import _classify_ref
from server.app import Handler
from server.store import Store, default_board, default_shot, render_fingerprint, _collect_media_usages


class ReferenceVideos(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.paths = ShotPaths(workspace=self.root, data_dir=self.root,
                               abs_dir=self.root / "test/shots/01", rel_dir="test/shots/01")
        self.board = default_board("Test")
        self.board["videoRecreation"] = True
        self.shot = default_shot(self.board["defaults"])
        self.shot.update(id="s1", prompt="Follow <Video 1>; replace the actor with Maya.",
                         referenceImages=[{"path": "test/refs/place.png"}],
                         referenceVideos=[{"path": "test/refs/motion.mp4"}])
        self.board["shots"] = [self.shot]

    def test_both_engines_receive_video_and_correct_prompt_tokens(self):
        bindings = _reference_bindings(self.shot, self.board, "ref2va")
        self.assertEqual([b["token"] for b in bindings], ["<Picture 1>", "<Video 1>"])
        refs = _ref2va_references(self.shot, self.board, self.paths)
        self.assertEqual([_classify_ref(r)["flag"] for r in refs], ["--ref-image", "--ref-video"])
        self.assertTrue(refs[-1].endswith("test/refs/motion.mp4"))
        prompt = _resolved_prompt(self.shot, self.board, model="ref2va")
        self.assertIn("<Video 1>: Video reference", prompt)
        self.assertIn("reference video for the scene's environment, composition", prompt)
        video_binding = next(b for b in bindings if b["token"] == "<Video 1>")
        self.assertIn("environment, composition", video_binding["role"])
        self.assertIn("replace the actor with Maya", prompt)
        sketch_refs = _ref2va_references({**self.shot, "referenceImages": []}, self.board, self.paths, sketch=True)
        self.assertEqual(sketch_refs[-1], refs[-1])

    def test_reference_singing_replaces_the_empty_dialogue_silence_guard(self):
        self.board['characters'] = [{'id':'e','name':'Edyta'},{'id':'p','name':'Peter'}]
        self.shot['characterIds'] = ['e','p']
        before = render_fingerprint(self.shot,self.board)
        original = _resolved_prompt(self.shot,self.board,model='ref2va')
        self.assertIn('mouth closed',original)
        self.shot['followReferenceSinging'] = True
        prompt = _resolved_prompt(self.shot,self.board,model='ref2va')
        self.assertIn('Reference performance priority',prompt)
        self.assertIn('syllable onsets',prompt)
        self.assertIn('visible mouth movement in the reference takes priority over soundtrack vocals',prompt)
        self.assertNotIn('mouth closed',prompt)
        self.assertNotIn('no vocal sounds of any kind',prompt)
        self.assertNotEqual(before,render_fingerprint(self.shot,self.board))
        # With no reference video this is an ordinary shot, in H3's own layout.
        self.shot['referenceVideos'] = []
        self.assertIn('lips closed',_resolved_prompt(self.shot,self.board,model='ref2va'))

    def test_non_singing_reference_keeps_background_music_and_separate_appearances(self):
        prompt = _resolved_prompt(self.shot,self.board,model='ref2va')
        self.assertIn('No on-screen dialogue or singing',prompt)
        self.assertIn('background soundtrack only',prompt)
        self.assertIn('cuts between individual performers',prompt)
        self.assertNotIn('no vocal sounds of any kind',prompt)

    def test_head_identity_scope_omits_conflicting_cast_body_and_wardrobe(self):
        self.board['characters'] = [{'id':'p','name':'Peter','description':'Peter wears a palm-leaf shirt and is 182cm tall.', 'image':{'path':'test/refs/peter.jpg'}}]
        self.shot['characterIds'] = ['p']
        original = _resolved_prompt(self.shot,self.board,model='ref2va')
        self.assertIn('palm-leaf shirt',original)
        before = render_fingerprint(self.shot,self.board)
        self.shot['castIdentityScope'] = 'head'
        prompt = _resolved_prompt(self.shot,self.board,model='ref2va')
        self.assertNotIn('palm-leaf shirt',prompt)
        self.assertNotIn('182cm',prompt)
        self.assertNotIn('persistent appearance details, clothing',prompt)
        self.assertIn('preserve face, facial features, hair and head shape',prompt)
        self.assertIn('retain the reference',prompt)
        self.assertNotEqual(before,render_fingerprint(self.shot,self.board))
        bindings = _reference_bindings(self.shot,self.board,'ref2va')
        self.assertIn('face, hair and head shape identity',next(b['role'] for b in bindings if b['name']=='Peter'))

    def test_project_video_mode_is_opt_in_and_preserves_saved_inputs(self):
        from server.video_recreation import enabled
        from server.storyboard_chat import validate_actions, compact_board_context
        action = {'tool':'set_board_fields','fields':{'videoRecreation':True}}
        self.assertEqual(validate_actions([action], self.board), [action])
        self.assertEqual(validate_actions([{'tool':'set_board_fields','fields':{'videoRecreation':'true'}}], self.board), [])
        self.assertTrue(compact_board_context(self.board, self.shot['id'])['videoRecreation'])
        self.assertFalse(enabled(default_board('Regular')))
        legacy = copy.deepcopy(self.board)
        legacy.pop('videoRecreation')
        self.assertTrue(enabled(legacy))
        store = Store(self.root)
        self.assertTrue(store.migrate(legacy)['videoRecreation'])
        self.assertFalse(store.migrate({'shots':[]})['videoRecreation'])
        before = render_fingerprint(self.shot,self.board)
        self.shot['followReferenceSinging'] = True
        self.shot['castIdentityParts'] = ['face']
        saved = copy.deepcopy(self.shot)
        self.board['videoRecreation'] = False
        self.assertFalse(any(b['token'].startswith('<Video') for b in _reference_bindings(self.shot,self.board,'ref2va')))
        self.assertFalse(any(r.endswith('.mp4') for r in _ref2va_references(self.shot,self.board,self.paths)))
        prompt = _resolved_prompt(self.shot,self.board,model='ref2va')
        self.assertNotIn('Reference performance priority',prompt)
        self.assertNotIn('Cast appearance selection priority',prompt)
        self.assertIn('Nobody speaks',prompt)
        self.assertNotEqual(before,render_fingerprint(self.shot,self.board))
        self.assertEqual(self.shot,saved)
        self.board['videoRecreation'] = True
        self.assertTrue(any(b['token']=='<Video 1>' for b in _reference_bindings(self.shot,self.board,'ref2va')))
        # Switching mode on a regular scene does not invalidate its render.
        regular = default_shot(self.board['defaults'])
        enabled_fingerprint = render_fingerprint(regular,self.board)
        self.board['videoRecreation'] = False
        self.assertEqual(enabled_fingerprint,render_fingerprint(regular,self.board))

    def test_checkbox_scope_and_empty_selection(self):
        from server.cast_appearance import selected_parts, PARTS
        from server.storyboard_chat import _clean_fields, SHOT_FIELDS
        self.assertEqual(selected_parts(self.shot), list(PARTS))
        self.board['characters'] = [{'id':'p', 'name':'Peter', 'description':'Palm-leaf shirt, 182cm tall.', 'image':{'path':'test/refs/peter.jpg'}}]
        self.shot['characterIds'] = ['p']
        self.shot['castIdentityParts'] = ['face', 'clothing', 'makeup']
        before = render_fingerprint(self.shot, self.board)
        prompt = _resolved_prompt(self.shot, self.board, model='ref2va')
        self.assertNotIn('Palm-leaf shirt', prompt)
        self.assertIn('Use Cast portraits for face, clothing and headwear and makeup.', prompt)
        self.assertIn('reference performers for hair, head shape, body shape and proportions and jewellery.', prompt)
        self.assertIn('take priority over', prompt)
        cleaned = _clean_fields({'castIdentityParts':['makeup','face','face']}, SHOT_FIELDS)
        self.assertEqual(cleaned['castIdentityParts'], ['face','makeup'])
        for invalid in ('face', ['unknown'], [True], None):
            self.assertNotIn('castIdentityParts', _clean_fields({'castIdentityParts':invalid}, SHOT_FIELDS))
        self.shot['castIdentityParts'] = []
        self.assertNotEqual(before, render_fingerprint(self.shot, self.board))
        self.assertFalse(any(b['name']=='Peter' for b in _reference_bindings(self.shot,self.board,'ref2va')))
        self.assertIn('original reference performers for all appearance attributes', _resolved_prompt(self.shot,self.board,model='ref2va'))

    def test_vpipe_graph_contains_the_video_file(self):
        backend = VpipeBackend(binary=self.root / "vpipe", workspace=self.root)
        pipeline, _ = backend._ref2va_spec(self.shot, self.board, self.paths,
            "Replace the actor", 768, 448, 39, 8, 0)
        encoder = next(s for s in pipeline["stages"] if s["type"] == "video-ref-encoder")
        self.assertTrue(encoder["config"]["references"][-1].endswith("motion.mp4"))

    def test_upload_endpoint_accepts_video(self):
        handler = object.__new__(Handler)
        handler.ctx = SimpleNamespace(store=Store(self.root), data_dir=self.root)
        handler.headers = {"Content-Type": "video/mp4", "X-Filename": "motion.mp4", "Content-Length": "5"}
        handler.rfile = io.BytesIO(b"video")
        handler._send_json = lambda value, status=200: value
        result = handler._upload_ref("test")
        self.assertEqual(result["path"], "test/refs/motion.mp4")
        self.assertEqual((self.root / result["path"]).read_bytes(), b"video")

    def test_unsupported_engine_refuses_video_instead_of_ignoring_it(self):
        backend = VpipeBackend(binary=self.root / "vpipe", workspace=self.root)
        self.board["defaults"]["model"] = "wan-i2v"
        with self.assertRaisesRegex(ValueError, "Reference videos require"):
            backend.prepare(self.shot, self.board, self.paths)

    def test_video_limits_and_deduplication(self):
        video = self.shot["referenceVideos"][0]
        self.shot["referenceVideos"] = [video, copy.deepcopy(video)]
        self.assertEqual(len(_ref2va_references(self.shot, self.board, self.paths)), 2)
        self.shot["referenceVideos"] = [{"path": f"test/refs/{i}.mp4"} for i in range(4)]
        with self.assertRaisesRegex(ValueError, "3 unique video"):
            _ref2va_references(self.shot, self.board, self.paths)

    def test_total_reference_limit(self):
        self.shot["referenceImages"] = [{"path": f"test/refs/{i}.png"} for i in range(9)]
        self.shot["referenceVideos"] = [{"path": f"test/refs/{i}.mp4"} for i in range(3)]
        self.board["characters"] = [{"id": "maya", "voice": {"path": "test/refs/voice.wav"}}]
        self.shot.update(dialogue="Hello", dialogueSource="native", speakerId="maya", characterIds=["maya"])
        with self.assertRaisesRegex(ValueError, "12 references"):
            _ref2va_references(self.shot, self.board, self.paths)
        self.shot["referenceImages"] = []
        refs = _ref2va_references(self.shot, self.board, self.paths)
        self.assertTrue(refs[0].endswith("voice.wav"))
        self.assertTrue(refs[1].endswith("0.mp4"))

    def test_library_offers_video_and_mixed_visual_media(self):
        store = Store(self.root)
        refs = self.root / "test/refs"
        refs.mkdir(parents=True)
        (refs / "motion.mp4").write_bytes(b"video")
        (refs / "portrait.png").write_bytes(b"image")
        (refs / "voice.wav").write_bytes(b"audio")
        store.save("test", self.board)
        videos = store.library(kind="video")
        self.assertEqual([r["label"] for r in videos], ["motion.mp4"])
        self.assertEqual({r["label"] for r in store.library(kind="visual")}, {"motion.mp4", "portrait.png"})
        self.assertTrue(videos[0]["used"])
        with self.assertRaises(ValueError):
            store.delete_library_item("test/refs/motion.mp4", kind="visual")

    def test_foreign_video_is_copied_into_project(self):
        store = Store(self.root)
        source = self.root / "original/refs/motion.mp4"
        source.parent.mkdir(parents=True)
        source.write_bytes(b"reference video")
        self.shot["referenceVideos"] = [{"path": "original/refs/motion.mp4"}]
        store.save("test", self.board)
        board = store.load("test")
        adopted = board["shots"][0]["referenceVideos"][0]["path"]
        self.assertEqual(adopted, "test/refs/motion.mp4")
        self.assertEqual((self.root / adopted).read_bytes(), source.read_bytes())

    def test_saved_video_is_used_and_invalidates_render(self):
        store = Store(self.root)
        refpath = self.root / "test/refs/motion.mp4"
        refpath.parent.mkdir(parents=True)
        refpath.write_bytes(b"reference")
        store.save("test", self.board)
        loaded = store.load("test")
        shot = loaded["shots"][0]
        self.assertEqual(shot["referenceVideos"], self.shot["referenceVideos"])
        self.assertIn("test/refs/motion.mp4", _collect_media_usages(loaded))
        before = render_fingerprint(shot, loaded)
        shot["referenceVideos"] = []
        self.assertNotEqual(before, render_fingerprint(shot, loaded))


if __name__ == "__main__":
    unittest.main()
