"""Adapter routing and generated guide checks, without model inference."""
import json,shutil,subprocess,sys,tempfile,unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock,patch
sys.path.insert(0,str(Path(__file__).resolve().parent.parent))
from server.backends.recreation_backend import WithRecreationAdapters,prepare_guide
from server.backends.base import ShotPaths,RunResult,ProgressEvent

class AdapterRouting(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory();self.addCleanup(tmp.cleanup);self.root=Path(tmp.name)
        self.adapter=self.root/'adapter.safetensors';self.adapter.write_bytes(b'adapter')
        self.source=self.root/'source.mp4';self.source.write_bytes(b'video')
        self.paths=ShotPaths(workspace=self.root,abs_dir=self.root,rel_dir='test',data_dir=self.root)
        self.shot={'id':'s','characterIds':['p'],'recreationAdapter':'akatz','referenceVideos':[{'path':'source.mp4'}]}
        self.board={'videoRecreation':True,'defaults':{'model':'ref2va'},'characters':[{'id':'p','image':{'path':'portrait.jpg'}}]}
        self.inner=Mock(id='h3c',label='h3c');self.video=Mock(binary=self.adapter)
        self.video._h3_turbo.return_value={'lora':'turbo','scale':1,'steps':8,'videoShift':6}
        self.video.prepare.side_effect=self.spec
        self.router=WithRecreationAdapters(self.inner,self.video,{'akatz':str(self.adapter),'head-swap':str(self.adapter)})
    def spec(self,*args):
        j={'stages':[{'type':'minimax-h3-model-config','config':{}},
                     {'type':'generate-video','config':{'width':160,'height':96,'frames':56,'steps':8}},
                     {'type':'video-ref-encoder','config':{'references':['portrait.jpg',str(self.source)]}},
                     {'type':'text-prompt','config':{'text':'Replace the driver with Peter.'}}]}
        p=self.root/'test.vpipeline';p.write_text(json.dumps(j))
        return SimpleNamespace(payload={'spec_path':str(p)},summary='Test')
    def test_akatz_uses_vpipe_and_two_independent_loras(self):
        spec=self.router.prepare(self.shot,self.board,self.paths);j=json.loads(Path(spec.payload['spec_path']).read_text())
        cfg=j['stages'][0]['config'];self.assertEqual(cfg['lora'],'turbo');self.assertEqual(cfg['lora2'],str(self.adapter));self.assertEqual(cfg['lora2_scale'],1)
        self.assertTrue(spec.payload['_recreationRoute']);self.assertEqual(spec.payload['engine'],'vpipe')
        self.inner.prepare.assert_not_called();self.router.run(spec,None,None);self.video.run.assert_called_once()
        self.router.validate(spec,None);self.video.validate.assert_called_once()
    def test_project_ltx_selection_uses_vpipe_on_h3c(self):
        self.board.update(videoRecreation=False, defaults={"model": "ltx-2.5"})
        spec = self.router.prepare(self.shot, self.board, self.paths)
        self.assertEqual(spec.payload["engine"], "vpipe")
        self.router.run(spec, None, None)
        self.router.validate(spec, None)
        self.video.run.assert_called_once()
        self.video.validate.assert_called_once()
        self.inner.prepare.assert_not_called()

    def test_head_swap_wires_aligned_guide_and_trigger(self):
        self.shot['recreationAdapter']='head-swap'
        with patch('server.backends.recreation_backend.prepare_guide') as guide:
            spec=self.router.prepare(self.shot,self.board,self.paths)
        guide.assert_called_once();j=json.loads(Path(spec.payload['spec_path']).read_text())
        self.assertEqual(j['stages'][2]['config']['aligned_guide_index'],1)
        self.assertTrue(j['stages'][3]['config']['text'].startswith('head_swap:'))
    def test_regular_and_disabled_projects_keep_existing_backend(self):
        self.board['videoRecreation']=False
        self.router.prepare(self.shot,self.board,self.paths);self.inner.prepare.assert_called_once();self.video.prepare.assert_not_called()
    def test_invalid_or_missing_adapters_fail_before_rendering(self):
        self.shot['recreationAdapter']='invented'
        with self.assertRaisesRegex(ValueError,'Unknown'):self.router.prepare(self.shot,self.board,self.paths)
        self.shot['recreationAdapter']='akatz';self.shot['recreationStrength']=float('nan')
        with self.assertRaisesRegex(ValueError,'strength'):self.router.prepare(self.shot,self.board,self.paths)
    def test_identity_selection_and_portrait_are_required(self):
        self.shot['castIdentityParts']=[]
        with self.assertRaisesRegex(ValueError,'appearance attributes'):self.router.prepare(self.shot,self.board,self.paths)
        self.shot['castIdentityParts']=['face'];self.board['characters']=[]
        with self.assertRaisesRegex(ValueError,'portrait'):self.router.prepare(self.shot,self.board,self.paths)
    def test_individual_cast_passes_read_the_protected_preceding_result(self):
        self.router.masked_turbo=self.adapter;self.router.tools_python=self.adapter
        maskfile=self.root/'head.bin';maskfile.write_bytes(bytes([1])*255)
        maskfile.with_suffix('.json').write_text('{}')
        mask={'path':'head.bin','width':160,'height':96,'frames':56}
        self.shot.update(characterIds=['p','e'],recreationMasked=True,recreationIndividual=True,
                         castIdentityParts=['face','hair','head'],recreationMask={**mask,'identities':{'p':mask,'e':mask}})
        self.board['characters'][0]['name']='Peter'
        self.board['characters'].append({'id':'e','name':'Edyta','image':{'path':'edyta.jpg'}})
        prepared=[]
        def prepare(shot,board,paths):
            prepared.append((list(shot['characterIds']),shot['referenceVideos'][0]['path']))
            spec=self.spec();spec.expected_outputs=[self.root/'clip.mp4'];spec.frames_dir=None
            spec.payload['identity']=shot['characterIds'][0]
            return spec
        def run(spec,*args):
            if spec.payload['identity']=='e':
                self.assertEqual((self.root/'identity-pass-1.mp4').read_bytes(),b'p'*2048)
            (self.root/'clip.mp4').write_bytes(spec.payload['identity'].encode()*2048)
            args[0](ProgressEvent(phase='Denoise',percent=50))
            args[0](ProgressEvent(phase='Done',percent=100))
            return RunResult(exit_code=0,started_at=1,ended_at=2)
        self.video.prepare.side_effect=prepare;self.video.run.side_effect=run
        events=[]
        with patch('server.backends.recreation_backend.prepare_guide'),patch('server.backends.recreation_backend.protect_source') as protect:
            spec=self.router.prepare(self.shot,self.board,self.paths)
            result=self.router.run(spec,events.append,lambda:False)
        self.assertEqual(result.exit_code,0);self.assertEqual(protect.call_count,2)
        self.assertEqual(prepared,[(['p'],'source.mp4'),(['e'],'identity-pass-1.mp4')])
        self.assertEqual(self.shot['characterIds'],['p','e'])
        self.assertEqual([e.percent for e in events],[25,50,50,75,100])
        self.assertIn(':identities-2',spec.payload['timingModel'])
    @unittest.skipUnless(shutil.which('ffmpeg'),'requires ffmpeg')
    def test_real_guide_has_requested_geometry_and_frames(self):
        subprocess.run(['ffmpeg','-v','error','-f','lavfi','-i','color=blue:s=160x96:r=24:d=1','-y',str(self.source)],check=True)
        output=self.root/'guide.mp4';prepare_guide(self.source,output,192,128,56)
        j=json.loads(subprocess.check_output(['ffprobe','-v','error','-count_frames','-select_streams','v:0','-show_entries','stream=width,height,nb_read_frames','-of','json',str(output)]))['streams'][0]
        self.assertEqual((j['width'],j['height'],int(j['nb_read_frames'])),(192,128,56))

if __name__=='__main__':unittest.main()
