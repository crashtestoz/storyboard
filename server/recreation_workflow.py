"""Prepare a resumable reference recreation with one source-clock soundtrack."""
from __future__ import annotations

import copy
import json
import math
import re
import shutil
import subprocess
import time
import uuid
from pathlib import Path

from .video_recreation import enabled, repair_imported_timing
from .cast_appearance import selected_parts


def source_timeline(board):
    if not enabled(board):
        raise ValueError('Enable Video recreation for this project first')
    shots=board.get('shots') or []
    if not shots:
        raise ValueError('Import scenes from a video first')
    cursor=0;path=None;rows=[]
    for number,shot in enumerate(shots,1):
        source=shot.get('sourceVideo') or {}
        start,end=source.get('startFrame'),source.get('endFrame')
        if (type(start) is not int or type(end) is not int or source.get('fps')!=24
                or start!=cursor or end<=start or not source.get('path')):
            raise ValueError(f'Scene {number}: source ranges must cover the original 24 fps timeline in order, without gaps or overlaps')
        if path is not None and path!=source['path']:
            raise ValueError('Continuous source soundtrack requires scenes imported from the same original video')
        path=source['path'];cursor=end
        rows.append({'number':number,'id':shot['id'],'startFrame':start,'endFrame':end,
                     'frames':end-start,'replaceCast':bool(shot.get('characterIds')) and bool(selected_parts(shot))})
    return {'source':path,'frames':cursor,'seconds':cursor/24,'scenes':rows,
            'replacementScenes':sum(r['replaceCast'] for r in rows),
            'sourceScenes':sum(not r['replaceCast'] for r in rows)}


def plan(board):
    reviewed=copy.deepcopy(board)
    repaired=sum(repair_imported_timing(s) for s in reviewed.get('shots',[]))
    result=source_timeline(reviewed)
    replacements=[s for s,r in zip(reviewed['shots'],result['scenes']) if r['replaceCast']]
    ready=lambda shot: bool(shot.get('recreationMask')) and (
        len(shot.get('characterIds') or [])<2 or all(identity in (shot['recreationMask'].get('identities') or {}) for identity in shot['characterIds']))
    result.update(timingRepairs=repaired,
                  maskScenes=sum(ready(s) for s in replacements),maskReady=bool(replacements) and all(ready(s) for s in replacements),
                  doneScenes=sum(s.get('status')=='done' for s in reviewed.get('shots',[])),
                  notes=['One original soundtrack spans the entire cut; generated scene audio is muted.',
                         'Source ranges and padding trims keep every cut on the original 24 fps clock.',
                         'Cast-free cutaways keep their original footage.',
                         'Akatz changes appearance generatively. Review both identities, profiles and singing; exact lip movement is not guaranteed.'])
    return result


def prepare(store,slug,adapter='akatz',steps=8,protect_source=False):
    if adapter not in ('akatz','head-swap') or steps not in (8,16):
        raise ValueError('Choose Akatz or Head Swap at 8 or 16 steps')
    from .store import render_fingerprint
    board=store.load(slug);timeline=source_timeline(board)
    root=store.data_dir.resolve();source=(root/timeline['source']).resolve()
    if not source.is_relative_to(store.project_dir(slug).resolve()) or not source.is_file():
        raise ValueError('Original source video is missing from this project')
    cast={c['id']:c for c in board.get('characters',[])}
    for number,shot in enumerate(board['shots'],1):
        if int(shot.get('frames') or 0)<timeline['scenes'][number-1]['frames']:
            raise ValueError(f'Scene {number} is shorter than its source range; re-import it before rendering')
        replace=timeline['scenes'][number-1]['replaceCast']
        if protect_source and replace:
            mask=shot.get('recreationMask') or {}
            if not mask or (len(shot['characterIds'])>1 and any(identity not in (mask.get('identities') or {}) for identity in shot['characterIds'])):
                raise ValueError(f'Scene {number}: prepare and review a head map for every visible Cast performer first')
            if set(selected_parts(shot)) & {'body','clothing','jewellery'}:
                raise ValueError(f'Scene {number}: source head protection keeps original body, clothing and jewellery; uncheck those Cast attributes first')
        for identity in (shot.get('characterIds') or []) if replace else []:
            character=cast.get(identity) or {};image=character.get('image') or {}
            filename=image.get('path') if isinstance(image,dict) else image
            if not filename or not (root/filename).resolve().is_relative_to(root) or not (root/filename).is_file():
                raise ValueError(f'Scene {number}: every selected Cast member needs an available portrait')
        if shot.get('locked'):
            raise ValueError(f'Scene {number} is locked. Unlock it before preparing a complete recreation')
    project=store.project_dir(slug).resolve()
    backup=project/'recreation-backups'/(time.strftime('%Y%m%dT%H%M%SZ',time.gmtime())+'-'+uuid.uuid4().hex[:8])
    backup.mkdir(parents=True)
    (backup/'storyboard.json').write_text(json.dumps(board,indent=2))
    for number in range(1,len(board['shots'])+1):
        folder=project/'shots'/f'{number:02}'
        for name in ('clip.mp4','clip-dubbed.mp4','run.log','shot.vpipeline'):
            file=folder/name
            if file.is_file():
                dest=backup/'shots'/f'{number:02}'/name;dest.parent.mkdir(parents=True,exist_ok=True);shutil.copy2(file,dest)
    audio=project/'refs'/'original-continuous-soundtrack.wav';audio.parent.mkdir(parents=True,exist_ok=True)
    temporary=audio.with_name('original-continuous-soundtrack.preparing.wav')
    try:
        subprocess.run(['ffmpeg','-v','error','-nostdin','-y','-i',str(source),'-map','0:a:0',
                        '-vn','-c:a','pcm_s24le','-ar','48000','-ac','2',str(temporary)],check=True,capture_output=True,timeout=120)
        temporary.replace(audio)
    except subprocess.CalledProcessError as exc:
        raise ValueError('The original video needs an audio track for continuous music: '+exc.stderr.decode(errors='replace')[-500:]) from exc
    finally:
        temporary.unlink(missing_ok=True)
    board.setdefault('defaults',{}).update(draft=False,sketch=False)
    for shot,row in zip(board['shots'],timeline['scenes']):
        repair_imported_timing(shot)
        shot.update(muteAudio=True,trimIn=0,trimOut=(shot['frames']-row['frames'])/24,
                    fadeInSeconds=0,fadeOutSeconds=0,crossfadeSeconds=0)
        if shot['trimOut']<0:
            raise ValueError(f'Scene {row["number"]} is shorter than its source range; re-import it before rendering')
        # A current adapter take can be reused, including a successful 16-step
        # take when preparing an eight-step review batch.
        reuse=(shot.get('status')=='done' and shot.get('recreationAdapter')==adapter
               and (shot.get('renderedWith') or {}).get('engine')=='vpipe'
               and bool(shot.get('recreationMasked'))==bool(protect_source)
               and bool(shot.get('recreationIndividual'))==bool(protect_source and len(shot.get('characterIds') or [])>1)
               and shot.get('renderFingerprint')==render_fingerprint(shot,board))
        shot['recreationAdapter']=adapter if row['replaceCast'] else 'source'
        shot['recreationMasked']=bool(protect_source and row['replaceCast'])
        shot['recreationIndividual']=bool(protect_source and row['replaceCast'] and len(shot.get('characterIds') or [])>1)
        if protect_source and len(shot.get('characterIds') or [])==1 and re.search(r'(?i)on.screen caption|original name graphic',shot.get('prompt') or ''):
            shot['recreationCaption']=cast[shot['characterIds'][0]].get('name','')
        if row['replaceCast'] and not reuse:
            shot.update(steps=steps,recreationStrength=1.0)
    rel=str(audio.relative_to(root))
    board['soundtrack']={**(board.get('soundtrack') or {}),'enabled':True,'source':'upload','duck':False,'noMusicInShots':False}
    board.setdefault('assembly',{}).update(backgroundAudio={'path':rel,'url':'/media/'+rel,'label':'Original continuous source soundtrack'},
                                         backgroundVolume=1.0,sourceAudioExact=True,lockSourceTiming=True)
    board['recreationWorkflow']={'adapter':adapter,'steps':steps,'source':timeline['source'],'protectSource':bool(protect_source),
        'frames':timeline['frames'],'preparedAt':time.time(),'backup':str(backup.relative_to(root))}
    board['externalEditRevision']=uuid.uuid4().hex
    return {'board':store.save(slug,board),'plan':timeline,'backup':str(backup.relative_to(root))}
