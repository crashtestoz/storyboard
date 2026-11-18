"""External FaceFusion worker: source-aligned heads and source-expression restoration.

Runs in FaceFusion's dedicated environment, not the Storyboard server Python.
The source supplies frame timing, performance and all pixels outside head masks.
"""
import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
import time


def main():
    args=argparse.ArgumentParser();args.add_argument('request');opt=args.parse_args()
    req=json.loads(Path(opt.request).read_text())
    root=Path(req['facefusionRoot']).resolve();sys.path.insert(0,str(root));os.chdir(root)
    os.environ['OMP_NUM_THREADS']='1'
    from recreation_tracking import assign_tracks
    import cv2
    import numpy as np
    from facefusion.program import create_program
    from facefusion.args import apply_args
    from facefusion import state_manager, content_analyser, core, face_store
    from facefusion.vision import read_static_image, count_video_frame_total
    from facefusion.face_creator import get_static_faces
    from facefusion.face_helper import warp_face_by_face_landmark_5, paste_back
    from facefusion.face_masker import create_box_mask, forward_parse_face, create_static_model_set
    from facefusion.processors.live_portrait import create_rotation
    from facefusion.processors.modules.face_swapper import core as swap
    from facefusion.processors.modules.expression_restorer import core as restore
    source=Path(req['source']);candidate=Path(req['candidate']);output=Path(req['output'])
    parsed=vars(create_program().parse_args(['headless-run','-s',req['mappings'][0]['portrait'],'-t',str(source),'-o',str(output),
        '--processors','face_swapper','expression_restorer','--face-swapper-model','hyperswap_1a_256','--face-swapper-weight','1.0',
        '--face-mask-types','box','--execution-providers',*req.get('providers',['cpu']),'--execution-thread-count',str(req.get('threads',4))]))
    apply_args(parsed,state_manager.init_item)
    state_manager.init_item('expression_restorer_factor',83.3333333333)
    if not core.common_pre_check() or not swap.pre_check() or not restore.pre_check():
        raise RuntimeError('FaceFusion integrity/model pre-check failed')
    if content_analyser.analyse_video(str(source),0,count_video_frame_total(str(source))) or (source!=candidate and content_analyser.analyse_video(str(candidate),0,count_video_frame_total(str(candidate)))):
        raise RuntimeError('FaceFusion declined this clip during its normal content check')
    if req.get('fastDetection'):
        # Five-point detector landmarks suffice for box-masked identity swaps.
        # Demographic classification and the separate 68-point network are
        # unnecessary here; keep all normal integrity/content checks above.
        from facefusion.face_detector import detect_faces
        from facefusion.face_helper import apply_nms, get_nms_threshold
        from facefusion.face_landmarker import estimate_face_landmark_68_5
        from facefusion.face_recognizer import calculate_face_embedding
        from facefusion.types import Face
        def get_static_faces(images):
            result=[]
            for frame in images:
                boxes,scores,landmarks=detect_faces(frame)
                keep=apply_nms(boxes,scores,state_manager.get_item('face_detector_score'),
                    get_nms_threshold(state_manager.get_item('face_detector_model'),state_manager.get_item('face_detector_angles')))
                for index in keep:
                    five=landmarks[index];sixty_eight=estimate_face_landmark_68_5(five)
                    embedding,norm=calculate_face_embedding(frame,five)
                    result.append(Face(origin='detect',bounding_box=boxes[index],score_set={'detector':scores[index],'landmarker':0},
                        landmark_set={'5':five,'5/68':five,'68':sixty_eight,'68/5':sixty_eight},angle=0,
                        embedding=embedding,embedding_norm=norm,gender='unknown',age=range(0,100),race='unknown'))
            return result
    def largest(image):
        faces=get_static_faces([image])
        return max(faces,key=lambda f:float(np.prod(f.bounding_box[2:]-f.bounding_box[:2]))) if faces else None
    mappings=[]
    for item in req['mappings']:
        photo=read_static_image(item['portrait']);identity=largest(photo)
        references=[largest(read_static_image(p)) for p in item['sourceReferences']]
        references=[f for f in references if f is not None]
        if identity is None or not references:raise RuntimeError('Missing usable face for '+item['name'])
        mappings.append({**item,'photo':photo,'identity':identity,'references':references})
    if req.get('mode')=='portrait':
        for mapping in mappings:
            template=restore.get_model_options()['template'];size=restore.get_model_options()['size']
            crop,_=warp_face_by_face_landmark_5(mapping['photo'],mapping['identity'].landmark_set['5/68'],template,size)
            prepared=restore.prepare_crop_frame(crop)
            mapping['featureVolume']=restore.forward_extract_feature(prepared)
            mapping['motion']=restore.forward_extract_motion(prepared)
    original=cv2.VideoCapture(str(source));generated=cv2.VideoCapture(str(candidate))
    width=int(generated.get(cv2.CAP_PROP_FRAME_WIDTH));height=int(generated.get(cv2.CAP_PROP_FRAME_HEIGHT))
    frames=int(req.get('frames') or generated.get(cv2.CAP_PROP_FRAME_COUNT));output.parent.mkdir(parents=True,exist_ok=True)
    temporary=output.with_name(output.stem+'.preparing.mp4')
    command=['ffmpeg','-v','error','-y','-f','rawvideo','-pix_fmt','bgr24','-s',f'{width}x{height}','-r','24','-i','pipe:0',
             '-i',str(source),'-map','0:v:0','-map','1:a:0?','-frames:v',str(frames),'-t',str(frames/24),
             '-c:v','libx264','-preset','fast','-crf','17','-pix_fmt','yuv420p','-c:a','alac','-movflags','+faststart',str(temporary)]
    encoder=subprocess.Popen(command,stdin=subprocess.PIPE,stderr=subprocess.PIPE)
    # Select whole tracks, so a profile frame does not temporarily revert identity.
    source_faces=[]
    while True:
        ok,frame=original.read()
        if not ok or len(source_faces)>=frames:break
        if frame.shape[:2]!=(height,width):frame=cv2.resize(frame,(width,height))
        source_faces.append(get_static_faces([frame]))
        if len(source_faces)%48==0:face_store.clear_faces()
        if len(source_faces)%120==0:print(json.dumps({'trackingFrame':len(source_faces),'frames':frames}),flush=True)
    original.set(cv2.CAP_PROP_POS_FRAMES,0)
    assignments=assign_tracks(source_faces,mappings,float(req.get('identityThreshold',.3)),req.get('cuts',[]))
    if req.get('trackingReport'):
        Path(req['trackingReport']).write_text(json.dumps([[{'box':f.bounding_box.tolist(),'gender':f.gender,
            'scores':{m['name']:max(float(np.dot(f.embedding_norm,r.embedding_norm)) for r in m['references']) for m in mappings}}
            for f in row] for row in source_faces],indent=2))
    print(json.dumps({'trackingFrames':len(assignments),'mappedFrames':{m['name']:sum(m['name'] in row for row in assignments) for m in mappings}}),flush=True)
    counts={item['name']:{'sourceMatched':0,'generatedMatched':0,'fallbackSourceFace':0} for item in mappings}
    begin=time.time();threshold=float(req.get('identityThreshold',.32))
    try:
        for number in range(frames):
            ok,src=original.read();ok2,gen=generated.read()
            if not ok or not ok2:raise RuntimeError(f'Video ended at frame {number}, expected {frames}')
            if src.shape[:2]!=(height,width):src=cv2.resize(src,(width,height))
            gen_faces=[] if req.get('mode')=='face' else get_static_faces([gen])
            result=gen.copy() if req.get('mode')=='candidate-face' else src.copy()
            used=set()
            for mapping in mappings:
                name=mapping['name'];face=assignments[number].get(name)
                if face is None:continue
                counts[name]['sourceMatched']+=1
                if req.get('mode')=='face':
                    # Keep the source pose, hair, body and camera; only the facial
                    # identity is changed. This is deliberately a separate mode
                    # from full-head recreation.
                    result=swap.swap_face(mapping['identity'],face,mapping['photo'],result)
                    if req.get('restoreExpression',True):
                        template=restore.get_model_options()['template'];size=restore.get_model_options()['size']
                        original_crop,_=warp_face_by_face_landmark_5(src,face.landmark_set['5/68'],template,size)
                        crop,affine=warp_face_by_face_landmark_5(result,face.landmark_set['5/68'],template,size)
                        restored=restore.apply_restore(restore.prepare_crop_frame(original_crop),restore.prepare_crop_frame(crop),1.0)
                        restored=restore.normalize_crop_frame(restored)
                        mask=create_box_mask(restored,state_manager.get_item('face_mask_blur'),(0,0,0,0))
                        result=paste_back(result,restored,mask,affine)
                    counts[name]['generatedMatched']+=1
                    continue
                box=face.bounding_box;cx,cy=(box[:2]+box[2:])/2;fw,fh=box[2:]-box[:2]
                possible=[]
                for index,other in enumerate(gen_faces):
                    if index in used:continue
                    ob=other.bounding_box;oc=(ob[:2]+ob[2:])/2
                    size=np.prod(ob[2:]-ob[:2])/max(fw*fh,1)
                    distance=float(np.linalg.norm((oc-np.array([cx,cy]))/np.array([max(fw,1),max(fh,1)])))
                    if .35<=size<=3.0 and distance<2.5:possible.append((distance,index,other))
                if possible:
                    _,index,target=min(possible,key=lambda x:x[0]);used.add(index);temp=gen.copy()
                    counts[name]['generatedMatched']+=1
                else:
                    target=face;temp=src.copy();counts[name]['fallbackSourceFace']+=1
                if req.get('mode')=='candidate-face':
                    if not possible:continue
                    result=swap.swap_face(mapping['identity'],target,mapping['photo'],result)
                    if req.get('restoreExpression',True):
                        template=restore.get_model_options()['template'];size=restore.get_model_options()['size']
                        original_crop,_=warp_face_by_face_landmark_5(src,face.landmark_set['5/68'],template,size)
                        crop,affine=warp_face_by_face_landmark_5(result,target.landmark_set['5/68'],template,size)
                        restored=restore.apply_restore(restore.prepare_crop_frame(original_crop),restore.prepare_crop_frame(crop),1.0)
                        restored=restore.normalize_crop_frame(restored)
                        mask=create_box_mask(restored,state_manager.get_item('face_mask_blur'),(0,0,0,0))
                        result=paste_back(result,restored,mask,affine)
                    continue
                if req.get('mode')=='portrait':
                    template=restore.get_model_options()['template'];size=restore.get_model_options()['size']
                    original_crop,affine=warp_face_by_face_landmark_5(src,face.landmark_set['5/68'],template,size)
                    source_motion=restore.forward_extract_motion(restore.prepare_crop_frame(original_crop))
                    pitch,yaw,roll,source_scale,source_translation,expression,_=source_motion
                    cp,cyaw,cr,scale,translation,ce,kp=mapping['motion']
                    target_points=source_scale*(kp @ create_rotation(pitch,yaw,roll).T+expression)+source_translation
                    anchor=scale*(kp @ create_rotation(cp,cyaw,cr).T+ce)+translation
                    animated=restore.normalize_crop_frame(restore.forward_generate_frame(mapping['featureVolume'],target_points,anchor))
                    # Segment the generated head so portrait background and clothing do not transfer.
                    parser_name=state_manager.get_item('face_parser_model')
                    parser_size=create_static_model_set('full')[parser_name]['size']
                    inp=cv2.resize(animated,parser_size)[:,:,::-1].astype(np.float32)/255
                    inp=(inp-np.array([.485,.456,.406],np.float32))/np.array([.229,.224,.225],np.float32)
                    labels=forward_parse_face(inp.transpose(2,0,1)[None]).argmax(0)
                    alpha=np.isin(labels,[1,2,3,4,5,7,8,10,11,12,13,17]).astype(np.float32)
                    alpha=cv2.resize(alpha,size);alpha=cv2.erode(alpha,np.ones((3,3),np.uint8))
                    alpha=cv2.GaussianBlur(alpha,(0,0),1.5)
                    # The driving face crop can omit a tall source hairstyle.
                    # Segment the complete source head before removing the old
                    # silhouette; keep hats, glasses and earrings in front.
                    x0=max(0,round(box[0]-.75*fw));x1=min(width,round(box[2]+.75*fw))
                    y0=max(0,round(box[1]-.9*fh));y1=min(height,round(box[3]+.15*fh))
                    roi=src[y0:y1,x0:x1]
                    inp=cv2.resize(roi,parser_size)[:,:,::-1].astype(np.float32)/255
                    inp=(inp-np.array([.485,.456,.406],np.float32))/np.array([.229,.224,.225],np.float32)
                    old_labels=forward_parse_face(inp.transpose(2,0,1)[None]).argmax(0)
                    old_labels=cv2.resize(old_labels.astype(np.uint8),(x1-x0,y1-y0),interpolation=cv2.INTER_NEAREST)
                    old=np.isin(old_labels,[1,2,3,4,5,7,8,10,11,12,13,17]).astype(np.uint8)
                    components,component,stats,_=cv2.connectedComponentsWithStats(old,8)
                    nose=face.landmark_set['5/68'][2];nx=min(x1-x0-1,max(0,round(nose[0]-x0)));ny=min(y1-y0-1,max(0,round(nose[1]-y0)))
                    chosen=int(component[ny,nx])
                    if chosen==0 and components>1:chosen=1+int(np.argmax(stats[1:,cv2.CC_STAT_AREA]))
                    old=(component==chosen).astype(np.uint8) if chosen else old
                    old_full=np.zeros((height,width),np.uint8);old_full[y0:y1,x0:x1]=old
                    accessories=np.zeros((height,width),np.uint8);accessories[y0:y1,x0:x1]=np.isin(old_labels,[6,9,18])
                    opaque=np.full_like(animated,255)
                    new_full=paste_back(np.zeros_like(src),opaque,alpha,affine)[:,:,0].astype(np.float32)/255
                    holes=((old_full>0)&(new_full<.05)&(accessories==0)).astype(np.uint8)*255
                    if np.any(holes):result=cv2.inpaint(result,holes,7,cv2.INPAINT_TELEA)
                    pasted=paste_back(result,animated,alpha,affine)
                    pasted[accessories>0]=src[accessories>0]
                    result=pasted
                    continue
                # Repair the named Cast identity, then borrow source expression only.
                temp=swap.swap_face(mapping['identity'],target,mapping['photo'],temp)
                template=restore.get_model_options()['template'];size=restore.get_model_options()['size']
                original_crop,_=warp_face_by_face_landmark_5(src,face.landmark_set['5/68'],template,size)
                replacement_crop,affine=warp_face_by_face_landmark_5(temp,target.landmark_set['5/68'],template,size)
                restored=restore.apply_restore(restore.prepare_crop_frame(original_crop),restore.prepare_crop_frame(replacement_crop),1.0)
                restored=restore.normalize_crop_frame(restored)
                if req.get('mode')=='head-source':
                    _,source_affine=warp_face_by_face_landmark_5(src,face.landmark_set['5/68'],template,size)
                    def head_mask(crop):
                        parser_name=state_manager.get_item('face_parser_model')
                        parser_size=create_static_model_set('full')[parser_name]['size']
                        inp=cv2.resize(crop,parser_size)[:,:,::-1].astype(np.float32)/255
                        inp=(inp-np.array([.485,.456,.406],np.float32))/np.array([.229,.224,.225],np.float32)
                        labels=forward_parse_face(inp.transpose(2,0,1)[None]).argmax(0)
                        return cv2.resize(np.isin(labels,list(range(1,14))+[17]).astype(np.float32),size)
                    alpha=head_mask(restored)
                    old=head_mask(original_crop)
                    holes=((old>.5)&(alpha<.05)).astype(np.uint8)*255
                    if np.any(holes):
                        filled=cv2.inpaint(original_crop,holes,7,cv2.INPAINT_TELEA)
                        result=paste_back(result,filled,(holes/255).astype(np.float32),source_affine)
                    alpha=cv2.GaussianBlur(alpha,(0,0),1.5)
                    result=paste_back(result,restored,alpha,source_affine)
                    continue
                mask=create_box_mask(restored,state_manager.get_item('face_mask_blur'),(0,0,0,0))
                temp=paste_back(temp,restored,mask,affine)
                # Align the replacement head to the original eye/nose/mouth landmarks.
                transform,_=cv2.estimateAffinePartial2D(target.landmark_set['5/68'].astype(np.float32),
                            face.landmark_set['5/68'].astype(np.float32),method=cv2.LMEDS)
                if transform is None:continue
                warped=cv2.warpAffine(temp,transform,(width,height),flags=cv2.INTER_LINEAR,borderMode=cv2.BORDER_REFLECT)
                head=np.zeros((height,width),dtype=np.float32)
                cv2.ellipse(head,(round(cx),round(box[1]+.35*fh)),(max(1,round(.69*fw)),max(1,round(.84*fh))),0,0,360,1,-1)
                blur=max(1.0,min(fw,fh)*.045);head=cv2.GaussianBlur(head,(0,0),blur)[:,:,None]
                result=np.clip(warped.astype(np.float32)*head+result.astype(np.float32)*(1-head),0,255).astype(np.uint8)
            encoder.stdin.write(result.tobytes())
            if number%12==0 or number+1==frames:
                print(json.dumps({'frame':number+1,'frames':frames,'elapsedSeconds':round(time.time()-begin,2),'counts':counts}),flush=True)
            if number%48==47:face_store.clear_faces()
        encoder.stdin.close();error=encoder.stderr.read().decode(errors='replace');code=encoder.wait()
        if code:raise RuntimeError(error)
        temporary.replace(output)
        report={'output':str(output),'frames':frames,'counts':counts,'elapsedSeconds':time.time()-begin,
                'method':('Source-preserving face replacement with original expression restoration' if req.get('mode')=='face' else 'Experimental head/performance transfer'),
                'limitations':('Face only: source hair, head silhouette, clothing and body remain. Facial expression transfer is model-based; inspect profiles, occlusions and likeness.' if req.get('mode')=='face' else 'Experimental pose/expression transfer; inspect head edges and likeness.')}
        Path(req.get('report',str(output)+'.json')).write_text(json.dumps(report,indent=2))
    finally:
        original.release();generated.release()
        if encoder.poll() is None:encoder.kill();encoder.wait()
        temporary.unlink(missing_ok=True)

if __name__=='__main__':main()
