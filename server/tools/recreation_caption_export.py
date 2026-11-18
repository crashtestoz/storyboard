"""Export a face-only review with source music and explicit intro-name graphics.

Caption cleanup is restricted to supplied source-frame ranges and a yellow
lower-third mask. It is not a general text detector; inspect the cleanup.
"""
import argparse
import json
from pathlib import Path
import subprocess


def main():
    parser=argparse.ArgumentParser();parser.add_argument('request');args=parser.parse_args()
    request=json.loads(Path(args.request).read_text())
    import cv2
    import numpy as np
    from PIL import Image,ImageDraw,ImageFont
    video=cv2.VideoCapture(request['input']);width=int(video.get(3));height=int(video.get(4))
    frames=int(video.get(cv2.CAP_PROP_FRAME_COUNT));output=Path(request['output'])
    temporary=output.with_name(output.stem+'.exporting.mp4')
    font=ImageFont.truetype(request['font'],round(110*height/480),index=1)
    from recreation_caption import CaptionReplacer
    captions=CaptionReplacer(request['input'],request.get('captions',[]),width,height,request['font'])
    command=['ffmpeg','-v','error','-nostdin','-y','-f','rawvideo','-pix_fmt','bgr24','-s',f'{width}x{height}',
             '-r','24','-i','pipe:0','-i',request['audio'],'-map','0:v:0','-map','1:a:0','-frames:v',str(frames),
             '-t',str(frames/24),'-c:v','libx264','-preset','fast','-crf','17','-pix_fmt','yuv420p',
             '-c:a','aac','-b:a','192k','-movflags','+faststart',str(temporary)]
    process=subprocess.Popen(command,stdin=subprocess.PIPE,stderr=subprocess.PIPE)
    changed=0
    try:
        for number in range(frames):
            ok,frame=video.read()
            if not ok:raise RuntimeError(f'Input stopped at frame {number}')
            caption=next((item for item in request.get('captions',[]) if item['startFrame']<=number<item['endFrame']),None)
            if caption:
                frame=captions.apply(frame,frame,number);changed+=1
            process.stdin.write(frame.tobytes())
        process.stdin.close();error=process.stderr.read().decode(errors='replace');code=process.wait()
        if code:raise RuntimeError(error)
        temporary.replace(output)
        print(json.dumps({'output':str(output),'frames':frames,'captionFrames':changed,
                          'note':'Inspect inpainted lower thirds; facial replacement is face-only and retains source hair.'}))
    finally:
        video.release()
        if process.poll() is None:process.kill();process.wait()
        temporary.unlink(missing_ok=True)


if __name__=='__main__':main()
