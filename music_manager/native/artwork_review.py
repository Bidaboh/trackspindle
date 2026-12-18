"""Staff artwork preferences and explicit recovery of recorded folder installs."""
import hashlib
import json
import os

from django.contrib.auth.decorators import login_required
from django.core import signing
from django.http import HttpResponseForbidden
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods, require_POST

from . import artwork, retention, providers
from .catalog_views import maintenance
from .configuration import effective
from .models import Edition, Location, MaintenanceEvent

SALT='native.artwork.review'


def context(edition,actor,lock=False):
    try:mid=artwork.release_id(edition)
    except ValueError:mid=None
    cached=artwork.stored_index(mid,lock=lock) if mid else None
    choices=cached.response['choices'] if cached else []
    decision=edition.provenance.get('artwork_review',{})
    choice=decision.get('choice','automatic')
    if choice not in ('automatic','local','embedded','upload') and (not mid or decision.get('release')!=mid):
        choice=None
    # Bind the form to both the current decision and exact approved renditions.
    digest=hashlib.sha256(json.dumps([decision,choices],sort_keys=True).encode()).hexdigest()
    state=[str(edition.pk),str(actor),mid,digest]
    return {'mid':mid,'choice':choice,'choices':choices,'state':state,
            'expires':cached.expires_at if cached else None,
            'stale':choice not in ('automatic','local','embedded','upload') and not any(c['image_id']==choice for c in choices)}


def decide(request,pk):
    state=signing.loads(request.POST.get('token',''),salt=SALT,max_age=900)
    choice=request.POST.get('choice')
    with maintenance():
        edition=get_object_or_404(Edition.objects.select_for_update(),pk=pk)
        current=context(edition,request.user.pk,lock=True)
        if state!=current['state']:
            raise ValueError('The edition, saved decision or candidates changed. Review the latest list.')
        if choice=='upload':
            if current['choice']!='upload':
                raise ValueError('Use the upload form to select an image from your computer.')
            # The uploaded digest and provenance must not be replaced by
            # an ordinary preference form lacking image bytes.
            return
        embedded = choice == 'embedded' and edition.local_state
        if not embedded and choice not in ('automatic','local') and not any(c['image_id']==choice for c in current['choices']):
            raise ValueError('Select an available artwork option.')
        previous=edition.provenance.get('artwork_review',{})
        decision={'choice':choice,'release':current['mid'],'actor':request.user.pk}
        if embedded:
            from uuid import UUID
            track = UUID(request.POST.get('placement','').strip())
            matches = list(Location.objects.filter(track_id=track, track__edition=edition,
                role='jellyfin', root=effective()['JELLYFIN_MUSIC_LIBRARY_DIRECTORY_PATH'],
                present=True, managed=True, asset__isnull=False)[:2])
            if len(matches) != 1:
                raise ValueError('Choose a placement with one managed Jellyfin copy in this edition.')
            loc = matches[0]
            decision.update(location=str(loc.pk), asset=str(loc.asset_id), placement=str(track))
            edition.publication_dirty = True
        event=MaintenanceEvent.objects.create(kind='artwork_review',state='done',
            details={'edition':str(pk),'previous':previous,**decision})
        edition.provenance={**edition.provenance,'artwork_review':{**decision,'event':event.pk}}
        if choice=='local':edition.artwork_retry_at=None
        edition.save(update_fields=['provenance','artwork_retry_at','publication_dirty'])


INSTALL_SALT='native.artwork.install'


def install_state(row,actor):
    digest=hashlib.sha256(json.dumps(row.details,sort_keys=True).encode()).hexdigest()
    return [row.pk,row.state,digest,str(actor)]


def recover(request,pk):
    state=signing.loads(request.POST.get('attempt',''),salt=INSTALL_SALT,max_age=900)
    closing=request.POST['action']=='close'
    if getattr(request, 'confirmed_action', None)!=('CLOSE' if closing else 'RECOVER'):
        raise ValueError('Review and confirm the selected action.')
    # Keep the path lock across I/O. Only admission and the audit record
    # need the control transaction. The existing recovery gate blocks resume.
    with retention.resource_lock('native-discovery-settings'):
        with maintenance():
            edition=get_object_or_404(Edition,pk=pk)
            row=artwork.open_installs(edition).select_for_update().first()
            if not row or state!=install_state(row,request.user.pk):
                raise ValueError('The installation changed. Review the current attempt.')
            if closing:
                row.state='closed'
                row.details={**row.details,'closed_by':request.user.pk}
                row.save(update_fields=['state','details','updated_at'])
                return 'Attempt closed. No files were changed or claimed.'
            if row.state=='staging':
                raise ValueError('Incomplete staging cannot be installed.')
            event=MaintenanceEvent.objects.create(kind='recovery_cleanup',state='running',
                details={'kind':'folder_cover','attempt':row.pk,'actor':request.user.pk})
        try:
            config=effective()
            if not config['MEDIA_WRITE_ENABLED']:
                raise artwork.ProtectedCover('Media writes are disabled.')
            path=artwork.cover_path(edition,config)
            if path is None:raise artwork.ProtectedCover('The Jellyfin album directory is unavailable.')
            with retention.resource_lock('native-destination:'+str(path)):
                artwork.complete_install(row,edition,config,path)
        except Exception:
            event.state='failed'
            raise
        else:
            event.state='done'
            return 'Folder cover installation and cleanup completed.'
        finally:
            event.save(update_fields=['state','updated_at'])


def install_upload(request,pk):
    state=signing.loads(request.POST.get('token',''),salt=SALT,max_age=900)
    if set(request.FILES)!={'cover'} or len(request.FILES.getlist('cover'))!=1:
        raise ValueError('Choose exactly one image from your computer.')
    uploaded=request.FILES['cover']
    if not 0<uploaded.size<=artwork.MAX_IMAGE:
        raise ValueError('Choose an image no larger than 25 MiB.')
    data=uploaded.read(artwork.MAX_IMAGE+1)
    if len(data)!=uploaded.size:
        raise ValueError('The image upload did not complete.')
    # Never use the browser filename or MIME type as evidence or a path.
    picture=artwork.embedded_art.picture(data)
    data=artwork.folder_jpeg(picture)
    digest=hashlib.sha256(data).hexdigest()
    with retention.resource_lock('native-discovery-settings'):
        # Match the existing artwork maintenance admission and recovery
        # gate. Decode and write outside the short Control transaction.
        with maintenance():
            edition=get_object_or_404(Edition.objects.select_for_update(),pk=pk)
            current=context(edition,request.user.pk,lock=True)
            if state!=current['state']:
                raise ValueError('The edition or preference changed. Reopen Review artwork.')
            config=effective()
            path=artwork.cover_path(edition,config)
            if not artwork.can_install(edition,config,path):
                raise ValueError('Media writes and a managed Jellyfin track in this album are required.')
            if artwork.open_installs(edition).exists():
                raise ValueError('Finish or close the outstanding cover installation first.')
            if os.path.lexists(path):
                raise ValueError('A folder cover already exists. It cannot be overwritten.')
            previous=edition.provenance.get('artwork_review',{})
            decision={'choice':'upload','release':current['mid'],'actor':request.user.pk,'sha256':digest}
            audit=MaintenanceEvent.objects.create(kind='artwork_review',state='done',
                details={'edition':str(pk),'previous':previous,**decision})
            edition.provenance={**edition.provenance,'artwork_review':{**decision,'event':audit.pk}}
            edition.artwork_retry_at=None
            edition.save(update_fields=['provenance','artwork_retry_at'])
            # Blocks resume while the web request performs the file install.
            # Supervisor recovers this gate on restart, and cover_install
            # independently journals the temporary file and installation.
            event=MaintenanceEvent.objects.create(kind='recovery_cleanup',state='running',
                details={'kind':'folder_cover_upload','edition':str(pk),'actor':request.user.pk,'decision':audit.pk})
        try:
            with retention.resource_lock('native-destination:'+str(path)):
                artwork.stage_install(edition,config,path,data)
        except Exception:
            event.state='failed'
            raise
        else:
            event.state='done'
        finally:
            event.save(update_fields=['state','updated_at'])


@login_required
@never_cache
@require_POST
def upload_cover(request,pk):
    if not request.user.is_staff:return HttpResponseForbidden()
    try:
        install_upload(request,pk)
    except signing.BadSignature:
        error='The upload form expired. Reopen Review artwork and choose the image again.'
    except ValueError as exc:
        error=str(exc)
    except OSError:
        error='Could not install the uploaded cover. Check folder permissions and outstanding cover installations.'
    else:
        request.session['cover_notice']=[str(pk),'Uploaded front installed in the Jellyfin album folder. Existing audio files were not changed.']
        return redirect('artwork-review',pk=pk)
    request.session['cover_error']=[str(pk),error]
    return redirect('artwork-review',pk=pk)


@login_required
@never_cache
@require_http_methods(['GET','POST'])
def review(request,pk):
    if not request.user.is_staff:return HttpResponseForbidden()
    edition=get_object_or_404(Edition,pk=pk)
    config=effective()
    upload_error=request.session.pop('cover_error',None)
    error=upload_error[1] if upload_error and upload_error[0]==str(pk) else ''
    if request.method=='POST':
        if request.POST.get('action') in ('recover','close'):
            try:
                request.session['cover_notice']=[str(pk),recover(request,pk)]
                return redirect('artwork-review',pk=pk)
            except signing.BadSignature:error='The installation form expired. Review the current attempt.'
            except (OSError,KeyError,TypeError):error='Could not complete recovery safely. Check the folder and permissions.'
            except ValueError as exc:error=str(exc)
        elif request.POST.get('action')=='lookup':
            try:
                mid=artwork.release_id(edition)
                artwork.cached_index(mid,config,refresh=True)
                return redirect('artwork-review',pk=pk)
            except providers.ProviderWait:
                error='Cover Art Archive requested a delay. Check System for the next request time. Cached choices may still appear.'
            except (OSError,ValueError,TypeError,KeyError):
                error='Could not refresh approved fronts. Check the release mapping and provider status on System. Previously cached results may still appear.'
        elif request.POST.get('action')=='save':
            try:
                decide(request,pk)
                request.session['artwork_saved']=str(pk)
                return redirect('artwork-review',pk=pk)
            except signing.BadSignature:
                error='The review form expired or is invalid. Review the current choices again.'
            except ValueError as exc:
                error=str(exc)
        else:error='Unknown artwork action.'
        edition.refresh_from_db()
    info=context(edition,request.user.pk)
    upload_ready=False
    has_cover=False
    uploaded_current=False
    upload_reason='A managed Jellyfin track and writable media are required before uploading.'
    pending=artwork.open_installs(edition).first()
    try:
        path=artwork.cover_path(edition,config)
        pic=artwork.managed_picture(edition,config,path)
        has_cover=bool(pic)
        uploaded_current=bool(pic and hashlib.sha256(pic['data']).hexdigest()==edition.provenance.get('artwork_review',{}).get('sha256'))
        folder='Verified manager-installed cover' if pic else 'No installed folder cover found'
        if path is not None and os.path.lexists(path):
            upload_reason='An existing folder cover is protected from replacement.'
        elif pending:
            upload_reason='Finish or close the outstanding cover installation before uploading.'
        elif artwork.can_install(edition,config,path):
            upload_ready=True
            upload_reason=''
    except artwork.ProtectedCover as exc:folder=str(exc);upload_reason='An existing cover or directory is protected.'
    except (OSError,ValueError):folder='Could not inspect the folder cover safely.'
    notice=request.session.pop('cover_notice',None)
    return render(request,'native/artwork_review.html',{**info,'edition':edition,'section':'albums',
        'pending':pending,'notice':notice[1] if notice and notice[0]==str(pk) else '',
        'attempt':signing.dumps(install_state(pending,request.user.pk),salt=INSTALL_SALT) if pending else '',
        'folder':folder,'upload_ready':upload_ready,'upload_reason':upload_reason,'has_cover':has_cover,'uploaded_current':uploaded_current,'error':error,'saved':request.session.pop('artwork_saved',None)==str(pk),
        'token':signing.dumps(info['state'],salt=SALT),
        'history':MaintenanceEvent.objects.filter(kind='artwork_review',details__edition=str(pk)).order_by('-pk')[:5]})
