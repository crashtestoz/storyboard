"""Keep original pixels outside tracked edit regions after H3 decoding."""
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
    source=cv2.VideoCapture(request['source']);candidate=cv2.VideoCapture(request['candidate'])
    masks=json.loads(Path(request['maskRegions']).read_text());width,height=masks['width'],masks['height'];frames=masks['frames']
    if int(candidate.get(3))!=width or int(candidate.get(4))!=height or int(candidate.get(cv2.CAP_PROP_FRAME_COUNT))!=frames:
        raise ValueError('Candidate video and tracked mask geometry do not match')
    output=Path(request['output']);temporary=output.with_name(output.stem+'.finishing.mp4')
    captions=None
    if request.get('caption'):
        from recreation_caption import CaptionReplacer
        captions=CaptionReplacer(request['source'],[{'startFrame':0,'endFrame':frames,'text':request['caption']}],width,height)
    command=['ffmpeg','-v','error','-nostdin','-y','-f','rawvideo','-pix_fmt','bgr24','-s',f'{width}x{height}','-r','24','-i','pipe:0',
             '-i',request['source'],'-map','0:v:0','-map','1:a:0?','-frames:v',str(frames),'-t',str(frames/24),
             '-c:v','libx264','-preset','fast','-crf','17','-pix_fmt','yuv420p','-c:a','aac','-b:a','192k','-movflags','+faststart',str(temporary)]
    encoder=subprocess.Popen(command,stdin=subprocess.PIPE,stderr=subprocess.PIPE)
    try:
        for number,rectangles in enumerate(masks['rectangles']):
            ok,src=source.read();ok2,gen=candidate.read()
            if not ok or not ok2:raise ValueError(f'Source or candidate stopped at frame {number}/{frames}')
            if src.shape[:2]!=(height,width):src=cv2.resize(src,(width,height))
            alpha=np.zeros((height,width),np.float32)
            for x0,y0,x1,y1 in rectangles:
                center=(round((x0+x1)/2),round(y0+.55*(y1-y0)))
                axes=(max(1,round((x1-x0)/2)),max(1,round(.49*(y1-y0))))
                cv2.ellipse(alpha,center,axes,0,0,360,1,-1)
            # Feather inward: pixels outside the edit rectangles stay source.
            alpha=cv2.GaussianBlur(alpha,(0,0),2)*alpha
            # Retain the reference's bright yellow title graphics where they
            # cross an edited head. Ordinary skin and blonde highlights are
            # below this saturation threshold.
            source_hsv=cv2.cvtColor(src,cv2.COLOR_BGR2HSV)
            source_text=cv2.inRange(source_hsv,np.array([20,140,160]),np.array([40,255,255]))
            alpha[source_text>0]=0
            frame=np.clip(src*(1-alpha[:,:,None])+gen*alpha[:,:,None],0,255).astype(np.uint8)
            if captions:frame=captions.apply(frame,src,number)
            encoder.stdin.write(frame.tobytes())
        encoder.stdin.close();error=encoder.stderr.read().decode(errors='replace');code=encoder.wait()
        if code:raise RuntimeError(error)
        temporary.replace(output)
        print(json.dumps({'output':str(output),'frames':frames,'sourcePixelsProtected':True}))
    finally:
        source.release();candidate.release()
        if encoder.poll() is None:encoder.kill();encoder.wait()
        temporary.unlink(missing_ok=True)


if __name__=='__main__':main()
