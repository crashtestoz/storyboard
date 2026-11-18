"""Assign detected source-face tracks to explicitly mapped performers."""
import numpy as np


def intersection(a,b):
    left=np.maximum(a[:2],b[:2]);right=np.minimum(a[2:],b[2:]);size=np.maximum(0,right-left)
    area=float(np.prod(size));return area/max(float(np.prod(a[2:]-a[:2])+np.prod(b[2:]-b[:2])-area),1)


def assign_tracks(frames,mappings,threshold=.3, cuts=()):
    tracks=[]
    cuts=set(cuts)
    segment=0
    for number,faces in enumerate(frames):
        if number in cuts:segment+=1
        available=[i for i,t in enumerate(tracks) if t['segment']==segment and number-t['last']<=3]
        candidates=[]
        for index,face in enumerate(faces):
            for ti in available:
                prior=tracks[ti]['faces'][tracks[ti]['last']]
                # Gender classifications flip frequently on small profile faces.
                # Track geometry and embeddings, then use the explicitly selected
                # source performer references to name the complete track.
                overlap=intersection(face.bounding_box,prior.bounding_box)
                same=float(np.dot(face.embedding_norm,prior.embedding_norm))
                if overlap>.12 and same>.08:candidates.append((.7*overlap+.3*same,index,ti))
        used_faces=set();used_tracks=set()
        for _,index,ti in sorted(candidates,reverse=True):
            if index in used_faces or ti in used_tracks:continue
            tracks[ti]['faces'][number]=faces[index];tracks[ti]['last']=number
            used_faces.add(index);used_tracks.add(ti)
        for index,face in enumerate(faces):
            if index not in used_faces:tracks.append({'faces':{number:face},'last':number,'segment':segment})
    selected=[{} for _ in frames];occupied={}
    for mapping in mappings:
        name=mapping['name']
        scored=[]
        for index,track in enumerate(tracks):
            score=max(float(np.dot(f.embedding_norm,r.embedding_norm)) for f in track['faces'].values() for r in mapping['references'])
            scored.append((score,index))
        if not scored:continue
        best={}
        for score,index in scored:best[tracks[index]['segment']]=max(best.get(tracks[index]['segment'],-1),score)
        claimed=set()
        for score,index in sorted(scored,reverse=True):
            if score<max(threshold,best[tracks[index]['segment']]-.22):continue
            positions=set(tracks[index]['faces'])
            if claimed & positions or index in occupied:continue
            claimed.update(positions);occupied[index]=name
            for number,face in tracks[index]['faces'].items():
                ranges=mapping.get('ranges')
                if ranges is None or any(start<=number<end for start,end in ranges):selected[number][name]=face
    return selected
