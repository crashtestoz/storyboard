"""Track identity across classifier flips; never assign excluded cutaways."""
import sys
import importlib.util
import unittest
from pathlib import Path
from types import SimpleNamespace
import numpy as np
module_spec=importlib.util.spec_from_file_location('source_performer_tracking',Path(__file__).resolve().parents[1]/'server/tools/recreation_tracking.py')
tracking=importlib.util.module_from_spec(module_spec)
module_spec.loader.exec_module(tracking)
assign_tracks=tracking.assign_tracks


def face(box,vector,gender='female'):
    v=np.array(vector,dtype=float);v/=np.linalg.norm(v)
    return SimpleNamespace(bounding_box=np.array(box,dtype=float),embedding_norm=v,gender=gender)


class TrackingTests(unittest.TestCase):
    def test_source_identity_survives_gender_flip_and_profile_score_drop(self):
        ref=face([0,0,20,30],[1,0,0])
        frames=[[face([20+n,10,40+n,40],v,g)] for n,(v,g) in enumerate([
            ([1,0,0],'female'),([.6,.8,0],'male'),([.2,.98,0],'female'),([1,0,0],'female')])]
        assigned=assign_tracks(frames,[{'name':'Edyta','references':[ref]}])
        self.assertTrue(all('Edyta' in row for row in assigned))

    def test_background_performer_is_not_replaced_and_cutaway_range_is_excluded(self):
        ref=face([0,0,20,30],[1,0,0])
        lead=face([20,10,40,40],[1,0,0]);extra=face([80,10,100,40],[0,1,0])
        assigned=assign_tracks([[lead,extra],[lead,extra]],
            [{'name':'Peter','references':[ref],'ranges':[[0,1]]}])
        self.assertIs(assigned[0]['Peter'],lead);self.assertEqual(assigned[1],{})

    def test_cut_prevents_track_from_continuing_into_a_different_person(self):
        first=face([20,10,40,40],[1,0,0]);second=face([20,10,40,40],[.15,.98,0])
        ref=face([0,0,20,30],[1,0,0])
        result=assign_tracks([[first],[second]],[{'name':'Peter','references':[ref]}],cuts=[1])
        self.assertIn('Peter',result[0]);self.assertEqual(result[1],{})


if __name__=='__main__':unittest.main()
