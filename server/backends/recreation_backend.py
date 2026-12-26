"""Opt-in H3 replacement adapters routed through vpipe, leaving other jobs alone."""
from __future__ import annotations
import json
import math
import subprocess
import time
import shutil
import copy
import re
from dataclasses import replace
from pathlib import Path
from .base import Backend, JobSpec, RunResult, ProgressEvent, Check, ShotPaths
from .vpipe_backend import _effective_video_model
from ..video_recreation import enabled
from ..cast_appearance import selected_parts

LABELS = {'head-swap':'H3 Head Swap', 'akatz':'Akatz Character Swap V1.5', 'source':'Keep original reference (no Cast replacement)'}


class WithRecreationAdapters(Backend):
    def __init__(self, inner, vpipe, adapters, masked_turbo='', tools_python=''):
        self.inner, self.vpipe = inner, vpipe
        self.adapters = adapters if isinstance(adapters, dict) else {}
        self.masked_turbo = Path(masked_turbo) if masked_turbo else None
        self.tools_python = Path(tools_python) if tools_python else None
        self.id, self.label = inner.id, inner.label

    def __getattr__(self, name):
        return getattr(self.inner, name)

    def health(self):
        return self.inner.health()

    def capabilities(self):
        models = self.inner.capabilities()
        if self.inner.id == "h3c":
            models.append(self.vpipe.capability("ltx-2.5"))
        return models

    def recreation_adapters(self):
        return [{'id':key,'label':label,'available':key == 'source' or (Path(self.adapters.get(key,'')).is_file() and self.vpipe.binary.is_file())}
                for key,label in LABELS.items()]

    def source_protection_available(self):
        return bool(self.masked_turbo and self.masked_turbo.is_file() and self.tools_python and self.tools_python.is_file()
                    and self.vpipe.binary.is_file())

    def prepare(self, shot, project, paths):
        model, _ = _effective_video_model(shot, project)
        if self.inner.id == "h3c" and model == "ltx-2.5":
            spec = self.vpipe.prepare(shot, project, paths)
            spec.payload["engine"] = "vpipe"
            return spec
        choice = shot.get('recreationAdapter') if enabled(project) else ''
        if not choice or model != 'ref2va':
            return self.inner.prepare(shot,project,paths)
        if choice not in LABELS:
            raise ValueError('Unknown video replacement adapter')
        if shot.get('recreationMasked') and set(selected_parts(shot)) & {'body','clothing','jewellery'}:
            raise ValueError('Tracked head protection keeps the source body, clothing and jewellery; uncheck those Cast attributes before enabling it')
        if shot.get('recreationMasked') and (shot.get('recreationMask') or {}).get('noVisibleHead'):
            source_shot={**shot,'characterIds':[],'recreationAdapter':'source','recreationMasked':False}
            copied=self.prepare(source_shot,project,paths)
            copied.summary='Original source · selected Cast head is outside the frame'
            return copied
        if shot.get('recreationMasked') and shot.get('recreationIndividual') and len(shot.get('characterIds') or [])>1:
            masks=(shot.get('recreationMask') or {}).get('identities') or {}
            if any(identity not in masks for identity in shot['characterIds']):
                raise ValueError('Every selected Cast member needs a tracked head mask for individual replacement passes')
            project=copy.deepcopy(project)
            project.update(styleRefs=[],sceneDescription='',renderStyle='',soundscape='',soundscapeInShots=False)
            project.pop('shots',None);project.pop('finalVideo',None)
            targets=[]
            for identity in shot['characterIds']:
                if masks[identity].get('noVisibleHead'):continue
                target=copy.deepcopy(shot)
                target.update(characterIds=[identity],referenceImages=[],startRef=None,endRef=None,
                              recreationMask=masks[identity],recreationIndividual=False)
                name=next(c.get('name','Cast') for c in project.get('characters',[]) if c.get('id')==identity)
                paragraphs=[p for p in re.split(r'\n\s*\n',shot.get('prompt') or '')
                            if not re.match(r'(?i)\s*(clothing|appearance|cast|on.screen caption)',p)]
                target['prompt']=(f'Replace ONLY the head in the tracked editable region with {name} from <Picture 1>. '
                    'The portrait defines face, head shape and hair identity only. Every other performer stays as in the input video. '
                    'Preserve the source clothing, hats, eyewear, accessories, body, hands, camera and setting. Copy this performer\'s own head pose, gaze, '
                    'expression and mouth movement at the original times. A listening or closed mouth stays that way even when '
                    'the song has vocals. A back-of-head view remains turned away.\n\n'+'\n\n'.join(paragraphs))
                targets.append(target)
            if not targets:
                return self.prepare({**shot,'characterIds':[],'recreationAdapter':'source','recreationMasked':False},project,paths)
            first=self.prepare(targets[0],project,paths)
            first.payload.update(_remainingIdentityPasses=targets[1:],_recreationProject=project,
                _recreationPaths={key:str(getattr(paths,key)) for key in ('workspace','abs_dir','rel_dir','data_dir')},
                identityPasses=len(targets))
            first.summary+=f' · {len(targets)} individual Cast passes'
            first.payload['timingModel']=f"{first.payload.get('timingModel') or first.payload.get('model','ref2va')}:identities-{len(targets)}"
            return first
        if choice == 'source':
            if shot.get('characterIds') and selected_parts(shot):
                raise ValueError('Keep original reference is for scenes without replacement Cast; clear Cast or choose a replacement adapter')
            videos = shot.get('referenceVideos') or []
            if len(videos) != 1:
                raise ValueError('Keep original reference needs exactly one source clip')
            item = videos[0]
            source = (paths.data_dir / (item.get('path', '') if isinstance(item, dict) else item)).resolve()
            if not source.is_relative_to(paths.data_dir.resolve()) or not source.is_file():
                raise ValueError('Source clip is missing or outside the projects folder')
            paths.abs_dir.mkdir(parents=True, exist_ok=True)
            frames = int(shot.get('frames') or (project.get('defaults') or {}).get('frames', 124))
            from ..assemble import frame_size
            width,height=frame_size((project.get('defaults') or {}).get('resolution') or shot.get('resolution'))
            return JobSpec(shot_id=shot['id'], expected_outputs=[paths.abs_dir/'clip.mp4'],
                           payload={'_sourceCopy': True, 'source': str(source), 'frames': frames, 'engine': 'source-copy',
                                    'width':width,'height':height,
                                    'thumbnail_path':str(paths.abs_dir/'source-thumb.jpg'),
                                    'recreationAdapter': 'source'}, summary='Original reference · exact source performance · no Cast replacement')
        adapter = Path(self.adapters.get(choice,''))
        if not adapter.is_file():
            raise ValueError(f'{LABELS[choice]} is not installed; configure h3RecreationAdapters in server-config.json')
        try:
            strength = float(shot.get('recreationStrength',1.0))
        except (TypeError, ValueError):
            raise ValueError('Replacement adapter strength must be a number') from None
        if not math.isfinite(strength) or not 0 < strength <= 2:
            raise ValueError('Replacement adapter strength must be greater than zero and at most 2')
        videos = shot.get('referenceVideos') or []
        if shot.get('recreationMasked') and len(videos)!=1:
            raise ValueError('Tracked source preservation needs exactly one source video')
        if not videos or (choice == 'head-swap' and len(videos) != 1):
            raise ValueError('Head Swap needs one source video; character replacement needs a source video')
        if not shot.get('characterIds'):
            raise ValueError('Select the replacement Cast for this scene')
        if not selected_parts(shot):
            raise ValueError('Check the Cast appearance attributes to replace before using an adapter')
        if not any(c.get('image') and c.get('id') in shot['characterIds'] for c in project.get('characters', [])):
            raise ValueError('The selected Cast needs a portrait for character replacement')
        if shot.get('recreationMasked') and len(shot['characterIds'])==1:
            specific=(shot.get('recreationMask') or {}).get('identities',{}).get(shot['characterIds'][0])
            if specific:
                shot={**shot,'recreationMask':specific}
                if specific.get('noVisibleHead'):
                    return self.prepare({**shot,'characterIds':[],'recreationAdapter':'source','recreationMasked':False},project,paths)
            if shot.get('recreationCaption'):
                shot={**shot,'prompt':'\n\n'.join(p for p in re.split(r'\n\s*\n',shot.get('prompt') or '')
                                                if not re.match(r'(?i)\s*on.screen caption',p))}
        spec = self.vpipe.prepare(shot,project,paths)
        filename = Path(spec.payload['spec_path'])
        pipeline = json.loads(filename.read_text())
        stages = {s['type']:s for s in pipeline['stages']}
        cfg = stages['minimax-h3-model-config']['config']
        ref = stages['video-ref-encoder']['config']
        generation = stages['generate-video']['config']
        # Match the validated eight-step recipe without forcing draft geometry.
        turbo = self.vpipe._h3_turbo('ref2va')
        if generation['steps'] == 8 and turbo and turbo['steps'] == 8:
            cfg.update(lora=turbo['lora'],lora_scale=turbo['scale'],video_shift=turbo['videoShift'])
        slot = 'lora2' if cfg.get('lora') else 'lora'
        cfg[slot], cfg[slot+'_scale'] = str(adapter), strength
        cfg['condition_timestep'] = .999
        ref.update(reference_image_short_edge=768,reference_video_short_edge=0)
        if choice == 'head-swap':
            src = videos[0].get('path') if isinstance(videos[0],dict) else videos[0]
            src = (paths.data_dir / src).resolve()
            root = paths.data_dir.resolve()
            if not src.is_relative_to(root):
                raise ValueError('Source video must belong to the storyboard data directory')
            guide = paths.abs_dir / 'aligned-guide.mp4'
            prepare_guide(src,guide,generation['width'],generation['height'],generation['frames'])
            ref['references'][-1] = str(guide)
            ref['aligned_guide_index'] = len(ref['references'])-1
            stages['text-prompt']['config']['text'] = (
                'head_swap:\n\nsubject_definitions:\nThe named Cast portraits define the corresponding complete replacement head identities, including face, head shape, hair and hairline. '
                '<Video 1> is the aligned original performance guide.\n\nsummary:\n[video editing + reference generation] Transfer only the mapped head identities. Preserve the source bodies, clothing, hands, positions, camera, lighting and background.\n\ndetailed_description:\n'
                + stages['text-prompt']['config']['text'])
        else:
            stages['text-prompt']['config']['text'] = '[video editing + reference generation] ' + stages['text-prompt']['config']['text']
        if shot.get('recreationMasked'):
            caption=shot.get('recreationCaption') or ''
            if not isinstance(caption,str) or len(caption)>80:
                raise ValueError('Intro caption replacement must be text of at most 80 characters')
            mask=shot.get('recreationMask') or {}
            path=(paths.data_dir/mask.get('path','')).resolve()
            if (not path.is_relative_to(paths.data_dir.resolve()) or not path.is_file()
                    or any(mask.get(key)!=generation[key] for key in ('width','height','frames'))):
                raise ValueError('Tracked head mask is missing or does not match the output canvas/length; prepare masks again')
            regions=path.with_suffix('.json')
            if not regions.is_file() or not self.tools_python or not self.tools_python.is_file():
                raise ValueError('Source protection needs tracked mask regions and h3RecreationToolsPython with OpenCV, NumPy and Pillow installed')
            source=videos[0].get('path') if isinstance(videos[0],dict) else videos[0]
            source=(paths.data_dir/source).resolve()
            if not source.is_relative_to(paths.data_dir.resolve()):raise ValueError('Source video is outside projects')
            guide=paths.abs_dir/'masked-source.mp4'
            prepare_guide(source,guide,generation['width'],generation['height'],generation['frames'])
            ref['references'][-1]=str(guide)
            generation.update(source_reference_index=len(ref['references'])-1,edit_mask_rows_path=str(path))
            if generation['steps']==8 and choice=='akatz':
                if not self.masked_turbo or not self.masked_turbo.is_file():
                    raise ValueError('Masked Akatz eight-step rendering needs the matching FL2V Turbo recipe configured in h3RecreationMaskedTurbo')
                cfg.update(lora=str(self.masked_turbo),lora_scale=1.0,video_shift=12.0)
            spec.payload['recreationMasked']=True
            spec.payload['sourceProtection']={'python':str(self.tools_python),'source':str(guide),
                'maskRegions':str(regions),'caption':shot.get('recreationCaption') or ''}
            spec.summary+=' · tracked source preservation'
        filename.write_text(json.dumps(pipeline,indent=2)+'\n')
        spec.payload.update(_recreationRoute=True,engine='vpipe',recreationAdapter=choice,recreationStrength=strength,
                            turbo=bool((turbo and cfg.get('lora') == turbo['lora']) or
                                       (shot.get('recreationMasked') and generation['steps']==8 and self.masked_turbo and cfg.get('lora')==str(self.masked_turbo))))
        spec.summary += ' · '+LABELS[choice]
        spec.payload['timingModel']=f"vpipe:{spec.payload.get('model','ref2va')}:{choice}"+(':masked' if shot.get('recreationMasked') else '')
        return spec

    def run(self, spec, on_event, should_cancel):
        if spec.payload.get('_sourceCopy'):
            return run_source_copy(spec,on_event,should_cancel)
        backend = self.vpipe if spec.payload.get('engine') == 'vpipe' else self.inner
        remaining=spec.payload.get('_remainingIdentityPasses') or []
        total=len(remaining)+1
        def pass_events(number):
            if total==1:return on_event
            def report(event):
                on_event(replace(event,percent=((number-1)*100+event.percent)/total,
                    phase=f'Cast {number}/{total} · {event.phase}' if event.phase else '',
                    eta_seconds=None))
            return report
        result=backend.run(spec,pass_events(1),should_cancel)
        if result.exit_code==0 and not result.cancelled and spec.payload.get('sourceProtection'):
            try:
                protect_source(spec,pass_events(1),should_cancel)
                result.ended_at=time.time()
            except InterruptedError:
                result.cancelled=True;result.ended_at=time.time()
            except Exception as exc:
                result.exit_code=1;result.error='Source protection failed: '+str(exc)
                result.log.append(('ERROR',result.error));result.ended_at=time.time()
        if result.exit_code==0 and not result.cancelled and remaining:
            locations=spec.payload['_recreationPaths'];paths=ShotPaths(
                workspace=Path(locations['workspace']),abs_dir=Path(locations['abs_dir']),
                rel_dir=locations['rel_dir'],data_dir=Path(locations['data_dir']))
            clip=next(path for path in spec.expected_outputs if path.suffix=='.mp4')
            for number,target in enumerate(remaining,2):
                if should_cancel():result.cancelled=True;break
                previous=clip.with_name(f'identity-pass-{number-1}.mp4');shutil.copy2(clip,previous)
                pipeline=clip.parent/'shot.vpipeline'
                if pipeline.is_file():shutil.copy2(pipeline,clip.parent/f'identity-pass-{number-1}.vpipeline')
                target=copy.deepcopy(target)
                relative=str(previous.relative_to(paths.data_dir))
                target['referenceVideos']=[{'path':relative,'url':'/media/'+relative,'label':previous.name}]
                on_event(ProgressEvent(phase=f'Cast identity pass {number}/{len(remaining)+1}',percent=(number-1)*100/total,
                    log_line=f'Individual Cast pass {number}/{len(remaining)+1}: using the protected preceding result'))
                try:
                    next_spec=self.prepare(target,spec.payload['_recreationProject'],paths)
                    next_spec.started_at=time.time()
                    following=self.run(next_spec,pass_events(number),should_cancel)
                except Exception as exc:
                    result.exit_code=1;result.error=f'Cast identity pass {number} failed: {exc}'
                    result.log.append(('ERROR',result.error));result.ended_at=time.time();break
                result.log.extend(following.log);result.log_times.extend(following.log_times)
                result.exit_code=following.exit_code;result.error=following.error
                result.cancelled=following.cancelled;result.ended_at=following.ended_at
                if result.exit_code!=0 or result.cancelled:break
        return result

    def validate(self, spec, result):
        if spec.payload.get('_sourceCopy'):
            checked=Backend.validate(self,spec,result)
            try:
                probe=json.loads(subprocess.check_output(['ffprobe','-v','error','-count_frames','-select_streams','v:0',
                    '-show_entries','stream=nb_read_frames','-of','json',str(spec.expected_outputs[0])]))
                count=int(probe['streams'][0]['nb_read_frames'])
                passed=count==spec.payload['frames']
                checked.checks.append(Check('source frames',passed,f'{count}/{spec.payload["frames"]}'))
                if not passed:checked.verdict,checked.reason='failed','Source frame count did not match the scene'
            except (OSError,ValueError,KeyError,IndexError,subprocess.SubprocessError):
                checked.checks.append(Check('source frames',False,'Could not read source output'))
                checked.verdict,checked.reason='failed','Could not validate the copied source clip'
            return checked
        backend = self.vpipe if spec.payload.get('engine') == 'vpipe' else self.inner
        return backend.validate(spec,result)

    def cancel(self):
        self.vpipe.cancel()
        if self.inner is not self.vpipe:
            self.inner.cancel()


def protect_source(spec,on_event,should_cancel):
    clip=next(path for path in spec.expected_outputs if path.suffix=='.mp4')
    folder=clip.parent;raw=folder/'clip-before-source-protection.mp4';shutil.copy2(clip,raw)
    output=folder/'clip-protected.mp4';request=folder/'source-protection-request.json'
    settings=spec.payload['sourceProtection']
    request.write_text(json.dumps({**settings,'candidate':str(raw),'output':str(output)}))
    on_event(ProgressEvent(phase='Protecting source pixels and music',percent=98))
    script=Path(__file__).resolve().parents[1]/'tools'/'recreation_finish.py'
    log=folder/'source-protection.log'
    with log.open('w') as stream, subprocess.Popen([settings['python'],str(script),str(request)],stdout=stream,stderr=subprocess.STDOUT) as process:
        while process.poll() is None:
            if should_cancel():process.terminate();process.wait();raise InterruptedError('Source protection cancelled')
            time.sleep(.2)
        if process.returncode:raise RuntimeError(log.read_text()[-1500:])
    output.replace(clip)
    if spec.frames_dir:
        spec.frames_dir.mkdir(parents=True,exist_ok=True)
        subprocess.run(['ffmpeg','-v','error','-nostdin','-y','-i',str(clip),'-fps_mode','passthrough',
                        '-start_number','0',str(spec.frames_dir/'frame-%04d.png')],check=True,capture_output=True,timeout=180)


def run_source_copy(spec,on_event,should_cancel):
    started=time.time();output=spec.expected_outputs[0]
    thumb=Path(spec.payload.get('thumbnail_path') or (spec.expected_outputs[1] if len(spec.expected_outputs)>1 else output.parent/'source-thumb.jpg'))
    temporary=output.with_name('source-copy-preparing.mp4');frames=spec.payload['frames']
    try:
        on_event(ProgressEvent(phase='Keeping source performance',percent=10))
        size=(f',scale={spec.payload["width"]}:{spec.payload["height"]},setsar=1'
              if spec.payload.get('width') and spec.payload.get('height') else '')
        command=['ffmpeg','-v','error','-nostdin','-y','-i',spec.payload['source'],'-map','0:v:0','-map','0:a:0?',
                 '-vf',f'fps=24{size},tpad=stop_mode=clone:stop_duration={frames/24}', '-frames:v',str(frames),
                 '-af','apad','-t',str(frames/24),'-c:a','alac',
                 '-c:v','libx264','-preset','fast','-crf','17','-pix_fmt','yuv420p','-movflags','+faststart',str(temporary)]
        with subprocess.Popen(command,stdout=subprocess.DEVNULL,stderr=subprocess.PIPE) as process:
            while process.poll() is None:
                if should_cancel():
                    process.terminate();process.communicate()
                    return RunResult(exit_code=process.returncode,started_at=started,ended_at=time.time(),cancelled=True)
                time.sleep(.2)
            _,error=process.communicate()
            if process.returncode:raise RuntimeError(error.decode(errors='replace')[-2000:])
        subprocess.run(['ffmpeg','-v','error','-y','-ss',str(frames/48),'-i',str(temporary),'-frames:v','1',str(thumb)],check=True,capture_output=True)
        temporary.replace(output)
        on_event(ProgressEvent(phase='Original reference kept',percent=100))
        return RunResult(exit_code=0,started_at=started,ended_at=time.time())
    except Exception as exc:
        return RunResult(exit_code=1,started_at=started,ended_at=time.time(),error=str(exc),log=[('ERROR',str(exc))])
    finally:
        temporary.unlink(missing_ok=True)


def prepare_guide(source, output, width, height, frames):
    seconds = frames / 24
    temp = output.with_name('.aligned-guide-preparing.mp4')
    try:
        subprocess.run(['ffmpeg','-v','error','-nostdin','-y','-i',str(source),
                        '-map','0:v:0','-map','0:a:0?',
                        '-vf',f'fps=24,scale={width}:{height},setsar=1,tpad=stop_mode=clone:stop_duration={seconds}',
                        '-frames:v',str(frames),'-af',f'apad,atrim=duration={seconds}',
                        '-t',str(seconds),'-c:v','libx264','-crf','16','-c:a','alac','-ar','32000','-ac','2',str(temp)],
                       check=True,capture_output=True,timeout=180)
        temp.replace(output)
    except (OSError,subprocess.SubprocessError) as exc:
        raise ValueError('Could not prepare the aligned reference guide: '+str(exc)) from exc
    finally:
        temp.unlink(missing_ok=True)
