"""Authenticated album-cover display; no remote requests or media changes."""
import hashlib
import os
import stat
import subprocess
from django.contrib.auth.decorators import login_required
from django.http import HttpResponse, HttpResponseNotModified
from django.views.decorators.http import require_safe
from .configuration import effective
from .models import Artwork, Location
from . import artwork, retention

PLACEHOLDER = b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 96 96"><rect width="96" height="96" rx="6" fill="#777"/><circle cx="48" cy="48" r="31" fill="#333"/><circle cx="48" cy="48" r="12" fill="#aaa"/><circle cx="48" cy="48" r="4" fill="#333"/></svg>'


def placeholder():
    response=HttpResponse(PLACEHOLDER,content_type='image/svg+xml')
    response['Cache-Control']='private, no-store'
    response['X-Content-Type-Options']='nosniff'
    return response


@login_required
@require_safe
def cover(request,pk):
    record=Artwork.objects.filter(edition_id=pk).order_by('-pk').first()
    if not record:return placeholder()
    size=640 if request.GET.get('size')=='large' else 160
    try:
        root=retention.role_root(effective(),'jellyfin')
        path=retention.safe_path(root,record.relative_path)
        if path.name!='cover.jpg' or path.parent==root:return placeholder()
        prefix=str(path.parent.relative_to(root))+'/'
        locations=Location.objects.filter(role='jellyfin',root=str(root),present=True,
                    relative_path__startswith=prefix,track__isnull=False)
        if not locations.filter(track__edition_id=pk).exists() or locations.exclude(track__edition_id=pk).exists():
            return placeholder()
        # Render only recorded previously validated bytes, never arbitrary files.
        with os.fdopen(os.open(path,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK),'rb') as source:
            st=os.fstat(source.fileno())
            if not stat.S_ISREG(st.st_mode) or not 0<st.st_size<=artwork.MAX_IMAGE:return placeholder()
            body=source.read(artwork.MAX_IMAGE+1)
        if len(body)!=st.st_size or hashlib.sha256(body).hexdigest()!=record.sha256:return placeholder()
        if body.startswith(b'\xff\xd8\xff'):fmt='mjpeg'
        elif body.startswith(b'\x89PNG\r\n\x1a\n'):fmt='png_pipe'
        else:return placeholder()
        etag='"cover-'+record.sha256+'-'+str(size)+'-v1"'
        if request.headers.get('If-None-Match')==etag:
            response=HttpResponseNotModified()
        else:
            result=subprocess.run(['ffmpeg','-nostdin','-v','error','-xerror','-protocol_whitelist','pipe',
                '-f',fmt,'-i','pipe:0','-map','0:v:0','-frames:v','1',
                '-vf',f'scale={size}:{size}:force_original_aspect_ratio=decrease',
                '-map_metadata','-1','-c:v','mjpeg','-threads','1','-f','image2pipe','pipe:1'],
                input=body,capture_output=True,timeout=15,check=True)
            if not result.stdout.startswith(b'\xff\xd8\xff'):return placeholder()
            response=HttpResponse(result.stdout,content_type='image/jpeg')
        response['ETag']=etag
        response['Cache-Control']='private, no-cache'
        response['X-Content-Type-Options']='nosniff'
        return response
    except (OSError,ValueError,subprocess.SubprocessError):
        return placeholder()
