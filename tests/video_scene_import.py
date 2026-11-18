"""Video import: real FFmpeg cut detection, extraction, timing and safe appends."""
import copy
import io
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from server import video_scene_import as vi
from server.app import Handler
from server.backends.h3c_backend import H3C_FRAME_RULE
from server.backends.vpipe_backend import H3_FRAME_RULE, _ref2va_references
from server.backends.base import ShotPaths
from server.store import Store, default_shot


@unittest.skipUnless(shutil.which('ffmpeg') and shutil.which('ffprobe'), 'requires FFmpeg')
class VideoImport(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.store = Store(self.root)
        self.slug, board = self.store.create('Import test')
        self.source = self.store.refs_dir(self.slug) / 'source.mp4'
        args = ['ffmpeg', '-v', 'error', '-y']
        for color in ('red', 'blue', 'green'):
            args += ['-f', 'lavfi', '-i', f'color=c={color}:s=160x96:r=24:d=3']
        args += ['-f', 'lavfi', '-i', 'sine=frequency=440:sample_rate=32000:duration=9',
                 '-filter_complex', '[0:v][1:v][2:v]concat=n=3:v=1:a=0[v]',
                 '-map', '[v]', '-map', '3:a', '-c:v', 'libx264', '-c:a', 'aac', str(self.source)]
        subprocess.run(args, check=True, capture_output=True)
        self.rel = str(self.source.relative_to(self.root))
        board['videoRecreation'] = True
        template = default_shot(board['defaults'])
        template.update(prompt='Replace the woman with Edyta and the man with Peter in <Video 1>.',
                        characterIds=['edyta', 'peter'], castIdentityParts=['face','hair','head'], dialogue='Do not repeat me.',
                        followReferenceSinging=True, fadeInSeconds=2, referenceVideos=[{'path':self.rel}])
        board['characters'] = [{'id':'edyta','name':'Edyta'}, {'id':'peter','name':'Peter'}]
        board['shots'] = [template]
        self.template = template
        self.store.save(self.slug, board)

    def plan(self, mode='cuts'):
        return vi.plan_import(self.store, self.slug, {'path':self.rel,'mode':mode,'maxSeconds':5}, H3C_FRAME_RULE)

    def test_scene_direction_validation(self):
        board = self.store.load(self.slug)
        segments = [(0,72,73),(72,144,73)]
        for value in ([{'startFrame':1}], [{'startFrame':True}], [{'startFrame':0,'characterIds':['missing']}],
                      [{'startFrame':0,'followReferenceSinging':'yes'}], [{'startFrame':0,'prompt':1}],
                      [{'startFrame':0},{'startFrame':0}]):
            with self.assertRaises(ValueError):
                vi.clean_scene_directions({'sceneDirections':value},segments,board)
        result = vi.clean_scene_directions({'sceneDirections':[{'startFrame':72,'characterIds':[], 'followReferenceSinging':True, 'prompt':'Solo drummer.'}]},segments,board)
        self.assertEqual(result[72]['characterIds'],[])
        self.assertTrue(result[72]['followReferenceSinging'])
        self.assertNotIn(0,result)

    def test_regular_project_requires_video_mode_before_import(self):
        board = self.store.load(self.slug)
        board['videoRecreation'] = False
        self.store.save(self.slug,board)
        with self.assertRaisesRegex(ValueError,'Enable Video recreation'):
            self.plan()

    def test_detect_cuts_and_create_timed_scenes(self):
        before = self.source.read_bytes()
        plan = self.plan()
        self.assertEqual([(s['startFrame'],s['endFrame']) for s in plan['segments']], [(0,72),(72,144),(144,216)])
        self.assertEqual(plan['detectedCuts'], 2)
        progress = []
        result = vi.create_scenes(self.store, self.slug, {'plan':plan,'templateShotId':self.template['id'], 'sceneDirections':[{'startFrame':72,'prompt':'Close-up of Edyta listening, lips relaxed.','characterIds':['edyta'],'followReferenceSinging':False}]}, H3C_FRAME_RULE, progress.append)
        shots = result['board']['shots']
        self.assertEqual(len(shots),4)
        self.assertEqual(shots[0]['prompt'], self.template['prompt'])
        self.assertEqual(len(result['shotIds']),3)
        self.assertEqual(sum(s['frames']-round(24*s['trimOut']) for s in shots[1:]),216)
        for shot in shots[1:]:
            self.assertEqual(shot['prompt'], 'Close-up of Edyta listening, lips relaxed.' if shot['sourceVideo']['startFrame']==72 else vi.scene_direction_defaults())
            self.assertFalse(shot['followReferenceSinging'])
            self.assertEqual(shot['characterIds'],['edyta'] if shot['sourceVideo']['startFrame']==72 else ['edyta','peter'])
            self.assertEqual(shot['castIdentityParts'],['face','hair','head'])
            self.assertEqual(shot['dialogue'],'')
            self.assertEqual(shot.get('fadeInSeconds',0),0)
            self.assertLessEqual(shot['frames'],362)
            self.assertEqual(shot['frames'] % 17,5)
            ref = self.root / shot['referenceVideos'][0]['path']
            self.assertTrue(ref.is_file())
            self.assertTrue((self.root / shot['thumb'].removeprefix('/media/')).is_file())
            probe = subprocess.run(['ffprobe','-v','error','-select_streams','v:0','-count_frames',
                        '-show_entries','stream=nb_read_frames','-of','json',str(ref)],capture_output=True,text=True,check=True)
            self.assertEqual(int(json.loads(probe.stdout)['streams'][0]['nb_read_frames']),shot['frames'])
            paths = ShotPaths(workspace=self.root, data_dir=self.root, abs_dir=self.root/'shots', rel_dir='shots')
            self.assertEqual(_ref2va_references(shot,result['board'],paths),[str(ref.resolve())])
        self.assertEqual(self.source.read_bytes(),before)
        replay = vi.create_scenes(self.store,self.slug,{'plan':plan},H3C_FRAME_RULE)
        self.assertEqual(replay['shotIds'],result['shotIds'])
        self.assertEqual(len(replay['board']['shots']),4)
        self.assertTrue(progress)

    def rapid_source(self):
        args=['ffmpeg','-v','error','-y']
        for color in ('black','red','blue'):
            args+=['-f','lavfi','-i',f'color=c={color}:s=160x96:r=24:d=2']
        args+=['-f','lavfi','-i','sine=frequency=440:sample_rate=32000:duration=3',
               '-filter_complex','[0:v]trim=end_frame=11,setpts=PTS-STARTPTS[a];[1:v]trim=end_frame=26,setpts=PTS-STARTPTS[b];[2:v]trim=end_frame=25,setpts=PTS-STARTPTS[c];[a][b][c]concat=n=3:v=1:a=0[v]',
               '-map','[v]','-map','3:a','-t',str(62/24),'-c:v','libx264','-c:a','aac',str(self.source)]
        subprocess.run(args,check=True,capture_output=True)

    def test_rapid_cuts_survive_and_short_references_keep_audio_and_timing(self):
        self.rapid_source()
        plan=vi.plan_import(self.store,self.slug,{'path':self.rel,'maxSeconds':8},H3C_FRAME_RULE)
        self.assertEqual([(s['startFrame'],s['endFrame']) for s in plan['segments']],[(0,37),(37,62)])
        self.assertEqual(plan['leadingBlackFrames'],11)
        self.assertEqual(plan['groupedCuts'],0)
        self.assertEqual(plan['threshold'],.15)
        result=vi.create_scenes(self.store,self.slug,{'plan':plan},H3C_FRAME_RULE)
        shots=result['board']['shots'][1:]
        self.assertEqual(sum(s['frames']-round(24*s['trimOut']) for s in shots),62)
        self.assertTrue(all(s['frames']==56 for s in shots))
        paths=[self.root/s['referenceVideos'][0]['path'] for s in shots]
        for path in paths:
            info=vi.video_info(path)
            self.assertTrue(info['hasAudio'])
            self.assertAlmostEqual(info['duration'],56/24,places=2)
        # The second reference starts on blue, not a leaked red frame.
        pixel=subprocess.run(['ffmpeg','-v','error','-i',str(paths[1]),'-vf','scale=1:1','-frames:v','1','-f','rawvideo','-pix_fmt','rgb24','-'],capture_output=True,check=True).stdout
        self.assertGreater(pixel[2],pixel[0]+100)
        grouped=vi.plan_import(self.store,self.slug,{'path':self.rel,'maxSeconds':8,'minSceneSeconds':2},H3C_FRAME_RULE)
        self.assertEqual(len(grouped['segments']),1)
        self.assertEqual(grouped['groupedCuts'],1)

    @unittest.skipUnless(shutil.which('cc') and (Path(__file__).resolve().parents[2]/'h3.c/h3_ffmpeg.c').is_file(), 'requires native h3.c source and C compiler')
    def test_native_h3_media_reader_accepts_imported_reference_padding(self):
        app=Path(__file__).resolve().parents[1]
        native=app.parent/'h3.c'
        probe=self.root/'h3-media-probe'
        subprocess.run(['cc','-std=c11','-D_DARWIN_C_SOURCE','-I',str(native),str(app/'tests/h3_reference_media.c'),str(native/'h3_ffmpeg.c'),'-lpthread','-lm','-o',str(probe)],check=True,capture_output=True)
        self.rapid_source()
        plan=vi.plan_import(self.store,self.slug,{'path':self.rel},H3C_FRAME_RULE)
        result=vi.create_scenes(self.store,self.slug,{'plan':plan},H3C_FRAME_RULE)
        for shot in result['board']['shots'][1:]:
            path=self.root/shot['referenceVideos'][0]['path']
            native_result=subprocess.run([str(probe),str(path),str(shot['frames'])],capture_output=True,text=True,check=True)
            decoded=json.loads(native_result.stdout)
            self.assertEqual(decoded['frames'],56)
            self.assertGreaterEqual(decoded['audioSamples'],64000)
        # Reproduce the previous bug: a nominal 2s/48-frame file becomes 39 frames.
        old=self.root/'old-48-frame-reference.mp4'
        subprocess.run(['ffmpeg','-v','error','-y','-i',str(path),'-frames:v','48','-t','2','-c:v','libx264','-c:a','aac',str(old)],check=True,capture_output=True)
        rejected=subprocess.run([str(probe),str(old),'56'],capture_output=True,text=True)
        self.assertEqual(rejected.returncode,2)
        self.assertIn('decoded 39 frames',rejected.stderr)

    def test_lower_default_threshold_finds_a_subtler_cut(self):
        args=['ffmpeg','-v','error','-y']
        for color in ('0x444444','0x5c5c5c'):
            args+=['-f','lavfi','-i',f'color=c={color}:s=160x96:r=24:d=2']
        args+=['-filter_complex','[0:v][1:v]concat=n=2:v=1:a=0','-c:v','libx264',str(self.source)]
        subprocess.run(args,check=True,capture_output=True)
        old=vi.plan_import(self.store,self.slug,{'path':self.rel,'maxSeconds':8,'threshold':.3},H3C_FRAME_RULE)
        new=vi.plan_import(self.store,self.slug,{'path':self.rel,'maxSeconds':8},H3C_FRAME_RULE)
        self.assertEqual(len(old['segments']),1)
        self.assertEqual(len(new['segments']),2)

    def test_fixed_plan_and_frame_rule(self):
        for rule in (H3C_FRAME_RULE,H3_FRAME_RULE):
            plan = vi.plan_import(self.store,self.slug,{'path':self.rel,'mode':'fixed','maxSeconds':5},rule)
            self.assertEqual([(s['startFrame'],s['endFrame']) for s in plan['segments']],[(0,108),(108,216)])
            self.assertTrue(all(s['frames']-s['trimOut']==108 for s in plan['segments']))

    def test_failed_extraction_leaves_board_and_files_unchanged(self):
        plan = self.plan('fixed')
        original = vi._run
        def failing(argv, *a, **kw):
            if str(argv[-1]).endswith('scene-002.mp4'):
                raise ValueError('simulated encoder failure')
            return original(argv,*a,**kw)
        with patch.object(vi,'_run',side_effect=failing):
            with self.assertRaisesRegex(ValueError,'simulated'):
                vi.create_scenes(self.store,self.slug,{'plan':plan},H3C_FRAME_RULE)
        self.assertEqual(len(self.store.load(self.slug)['shots']),1)
        self.assertFalse(list(self.store.refs_dir(self.slug).glob('video-scenes-*')))
        self.assertFalse(list(self.store.project_dir(self.slug).glob('.video-import-*')))

    def test_no_audio_source_and_save_failure_cleanup(self):
        silent = self.source.with_name('silent.mp4')
        subprocess.run(['ffmpeg','-v','error','-y','-i',str(self.source),'-an','-t','2.125','-c:v','copy',str(silent)],check=True,capture_output=True)
        rel=str(silent.relative_to(self.root))
        plan=vi.plan_import(self.store,self.slug,{'path':rel,'mode':'fixed','maxSeconds':5},H3C_FRAME_RULE)
        with patch.object(self.store,'save',side_effect=OSError('save failed')):
            with self.assertRaisesRegex(OSError,'save failed'):
                vi.create_scenes(self.store,self.slug,{'plan':plan},H3C_FRAME_RULE)
        self.assertFalse(list(self.store.refs_dir(self.slug).glob('video-scenes-*')))
        result=vi.create_scenes(self.store,self.slug,{'plan':plan},H3C_FRAME_RULE)
        shot=result['board']['shots'][-1]
        self.assertEqual(shot['frames']-round(24*shot['trimOut']),plan['totalFrames'])
        path=self.root/shot['referenceVideos'][0]['path']
        self.assertFalse(vi.video_info(path)['hasAudio'])
        self.assertIn('<Video 1>',shot['prompt'])

    def test_append_preserves_edits_made_while_extracting(self):
        plan=self.plan('fixed')
        def progress(event):
            if event.get('message')=='Saving the new scenes…':
                board=self.store.load(self.slug)
                board['shots'][0]['prompt']='Updated replacement prompt for Edyta and Peter.'
                board['shots'].append(default_shot(board['defaults']))
                self.store.save(self.slug,board)
        result=vi.create_scenes(self.store,self.slug,{'plan':plan,'templateShotId':self.template['id'],'copyTemplatePrompt':True},H3C_FRAME_RULE,progress)
        self.assertEqual(len(result['board']['shots']),4)
        self.assertEqual(result['board']['shots'][-1]['prompt'],'Updated replacement prompt for Edyta and Peter.')

    def test_changed_source_busy_and_invalid_plan_are_rejected(self):
        plan = self.plan('fixed')
        with self.assertRaisesRegex(RuntimeError,'active render'):
            vi.create_scenes(self.store,self.slug,{'plan':plan},H3C_FRAME_RULE,is_busy=lambda:True)
        invalid = copy.deepcopy(plan)
        invalid['segments'][0]['startFrame']=1
        with self.assertRaisesRegex(ValueError,'boundaries'):
            vi.create_scenes(self.store,self.slug,{'plan':invalid},H3C_FRAME_RULE)
        self.source.touch()
        with self.assertRaisesRegex(ValueError,'changed'):
            vi.create_scenes(self.store,self.slug,{'plan':plan},H3C_FRAME_RULE)
        with self.assertRaises(ValueError):
            vi.source_file(self.store,self.slug,'../outside.mp4')

    def test_api_routes_stream_preview_and_reject_other_engines(self):
        handler = object.__new__(Handler)
        handler.ctx = SimpleNamespace(store=self.store,backend=SimpleNamespace(capability=lambda _:SimpleNamespace(available=True,frame_rule=H3C_FRAME_RULE)),
                                      orch=SimpleNamespace(busy=False,stills_busy=False))
        handler._read_json = lambda:{'path':self.rel,'mode':'fixed','maxSeconds':5}
        events=[]
        handler._send_events=lambda run:run(events.append)
        plan=handler._api_post(f'/api/boards/{self.slug}/video-scenes/preview')
        self.assertEqual(len(plan['segments']),2)
        self.assertTrue(events)
        board=self.store.load(self.slug)
        board['defaults']['model']='wan-i2v'
        self.store.save(self.slug,board)
        with self.assertRaisesRegex(ValueError,'MiniMax H3'):
            handler._api_post(f'/api/boards/{self.slug}/video-scenes/preview')


class RangePlanning(unittest.TestCase):
    def test_long_takes_and_dense_cuts_cover_every_frame(self):
        for total,cuts,maximum in [(4272,[],192),(120,[1,5,20,60,70,100],120),(241,[],120)]:
            ranges=vi.split_ranges(total,cuts,maximum)
            self.assertEqual(ranges[0][0],0)
            self.assertEqual(ranges[-1][1],total)
            self.assertEqual(sum(end-start for start,end in ranges),total)
            self.assertTrue(all(end-start<=maximum for start,end in ranges))
            self.assertTrue(all(a[1]==b[0] for a,b in zip(ranges,ranges[1:])))


if __name__=='__main__':
    unittest.main()
