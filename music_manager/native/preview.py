"""Authenticated, read-only browser audio previews with single byte ranges."""
import mimetypes
import re
from django.http import FileResponse,HttpResponse,StreamingHttpResponse

def audio(request,path):
    size=path.stat().st_size
    mime={'.flac':'audio/flac','.mp3':'audio/mpeg','.m4a':'audio/mp4','.aac':'audio/aac',
          '.wav':'audio/wav','.wave':'audio/wav','.aiff':'audio/aiff','.aif':'audio/aiff',
          '.ogg':'audio/ogg','.oga':'audio/ogg','.opus':'audio/ogg'}.get(path.suffix.casefold(),mimetypes.guess_type(path.name)[0] or 'application/octet-stream')
    value=request.headers.get('Range')
    if not value:
        response=FileResponse(path.open('rb'),content_type=mime)
    else:
        m=re.fullmatch(r'bytes=(\d*)-(\d*)',value)
        start,end=0,size-1
        try:
            if not m or size==0 or not (m[1] or m[2]):raise ValueError()
            if m[1]:
                start=int(m[1]);end=min(end,int(m[2])) if m[2] else end
            else:
                suffix=int(m[2])
                if suffix<=0:raise ValueError()
                start=max(0,size-suffix)
            if start>=size or end<start:raise ValueError()
        except ValueError:
            response=HttpResponse(status=416)
            response['Content-Range']=f'bytes */{size}'
            response['Accept-Ranges']='bytes'
            return response
        def chunks():
            with path.open('rb') as stream:
                stream.seek(start)
                left=end-start+1
                while left:
                    chunk=stream.read(min(left,256*1024))
                    if not chunk:break
                    left-=len(chunk)
                    yield chunk
        response=StreamingHttpResponse(chunks(),status=206,content_type=mime)
        response['Content-Length']=str(end-start+1)
        response['Content-Range']=f'bytes {start}-{end}/{size}'
    response['Accept-Ranges']='bytes'
    response['Cache-Control']='private, no-store'
    response['X-Content-Type-Options']='nosniff'
    return response

def fallback(request,path,config):
    """Bounded browser-compatible preview. No permanent derivative or source edits.
    A temporary MP3 is decoded from the first 90 seconds, not a full-track
    replacement. A web-process semaphore limits simultaneous encodes.
    """
    import os
    import subprocess
    import tempfile
    import threading
    from .space import require,InsufficientSpace
    from pathlib import Path
    if not _preview_slots.acquire(blocking=False):
        return HttpResponse('Preview encoder busy; try again shortly',status=503)
    try:
        require(Path(tempfile.gettempdir()),4*1024*1024,config)
        with tempfile.TemporaryFile() as out:
            args=['ffmpeg','-nostdin','-v','error','-xerror','-protocol_whitelist','file,pipe','-i',str(path),
                  '-map','0:a:0','-vn','-sn','-dn','-t','90','-ac','2','-ar','44100','-c:a','libmp3lame','-b:a','128k','-f','mp3','pipe:1']
            subprocess.run(args,stdout=out,stderr=subprocess.DEVNULL,timeout=45,check=True)
            out.seek(0)
            body=out.read(4*1024*1024+1)
        if not body or len(body)>4*1024*1024:
            return HttpResponse('Preview unavailable',status=409)
        response=HttpResponse(body,content_type='audio/mpeg')
        response['Cache-Control']='private, no-store'
        response['X-Content-Type-Options']='nosniff'
        return response
    except (OSError,subprocess.SubprocessError,InsufficientSpace):
        return HttpResponse('Unable to decode preview',status=409)
    finally:
        _preview_slots.release()

import threading
_preview_slots=threading.BoundedSemaphore(1)
