import sys
import unittest
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from server.recreation_masks import pool_rows,tracked_boxes


class MaskTests(unittest.TestCase):
    def test_pooling_unions_motion_over_exact_h3_frame_spans(self):
        frames=[[] for _ in range(56)]
        frames[1]=[[0,0,2,2]];frames[4]=[[40,40,42,42]];frames[55]=[[40,0,42,2]]
        mask=pool_rows(frames,64,64)
        self.assertEqual(len(mask),17*4)
        self.assertEqual(mask[:4],bytes([0,0,0,0]))
        self.assertEqual(mask[4:8],bytes([1,0,0,1]))
        self.assertEqual(mask[-4:],bytes([0,1,0,0]))
        self.assertEqual(set(mask),{0,1})

    def test_bad_geometry_and_incomplete_timelines_are_rejected(self):
        for frames,width in (([[]]*55,64),([[]]*56,63)):
            with self.assertRaises(ValueError):pool_rows(frames,width,64)

    def test_track_keeps_profile_frames_and_leaves_background_unchanged(self):
        lead={'box':[10,10,30,40],'scores':{'Peter':.7,'Edyta':.01}}
        profile={'box':[11,10,31,40],'scores':{'Peter':.15,'Edyta':.01}}
        extra={'box':[80,10,100,40],'scores':{'Peter':.05,'Edyta':.04}}
        result=tracked_boxes([[lead,extra],[profile,extra],[],[lead,extra]],['Peter'])
        self.assertEqual(result['Peter'][1],profile['box'])
        self.assertIsNotNone(result['Peter'][2])
        self.assertTrue(all(box[0]<40 for box in result['Peter']))

    def test_a_distant_view_after_an_internal_cut_does_not_lose_identity(self):
        close={'box':[10,10,90,90],'scores':{'Peter':.9}}
        distant={'box':[180,70,205,105],'scores':{'Peter':.35}}
        result=tracked_boxes([[close],[distant]],['Peter'])
        self.assertEqual(result['Peter'][1],distant['box'])


if __name__=='__main__':unittest.main()
