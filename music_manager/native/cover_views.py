"""Authenticated album-cover display; no remote requests or media changes."""
import hashlib
import os
import stat
import subprocess
from django.contrib.auth.decorators import login_required
from django.http import HttpResponse, HttpResponseNotModified
from django.views.decorators.http import require_safe
from .configuration import effective
from .models import Edition
from . import artwork, cover_metrics

PLACEHOLDER = b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 96 96"><rect width="96" height="96" rx="6" fill="#777"/><circle cx="48" cy="48" r="31" fill="#333"/><circle cx="48" cy="48" r="12" fill="#aaa"/><circle cx="48" cy="48" r="4" fill="#333"/></svg>'


def placeholder(reason='unverified'):
    cover_metrics.count(reason)
    response=HttpResponse(PLACEHOLDER,content_type='image/svg+xml')
    response['Cache-Control']='private, no-store'
    response['X-Content-Type-Options']='nosniff'
    return response


@login_required
@require_safe
def cover(request,pk):
    edition=Edition.objects.only('provenance').filter(pk=pk).first()
    if not edition:return placeholder('missing_edition')
    size=640 if request.GET.get('size')=='large' else 160
    try:
        config=effective()
        path=artwork.cover_path(edition,config)
        if path is None:return placeholder('missing_path')
        record=artwork.master_record(edition,config,path,display_only=True)
        # Render only recorded previously validated bytes, never arbitrary files.
        with os.fdopen(os.open(path,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK),'rb') as source:
            st=os.fstat(source.fileno())
            if not stat.S_ISREG(st.st_mode) or not 0<st.st_size<=artwork.MAX_IMAGE:return placeholder()
            body=source.read(artwork.MAX_IMAGE+1)
        if len(body)!=st.st_size or hashlib.sha256(body).hexdigest()!=record.sha256:return placeholder('changed')
        if body.startswith(b'\xff\xd8\xff'):fmt='mjpeg'
        elif body.startswith(b'\x89PNG\r\n\x1a\n'):fmt='png_pipe'
        else:return placeholder('unsupported')
        etag='"cover-'+record.sha256+'-'+str(size)+'-v1"'
        if request.headers.get('If-None-Match')==etag:
            response=HttpResponseNotModified()
        else:
            result=subprocess.run(['ffmpeg','-nostdin','-v','error','-xerror','-protocol_whitelist','pipe',
                '-f',fmt,'-i','pipe:0','-map','0:v:0','-frames:v','1',
                '-vf',f'scale={size}:{size}:force_original_aspect_ratio=decrease',
                '-map_metadata','-1','-c:v','mjpeg','-threads','1','-f','image2pipe','pipe:1'],
                input=body,capture_output=True,timeout=15,check=True)
            if not result.stdout.startswith(b'\xff\xd8\xff'):return placeholder('render_failed')
            response=HttpResponse(result.stdout,content_type='image/jpeg')
        cover_metrics.count('unchanged' if response.status_code==304 else 'jpeg')
        response['ETag']=etag
        response['Cache-Control']='private, no-cache'
        response['X-Content-Type-Options']='nosniff'
        return response
    except subprocess.SubprocessError:
        return placeholder('render_failed')
    except OSError:
        return placeholder('read_failed')
    except ValueError:
        return placeholder()
