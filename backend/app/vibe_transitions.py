"""Deterministic local entrance transitions; never generate or redraw content."""
import math
from typing import Literal
from PIL import Image
from pydantic import BaseModel, ConfigDict, Field

TransitionName = Literal['layered','brush','pencil','dissolve','black','white','left','right','up','down']

class Entrance(BaseModel):
    model_config = ConfigDict(extra='forbid')
    kind: TransitionName = 'layered'
    seconds: float = Field(default=.8, ge=.1, le=3, allow_inf_nan=False)

def composite(previous, current, progress, kind):
    p=max(0.,min(1.,progress))
    if p>=1:return current
    if p<=0:return previous.copy()
    w,h=current.size
    if kind in ('layered','dissolve'):
        return Image.blend(previous,current,p)
    if kind in ('black','white'):
        flash=Image.new('RGB',current.size,'black' if kind=='black' else 'white')
        return Image.blend(previous,flash,p*2) if p<.5 else Image.blend(flash,current,(p-.5)*2)
    if kind in ('left','right','up','down'):
        frame=previous.copy()
        dx=round(w*(1-p)) * (-1 if kind=='left' else 1) if kind in ('left','right') else 0
        dy=round(h*(1-p)) * (-1 if kind=='up' else 1) if kind in ('up','down') else 0
        frame.paste(current,(dx,dy))
        return frame
    # Painterly brush / fine pencil reveal, the same look as the 图文 transitions.
    from .illustrated_transitions import transition_mask
    return Image.composite(current, previous, transition_mask(kind, w, h, p))

def prioritize_entrance(motions, elements, rows, duration):
    """At least 60% of layers AND their area settles by one second."""
    areas={e['asset_id']:max(0,(e['box'][2]-e['box'][0])*(e['box'][3]-e['box'][1])) for e in elements}
    ordered=sorted(motions,key=lambda m:areas.get(m['asset_id'],0),reverse=True)
    target=sum(areas.values())*.6;covered=0;chosen=[]
    for motion in ordered:
        chosen.append(motion);covered+=areas.get(motion['asset_id'],0)
        if len(chosen)>=math.ceil(len(motions)*.6) and covered>=target:break
    finish=min(1.,duration*.8)
    for index,m in enumerate(chosen):
        seconds=min(float(m.get('seconds',.55)),finish*.75)
        at=(finish-seconds)*index/max(1,len(chosen)-1)
        m.update(cue=rows[0]['slide_id'],delay=round(at-rows[0]['at'],4),seconds=round(seconds,4))
        m.pop('settle',None)
    return motions
