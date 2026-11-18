"""Real-video checks for imported timing and uninterrupted source music."""
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from server import assemble as assembly
from server.recreation_workflow import source_timeline,prepare
from server.video_recreation import repair_imported_timing
from server.store import Store
from server.backends.base import JobSpec,Backend
from server.backends.recreation_backend import run_source_copy,WithRecreationAdapters


class TimingTests(unittest.TestCase):
    def test_import_migration_is_narrow_and_idempotent(self):
        shot={'frames':56,'trimOut':31,'sourceVideo':{'importId':'old','startFrame':37,'endFrame':62,'referencePaddedToFrames':56}}
        self.assertTrue(repair_imported_timing(shot));self.assertEqual(shot['trimOut'],31/24)
        self.assertFalse(repair_imported_timing(shot))
        manual={'frames':56,'trimOut':.25,'sourceVideo':{'importId':'old','startFrame':37,'endFrame':62,'referencePaddedToFrames':56}}
        self.assertFalse(repair_imported_timing(manual));self.assertEqual(manual['trimOut'],.25)
        ordinary={'frames':56,'trimOut':1};self.assertFalse(repair_imported_timing(ordinary))

    def test_timeline_rejects_gaps_and_mixed_sources(self):
        board={'videoRecreation':True,'shots':[{'id':'a','sourceVideo':{'path':'x','fps':24,'startFrame':0,'endFrame':37}},
            {'id':'b','sourceVideo':{'path':'x','fps':24,'startFrame':37,'endFrame':62}}]}
        self.assertEqual(source_timeline(board)['frames'],62)
        board['shots'][1]['sourceVideo']['startFrame']=38
        with self.assertRaisesRegex(ValueError,'gaps'):source_timeline(board)
        board['shots'][1]['sourceVideo'].update(startFrame=37,path='y')
        with self.assertRaisesRegex(ValueError,'same original'):source_timeline(board)

    def test_locked_source_cut_refuses_partial_assembly(self):
        r=assembly.assemble([('missing',None)],Path('/unused'),160,96,options={'lockSourceTiming':True})
        self.assertFalse(r.ok);self.assertIn('all scenes',r.error)

    def test_disabling_video_recreation_removes_source_timing_constraints(self):
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp)
            options=assembly.board_options({'videoRecreation':False,'assembly':{'lockSourceTiming':True,'sourceAudioExact':True},'shots':[]},root,root)
            self.assertFalse(options.get('lockSourceTiming'));self.assertFalse(options.get('sourceAudioExact'))


@unittest.skipUnless(shutil.which('ffmpeg'),'needs ffmpeg')
class VideoTests(unittest.TestCase):
    def test_two_padded_shots_keep_exact_62_frame_timeline_and_original_audio(self):
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp);store=Store(root,root);slug='music';project=root/slug;(project/'refs').mkdir(parents=True)
            source=project/'refs/source.mp4'
            subprocess.run(['ffmpeg','-v','error','-y','-f','lavfi','-i','testsrc2=s=160x96:r=24:d=3',
                '-f','lavfi','-i','sine=f=440:r=48000:d=3','-c:v','libx264','-c:a','alac',str(source)],check=True)
            shots=[]
            for n,(start,end) in enumerate([(0,37),(37,62)],1):
                folder=project/'shots'/f'{n:02}';folder.mkdir(parents=True)
                spec=JobSpec(shot_id=str(n),expected_outputs=[folder/'clip.mp4',folder/'source-thumb.jpg'],
                             payload={'source':str(source),'frames':56,'_sourceCopy':True})
                result=run_source_copy(spec,lambda event:None,lambda:False)
                self.assertEqual(result.exit_code,0,result.error)
                check=WithRecreationAdapters(Backend(),None,{}).validate(spec,result)
                self.assertTrue(check.ok,check.reason)
                shots.append({'id':str(n),'frames':56,'trimOut':56-(end-start),'sourceVideo':{'path':f'{slug}/refs/source.mp4',
                    'fps':24,'startFrame':start,'endFrame':end,'importId':'old','referencePaddedToFrames':56},
                    'referenceVideos':[{'path':f'{slug}/refs/source.mp4'}],'characterIds':[]})
            board={'name':'Music','videoRecreation':True,'shots':shots,'defaults':{'resolution':'160x96'}}
            store.save(slug,board)
            prepared=prepare(store,slug)['board']
            self.assertEqual(prepared['shots'][0]['trimOut'],19/24)
            self.assertTrue(all(s['muteAudio'] for s in prepared['shots']))
            options=assembly.board_options(prepared,project,root)
            r=assembly.assemble(assembly.board_parts(prepared,project),project/'final.mp4',160,96,options=options)
            self.assertTrue(r.ok,r.error or r.log)
            data=json.loads(subprocess.check_output(['ffprobe','-v','error','-count_frames','-select_streams','v:0','-show_entries',
                'stream=nb_read_frames,duration','-of','json',str(r.path)]))['streams'][0]
            self.assertEqual(int(data['nb_read_frames']),62)
            self.assertAlmostEqual(float(data['duration']),62/24,places=5)
            # A single original tone must be audible through the exact cut,
            # including the beginning (no added global fade) and scene seam.
            measured=[]
            for at in (.01,37/24-.05,37/24+.01,2.45):
                levels=subprocess.run(['ffmpeg','-v','info','-ss',str(at),'-i',str(r.path),'-t','0.04','-vn',
                    '-af','volumedetect','-f','null','-'],capture_output=True,text=True).stderr
                mean=float(levels.split('mean_volume: ')[1].split(' dB')[0])
                self.assertGreater(mean,-25,levels)
                measured.append(mean)
            self.assertLess(max(measured)-min(measured),1)


if __name__=='__main__':unittest.main()
