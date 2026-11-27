"""Resolve the previous adopted shot, not an unadopted preview."""
import subprocess
from PIL import Image, ImageOps
from fastapi import HTTPException

def source(project, shot_id):
    from . import vibe_preview as p
    record=p._read_json(p._safe(project,project/'record.json',file=True),32*1024**2)
    shots=record.get('shots',[])
    index=next((i for i,s in enumerate(shots) if s['id']==shot_id),-1)
    if index<0:raise HTTPException(404,'镜头不存在')
    if index==0:return {'first_shot':True},None
    previous=shots[index-1]
    video=previous.get('kind')=='video'
    relative=previous.get('video' if video else 'image')
    if not relative or previous.get('video_status' if video else 'image_status')!='completed' or previous.get('vibe_reserved'):
        raise HTTPException(409,'上一镜尚无可用于衔接的已完成画面，请先完成或采用上一镜；不会用未采用预览冒充正式画面')
    path=p._safe(project,project/relative,file=True)
    return dict(shot_id=previous['id'],kind='video' if video else 'static',
                duration=previous.get('duration'),sha256=p._stream_hash(path,512*1024**2)),path

def validate(project,shot_id,dependency):
    if dependency is None:
        return
    current = source(project,shot_id)[0]
    if current != dependency:
        from . import vibe_preview as p
        record = p._read_json(p._safe(project,project/'record.json',file=True),32*1024**2)
        shots = record.get('shots', [])
        index = next((i for i, shot in enumerate(shots) if shot.get('id') == shot_id), -1)
        target = f'第 {index+1:02d} 镜' if index >= 0 else f'镜头 {shot_id}'
        previous = f'第 {index:02d} 镜' if index > 0 else '上一镜'
        if current.get('shot_id') != dependency.get('shot_id') or current.get('first_shot') != dependency.get('first_shot'):
            reason = '前序镜头顺序已变化'
        else:
            changes = []
            if current.get('kind') != dependency.get('kind') or current.get('sha256') != dependency.get('sha256'):
                changes.append('采用画面')
            if current.get('duration') != dependency.get('duration'):
                changes.append('时长')
            reason = f'{previous}的{"及".join(changes) or "转场依赖"}已变化'
        raise HTTPException(409,
            f'{target}入场转场已失效：{reason}。请在{target}按原转场样式和时长重新生成本地预览并采用，再导出；'
            '无需重跑云端模型，已有素材和旧版本保留')

def extract(project,shot_id,destination,size,dependency):
    from .pipeline import ffmpeg_binary
    from .video_export import _video_duration
    current,path=source(project,shot_id)
    if current!=dependency:raise HTTPException(409,'上一镜已变化，请重新预览转场')
    if path is None:return None
    if current['kind']=='video':
        length=_video_duration(path)
        at=max(0,min(length,float(current['duration']))-1/30)
        subprocess.run([ffmpeg_binary(),'-v','error','-nostdin','-ss',str(at),'-i',str(path),'-frames:v','1','-y',str(destination)],
            stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.PIPE,check=True,timeout=30,
            creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
        path=destination
    with Image.open(path) as image:
        ImageOps.fit(image.convert('RGB'),size,method=Image.Resampling.LANCZOS).save(destination)
    return destination
