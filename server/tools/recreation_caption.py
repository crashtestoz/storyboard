"""Replace intro lettering, borrowing unobstructed nearby source pixels."""
from pathlib import Path
import cv2
import numpy as np
from PIL import Image,ImageDraw,ImageFont


def lettering(frame):
    hsv=cv2.cvtColor(frame,cv2.COLOR_BGR2HSV)
    mask=cv2.inRange(hsv,np.array([20,120,130]),np.array([40,255,255]))
    mask[:round(frame.shape[0]*.59)]=0
    return cv2.dilate(mask,np.ones((9,9),np.uint8))


class CaptionReplacer:
    def __init__(self,video,intervals,width,height,font=None):
        self.intervals=intervals;self.width=width;self.height=height;self.donors={}
        default=Path('/System/Library/Fonts/Supplemental/SnellRoundhand.ttc')
        filename=Path(font) if font else default
        self.font=ImageFont.truetype(str(filename) if filename.is_file() else 'DejaVuSans.ttf',
                                    round(110*height/480),index=1 if filename.suffix=='.ttc' else 0)
        cap=cv2.VideoCapture(str(video));frames=[]
        for _ in range(max((i['endFrame'] for i in intervals),default=0)):
            ok,frame=cap.read()
            if not ok:break
            if frame.shape[:2]!=(height,width):frame=cv2.resize(frame,(width,height))
            frames.append(frame)
        cap.release()
        for item in intervals:
            candidates=frames[item['startFrame']:item['endFrame']]
            if not candidates:continue
            brightness=[float(np.mean(cv2.cvtColor(f,cv2.COLOR_BGR2GRAY))) for f in candidates]
            floor=float(np.median(brightness))*.75
            eligible=[(np.count_nonzero(lettering(f)),i,f) for i,f in enumerate(candidates) if brightness[i]>=floor]
            _,_,donor=min(eligible,key=lambda row:(row[0],row[1]))
            mask=lettering(donor)
            gray=cv2.cvtColor(cv2.inpaint(donor,mask,7,cv2.INPAINT_TELEA),cv2.COLOR_BGR2GRAY)
            self.donors[item['startFrame']]=(donor,mask,gray)

    def apply(self,frame,source,number):
        item=next((i for i in self.intervals if i['startFrame']<=number<i['endFrame']),None)
        if not item:return frame
        mask=cv2.bitwise_or(lettering(source),lettering(frame))
        if np.count_nonzero(mask)<50:return frame
        result=cv2.inpaint(frame,mask,7,cv2.INPAINT_TELEA)
        donor=self.donors.get(item['startFrame'])
        if donor:
            image,old_mask,gray=donor
            current=cv2.cvtColor(cv2.inpaint(source,mask,7,cv2.INPAINT_TELEA),cv2.COLOR_BGR2GRAY)
            flow=cv2.calcOpticalFlowFarneback(current,gray,None,.5,3,21,3,5,1.2,0)
            # Letter edges are not scene motion. Interpolate motion across
            # them from the unobstructed coat, car and hands nearby.
            flow[:,:,0]=cv2.inpaint(flow[:,:,0],mask,5,cv2.INPAINT_TELEA)
            flow[:,:,1]=cv2.inpaint(flow[:,:,1],mask,5,cv2.INPAINT_TELEA)
            flow=np.clip(flow,-12,12)
            x,y=np.meshgrid(np.arange(self.width,dtype=np.float32),np.arange(self.height,dtype=np.float32))
            mx,my=x+flow[:,:,0],y+flow[:,:,1]
            warped=cv2.remap(image,mx,my,cv2.INTER_LINEAR,borderMode=cv2.BORDER_REFLECT)
            obstructed=cv2.remap(old_mask,mx,my,cv2.INTER_NEAREST,borderMode=cv2.BORDER_REFLECT)
            clean=(mask>0)&(obstructed==0)
            result[clean]=warped[clean]
        image=Image.fromarray(cv2.cvtColor(result,cv2.COLOR_BGR2RGB));draw=ImageDraw.Draw(image)
        draw.text((round(75*self.width/832),round(425*self.height/480)),item['text'],font=self.font,fill=(238,221,25),anchor='ls')
        return cv2.cvtColor(np.array(image),cv2.COLOR_RGB2BGR)
