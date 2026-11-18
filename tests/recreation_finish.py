"""Exercise decoded source protection, including heads cropped by the frame edge."""
import importlib.util
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest


@unittest.skipUnless(shutil.which('ffmpeg') and importlib.util.find_spec('cv2'), 'requires ffmpeg and OpenCV')
class SourceProtection(unittest.TestCase):
    def test_cropped_head_is_edited_and_background_stays_source(self):
        import cv2
        import numpy as np
        with tempfile.TemporaryDirectory() as folder:
            root=Path(folder)
            for name,color in [('source','red'),('candidate','blue')]:
                subprocess.run(['ffmpeg','-v','error','-y','-f','lavfi','-i',f'color={color}:s=64x64:r=24',
                                '-frames:v','4',str(root/f'{name}.mp4')],check=True)
            regions=root/'regions.json'
            regions.write_text(json.dumps({'width':64,'height':64,'frames':4,'rectangles':[[[-10,-10,30,35]]]*4}))
            request=root/'request.json'
            request.write_text(json.dumps({'source':str(root/'source.mp4'),'candidate':str(root/'candidate.mp4'),
                                          'maskRegions':str(regions),'output':str(root/'result.mp4')}))
            script=Path(__file__).resolve().parents[1]/'server/tools/recreation_finish.py'
            subprocess.run([sys.executable,str(script),str(request)],check=True,capture_output=True)
            output=cv2.VideoCapture(str(root/'result.mp4'))
            self.assertEqual(int(output.get(cv2.CAP_PROP_FRAME_COUNT)),4)
            ok,frame=output.read();output.release();self.assertTrue(ok)
            # Negative head bounds must retain their geometry at the top edge.
            self.assertGreater(int(frame[0,10,0]),190)
            self.assertLess(int(frame[0,10,2]),50)
            self.assertTrue(np.allclose(frame[55,55],[0,0,253],atol=8))


if __name__=='__main__':unittest.main()
