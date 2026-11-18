"""Tracked head regions pooled onto H3's exact temporal/spatial row grid."""
from __future__ import annotations
import json
import math
import hashlib
from pathlib import Path


def overlap(a,b):
    area=max(0,min(a[2],b[2])-max(a[0],b[0]))*max(0,min(a[3],b[3])-max(a[1],b[1]))
    union=(a[2]-a[0])*(a[3]-a[1])+(b[2]-b[0])*(b[3]-b[1])-area
    return area/max(union,1)


def tracked_boxes(rows,names,threshold=.3):
    tracks=[]
    for number,faces in enumerate(rows):
        candidates=[]
        for index,face in enumerate(faces):
            for ti,track in enumerate(tracks):
                if number-track['last']>3:continue
                score=overlap(face['box'],track['faces'][track['last']]['box'])
                if score>.12:candidates.append((score,index,ti))
        used=set();claimed=set()
        for _,index,ti in sorted(candidates,reverse=True):
            if index in used or ti in claimed:continue
            tracks[ti]['faces'][number]=faces[index];tracks[ti]['last']=number
            used.add(index);claimed.add(ti)
        for index,face in enumerate(faces):
            if index not in used:tracks.append({'last':number,'faces':{number:face}})
    result={name:[None]*len(rows) for name in names};occupied=set()
    scored=[]
    for name in names:
        scores=[max(f.get('scores',{}).get(name,-1) for f in t['faces'].values()) for t in tracks]
        if scores:
            # A residual cut can change a close-up to a distant view inside
            # one imported scene. Do not discard the smaller valid face just
            # because another track in that scene had a much stronger score.
            scored.extend((score,name,index) for index,score in enumerate(scores) if score>=threshold)
    for _,name,index in sorted(scored,reverse=True):
        if index in occupied:continue
        positions=tracks[index]['faces']
        if any(result[name][number] is not None for number in positions):continue
        occupied.add(index)
        for number,face in positions.items():result[name][number]=face['box']
    for boxes in result.values():
        known=[i for i,box in enumerate(boxes) if box is not None]
        for left,right in zip(known,known[1:]):
            if right-left<=7:
                for i in range(left+1,right):
                    fraction=(i-left)/(right-left)
                    boxes[i]=[a+(b-a)*fraction for a,b in zip(boxes[left],boxes[right])]
        # Keep short detection gaps at the ends of a continuous shot covered.
        if known:
            for i in range(max(0,known[0]-3),known[0]):boxes[i]=boxes[known[0]]
            for i in range(known[-1]+1,min(len(boxes),known[-1]+4)):boxes[i]=boxes[known[-1]]
    return result


def head_rectangle(box,width,height):
    x0,y0,x1,y1=box;w=x1-x0;h=y1-y0
    # Keep the ellipse's geometry beyond the image edge. Clipping this box
    # first would shift its centre and leave a strip of the old hair above a
    # face that is partly cropped by the camera.
    return [math.floor(x0-.75*w),math.floor(y0-.9*h),
            math.ceil(x1+.75*w),math.ceil(y1+.15*h)]


def pool_rows(rectangles,width,height):
    if width%32 or height%32 or len(rectangles)%17!=5:
        raise ValueError('Mask canvas must be divisible by 32 and length must be 17n+5')
    gw,gh=width//32,height//32;out=bytearray();start=0;latent=0
    while start<len(rectangles):
        span=(1,4,4,4,4)[latent%5];mask=bytearray(gw*gh)
        if start+span>len(rectangles):raise ValueError('Mask does not cover complete H3 temporal spans')
        for row in rectangles[start:start+span]:
            for x0,y0,x1,y1 in row:
                if not all(math.isfinite(v) for v in (x0,y0,x1,y1)):raise ValueError('Non-finite head region')
                for y in range(max(0,math.floor(y0/32)),min(gh,math.ceil(y1/32))):
                    for x in range(max(0,math.floor(x0/32)),min(gw,math.ceil(x1/32))):mask[y*gw+x]=1
        out.extend(mask);start+=span;latent+=1
    return bytes(out)


def prepare_masks(board,data_dir,tracking,width=832,height=480,expansion=64,project_slug=None):
    root=Path(data_dir).resolve();cast={c['id']:c['name'] for c in board.get('characters',[])}
    prepared=[]
    for shot in board.get('shots',[]):
        if not shot.get('characterIds'):continue
        source=shot.get('sourceVideo') or {};start,end=source['startFrame'],source['endFrame']
        names=[cast[identity] for identity in shot['characterIds']]
        boxes=tracked_boxes(tracking[start:end],names)
        rectangles=[[head_rectangle(mapped[i],width,height) for mapped in boxes.values() if mapped[i] is not None] for i in range(end-start)]
        if not any(rectangles):
            prepared.append({'id':shot['id'],'available':False,'reason':'No mapped source head was detected; review this scene before masking'})
            continue
        rectangles.extend([rectangles[-1]]*(shot['frames']-len(rectangles)))
        def write_mask(key,regions):
            path=(root/(project_slug or Path(source['path']).parts[0])/'refs'/'recreation-masks'/f'{shot["id"]}-{key}-{width}x{height}.bin').resolve()
            if not path.is_relative_to(root):raise ValueError('Mask path is outside projects')
            expanded=[[[max(0,x0-expansion),max(0,y0-expansion),min(width,x1+expansion),min(height,y1+expansion)]
                        for x0,y0,x1,y1 in row] for row in regions]
            payload=pool_rows(expanded,width,height)
            path.parent.mkdir(parents=True,exist_ok=True);path.write_bytes(payload)
            path.with_suffix('.json').write_text(json.dumps({'width':width,'height':height,'frames':shot['frames'],
                'rectangles':regions,'generationExpansion':expansion},indent=2))
            return {'path':str(path.relative_to(root)),'width':width,'height':height,'frames':shot['frames'],
                    'sha256':hashlib.sha256(payload).hexdigest()}
        shot['recreationMask']=write_mask('all',rectangles)
        shot['recreationMask']['identities']={}
        for identity in shot['characterIds']:
            values=boxes[cast[identity]]
            regions=[[head_rectangle(box,width,height)] if box is not None else [] for box in values]
            regions.extend([regions[-1]]*(shot['frames']-len(regions)))
            if any(regions):shot['recreationMask']['identities'][identity]=write_mask(identity,regions)
        prepared.append({'id':shot['id'],'available':True,'mappedFrames':{name:sum(box is not None for box in row) for name,row in boxes.items()}})
    return prepared
