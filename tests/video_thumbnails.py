"""Real video poster extraction, caching and thumbnail API path checks."""
import json
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import urlencode
sys.path.insert(0,str(Path(__file__).resolve().parent.parent))
from server.video_thumbnails import thumbnail
from server.app import Handler
from server.store import Store


@unittest.skipUnless(shutil.which('ffmpeg') and shutil.which('ffprobe'),'requires FFmpeg')
class VideoThumbnails(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name)
        self.store=Store(self.root)
        self.slug, _=self.store.create('Video posters')
        self.clip=self.store.refs_dir(self.slug)/'clip.mp4'
        subprocess.run(['ffmpeg','-v','error','-y','-f','lavfi','-i','color=black:s=320x180:r=24:d=0.5',
                        '-f','lavfi','-i','color=red:s=320x180:r=24:d=1.5','-filter_complex',
                        '[0:v][1:v]concat=n=2:v=1:a=0','-c:v','libx264',str(self.clip)],check=True,capture_output=True)

    def test_poster_avoids_black_intro_and_reuses_cache(self):
        cache=self.root/'cache'
        poster=thumbnail(self.clip,cache)
        self.assertTrue(poster.is_file())
        probe=subprocess.run(['ffprobe','-v','error','-show_entries','stream=width,height','-of','json',str(poster)],capture_output=True,text=True,check=True)
        stream=json.loads(probe.stdout)['streams'][0]
        self.assertLessEqual(stream['width'],480)
        self.assertLessEqual(stream['height'],320)
        stats=subprocess.run(['ffmpeg','-v','error','-i',str(poster),'-vf','signalstats,metadata=print:file=-','-f','null','-'],capture_output=True,text=True,check=True)
        self.assertGreater(float(re.search(r'lavfi.signalstats.YAVG=([0-9.]+)',stats.stdout)[1]),30)
        with patch('server.video_thumbnails.subprocess.run',side_effect=AssertionError('cache miss')):
            self.assertEqual(thumbnail(self.clip,cache),poster)
        self.clip.touch()
        self.assertNotEqual(thumbnail(self.clip,cache),poster)

    def test_library_supplies_versioned_thumbnail_url_and_endpoint_serves_jpeg(self):
        item=self.store.library(kind='video')[0]
        self.assertIn('/api/video-thumbnail?',item['thumbnailUrl'])
        self.assertIn('v=',item['thumbnailUrl'])
        handler=object.__new__(Handler)
        handler.ctx=SimpleNamespace(store=self.store,data_dir=self.root)
        handler.path=item['thumbnailUrl']
        handler._send_file=lambda path,cache=False:(path,cache)
        handler._err=lambda status,message:(status,message)
        path,cached=handler._api_get('/api/video-thumbnail')
        self.assertTrue(path.is_file())
        self.assertEqual(path.suffix,'.jpg')
        self.assertTrue(cached)
        handler.path='/api/video-thumbnail?'+urlencode({'path':'../../outside.mp4'})
        self.assertEqual(handler._api_get('/api/video-thumbnail')[0],404)
        image=self.store.refs_dir(self.slug)/'portrait.png'
        image.write_bytes(b'not a video')
        handler.path='/api/video-thumbnail?'+urlencode({'path':str(image.relative_to(self.root))})
        with self.assertRaisesRegex(ValueError,'supported video'):
            handler._api_get('/api/video-thumbnail')


if __name__=='__main__':
    unittest.main()
