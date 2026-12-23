"""Exact-release Cover Art Archive, with a single master in Jellyfin."""
import hashlib
from . import space
import json
import os
import re
import io
import uuid
import stat
import struct
import time
from pathlib import Path
from urllib.parse import urlsplit,urlunsplit
from urllib.request import Request,HTTPRedirectHandler,build_opener
from django.db import connections, transaction
from django.utils import timezone
from datetime import timedelta
from urllib.error import HTTPError
from http.client import HTTPException
from PIL import Image
from .models import Artwork, Location, ProviderCache, MaintenanceEvent
from .archive_io import sync_folder
from . import retention, embedded_art, providers

MAX_IMAGE=25*1024*1024
MAX_INDEX=2*1024*1024
UA='MusicManager/0.3 (https://github.com/Bidaboh/music-manager)'

def require(ok,message):
    if not ok:
        raise ValueError(message)

def approved_url(url):
    u=urlsplit(url); host=u.hostname or ''
    require(u.scheme in ('http','https') and not u.username and not u.password and u.port in (None,443) and not u.fragment and (host=='coverartarchive.org' or host=='archive.org' or host.endswith('.archive.org')),'Unexpected artwork URL')
    return urlunsplit(('https',u.netloc,u.path,u.query,''))

class Redirect(HTTPRedirectHandler):
    def redirect_request(self,req,fp,code,msg,headers,newurl):
        return super().redirect_request(req,fp,code,msg,headers,approved_url(newurl))

def fetch(url,limit,accept,timeout=30):
    url=approved_url(url);opener=build_opener(Redirect())
    with opener.open(Request(url,headers={'User-Agent':UA,'Accept':accept,'Accept-Encoding':'identity'}),timeout=timeout) as r:
        final=approved_url(r.geturl());require(urlsplit(r.geturl()).scheme=='https','Non-HTTPS response')
        size=r.headers.get('Content-Length');require(size is None or 0<=int(size)<=limit,'Response too large')
        chunks=[];n=0;deadline=time.monotonic()+90
        while True:
            require(time.monotonic()<deadline,'Download exceeded time budget')
            block=r.read(min(65536,limit+1-n))
            if not block:break
            n+=len(block);require(n<=limit,'Response too large');chunks.append(block)
        require(size is None or n==int(size),'Incomplete response')
        return b''.join(chunks),final

def fronts(index,mid):
    require(isinstance(index,dict) and index.get('release') in (
        'http://musicbrainz.org/release/'+mid,'https://musicbrainz.org/release/'+mid),'CAA release mismatch')
    require(isinstance(index.get('images'),list),'Invalid artwork index')
    approved={}
    for entry in index['images']:
        require(isinstance(entry,dict),'Invalid image entry')
        if entry.get('front') is not True or entry.get('approved') is not True:continue
        require(isinstance(entry.get('types'),list) and 'Front' in entry['types'],'Inconsistent artwork role')
        item=rendition(entry,mid)
        require(item['image_id'] not in approved,'Competing image identifiers')
        approved[item['image_id']]=item
    return list(approved.values())


def approved_thumbnail(value,mid,image_id):
    candidate=approved_url(value)
    u=urlsplit(candidate)
    require(u.hostname=='coverartarchive.org' and not u.query and
            re.fullmatch('/release/'+mid+'/'+image_id+r'-(?:250|500|1200)(?:\.[A-Za-z0-9]+)?',u.path),
            'Unexpected exact-release thumbnail path')
    return candidate


def rendition(entry,mid):
    image_id=str(entry['id'])
    require(re.fullmatch(r'[0-9]+',image_id),'Invalid CAA image ID')
    url=approved_url(entry['image']);u=urlsplit(url)
    require(u.hostname=='coverartarchive.org' and not u.query and re.fullmatch('/release/'+mid+'/'+image_id+r'(?:\.[A-Za-z0-9]+)?',u.path),'Unexpected exact-release image path')
    thumbs=[]
    thumbnails=entry.get('thumbnails')
    if not isinstance(thumbnails,dict):thumbnails={}
    for key,value in thumbnails.items():
        if key not in ('250','500','1200') or not isinstance(value,str):continue
        try:thumbs.append(approved_thumbnail(value,mid,image_id))
        except (ValueError,TypeError):continue
    return {'image_id':image_id,'image_url':url,'thumbnails':sorted(set(thumbs))}

def cover_path(edition,config):
    root=retention.role_root(config,'jellyfin')
    loc=Location.objects.filter(track__edition=edition,role='jellyfin',root=str(root),present=True).order_by('-managed','pk').first()
    if not loc:return None
    relative=str(Path(loc.relative_path).parent/'cover.jpg')
    try:path=retention.safe_path(root,relative)
    except ValueError:
        raise ProtectedCover('Unsafe Jellyfin cover path. No file was replaced or distributed.') from None
    if path.parent==root or not path.parent.is_dir():return None
    prefix=str(Path(relative).parent)+'/'
    if Location.objects.filter(role='jellyfin',root=str(root),relative_path__startswith=prefix,present=True).exclude(track__edition=edition).exists():
        raise ProtectedCover('Jellyfin artwork directory has competing placements. Existing covers left untouched.')
    return path


class ProtectedCover(ValueError):
    """An existing path is not a verified manager-installed cover."""


MASTER_KIND='validated exact-edition front'


def read_cover(path,expected=None):
    if path is None:return None
    try:
        with os.fdopen(os.open(path,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK),'rb') as stream:
            before=os.fstat(stream.fileno())
            if not stat.S_ISREG(before.st_mode) or not 0<before.st_size<=MAX_IMAGE:return None
            data=stream.read(MAX_IMAGE+1)
            after=path.lstat()
            if (len(data)!=before.st_size or not os.path.samestat(before,after)
                    or before.st_mtime_ns!=after.st_mtime_ns):return None
        if expected and hashlib.sha256(data).hexdigest()!=expected:return None
        return embedded_art.picture(data)
    except (OSError,ValueError,TypeError,EOFError,SyntaxError,struct.error,Image.DecompressionBombError,Image.DecompressionBombWarning):
        return None


def managed_picture(edition,config,path):
    if path is None or not os.path.lexists(path):return None
    root=retention.role_root(config,'jellyfin')
    relative=str(path.relative_to(root))
    record=Artwork.objects.filter(edition=edition,relative_path=relative,
                                  source__kind=MASTER_KIND).order_by('-pk').first()
    if not record or record.source.get('root',str(root))!=str(root):
        raise ProtectedCover('Existing Jellyfin cover has no matching installation record. Left untouched and excluded from distribution.')
    pic=read_cover(path,record.sha256)
    if not pic or pic['mime']!='image/jpeg' or hashlib.sha256(pic['data']).hexdigest()!=record.sha256:
        raise ProtectedCover('Recorded Jellyfin cover changed or needs privacy cleanup. Existing file left untouched.')
    return pic


def index_key(mid):
    return hashlib.sha256(('caa-approved-fronts-v2:'+mid).encode()).hexdigest()


def release_id(edition):
    from .enrichment import unique_id
    return unique_id('edition',edition.pk)


def stored_index(mid,lock=False):
    rows=ProviderCache.objects.filter(pk=index_key(mid),provider='coverartarchive',expires_at__gt=timezone.now())
    if lock:rows=rows.select_for_update()
    cached=rows.first()
    if cached is None:return None
    # Cached choices also feed staff review and signed preference checks.
    # Recheck exact edition, approved host and image identity on every use.
    try:
        choices=cached.response['choices']
        if not isinstance(choices,list):return None
        seen=set()
        for choice in choices:
            image_id=choice['image_id']
            if not isinstance(image_id,str) or image_id in seen:return None
            seen.add(image_id)
            thumbs=choice['thumbnails']
            if not isinstance(thumbs,list) or len(thumbs)>3:return None
            checked=rendition({'id':image_id,'image':choice['image_url']},mid)
            checked['thumbnails']=sorted({approved_thumbnail(url,mid,image_id) for url in thumbs})
            if checked!=choice:return None
    except (TypeError,ValueError,KeyError,AttributeError,UnicodeError):
        return None
    return cached


def paced(url,limit,accept,config,interactive=False):
    while (delay:=providers.reserve('coverartarchive',1))>0:
        if interactive:raise ValueError('Provider is pacing requests')
        connections.close_all()
        with space.activity('Waiting for Cover Art Archive pacing'):
            time.sleep(min(delay,5))
    connections.close_all()
    try:
        return fetch(url,limit,accept,config['PROVIDER_REQUEST_TIMEOUT_SECONDS'])
    except HTTPError as exc:
        exc.close()
        providers.http_failure('coverartarchive',exc)
        raise
    except (OSError,HTTPException,ValueError):
        providers.observe('coverartarchive','unavailable')
        raise OSError('Cover Art Archive unavailable.') from None


def cached_index(mid,config,refresh=False):
    cached=stored_index(mid)
    if not refresh:
        providers.cache_probe('coverartarchive', cached is not None)
    if cached and not refresh:return cached.response
    try:
        body,_=paced('https://coverartarchive.org/release/'+mid,MAX_INDEX,'application/json',config,refresh)
    except HTTPError as exc:
        if exc.code!=404:raise
        choices=[]
    else:
        try:choices=fronts(json.loads(body),mid)
        except (TypeError,KeyError,AttributeError,ValueError):
            providers.observe('coverartarchive','invalid response')
            raise ValueError('Invalid approved artwork index') from None
        providers.observe('coverartarchive','ok')
    result={'choices':choices}
    ttl=config['PROVIDER_CACHE_TTL_SECONDS']
    ProviderCache.objects.update_or_create(pk=index_key(mid),defaults={'provider':'coverartarchive','response':result,
        'expires_at':timezone.now()+timedelta(seconds=ttl if choices else min(86400,ttl))})
    return result


LOCAL_ONLY='Remote artwork disabled for this edition'
CHANGED_RELEASE='Artwork choice needs review after a release change'
STALE_FRONT='Reviewed front no longer approved or available'
MULTIPLE_FRONTS='Multiple approved fronts. Review artwork on the album page.'


def select(choices,choice):
    if choice!='automatic':
        selected=next((q for q in choices if q['image_id']==choice),None)
        return selected,'Reviewed front' if selected else STALE_FRONT
    if len(choices)>1:return None,MULTIPLE_FRONTS
    if not choices:return None,'No approved front'
    return choices[0],'Approved front'


# Per-worker one-edition bounded transient cache, no separate artwork store.
_candidate_cache={}
def local_front(edition, config, decision):
    from . import portable_tags
    from .discovery import checked_path
    loc = Location.objects.filter(pk=decision['location'], role='jellyfin', managed=True, present=True,
        asset_id=decision['asset'], track_id=decision['placement'], track__edition=edition).select_related('asset').first()
    if not loc:
        raise ValueError('Selected Jellyfin copy is unavailable')
    path = checked_path(loc, config)
    if retention.digest(path) != loc.asset.sha256:
        raise ValueError('Selected Jellyfin copy changed')
    fronts = [p for p in portable_tags.pictures(path) if embedded_art.kind(p)=='front']
    if len(fronts) != 1 or retention.digest(path) != loc.asset.sha256:
        raise ValueError('Expected one unchanged front cover')
    return embedded_art.clean(fronts[0])


def install_reference(edition):
    decision = edition.provenance.get('artwork_review', {})
    if decision.get('choice') == 'upload':
        digest=decision.get('sha256','')
        require(isinstance(digest,str) and re.fullmatch('[0-9a-f]{64}',digest),'Invalid uploaded cover reference')
        return 'upload:'+str(edition.pk)+':'+digest
    if edition.local_state and decision.get('choice') == 'embedded':
        return 'local:' + str(edition.pk) + ':' + decision['asset']
    return release_id(edition)


def candidates(edition,config,*,remote=True,targets=False):
    result=[];status='unavailable'
    try:
        path=cover_path(edition,config)
        cover=managed_picture(edition,config,path)
        if cover:result.append(cover);status='verified Jellyfin cover'
    except ProtectedCover as exc:
        status=str(exc)
    except (OSError,ValueError,Image.DecompressionBombError,Image.DecompressionBombWarning,EOFError,SyntaxError,AttributeError,struct.error):
        path=None
    decision=edition.provenance.get('artwork_review',{})
    choice=decision.get('choice','automatic')
    if choice=='upload':
        # Explicit staff selection never falls back to a different front.
        if result and hashlib.sha256(result[0]['data']).hexdigest()==decision.get('sha256'):
            return result,'Staff-uploaded front'
        return [],'Selected uploaded front unavailable. Review artwork.'
    if edition.local_state:
        if result or choice != 'embedded':
            return result, status if result else LOCAL_ONLY
        try:
            return [local_front(edition, config, decision)], 'Verified local front'
        except (OSError, ValueError, RuntimeError, KeyError, TypeError):
            return [], 'Selected local front unavailable. Check the managed copy and embedded front.'
    if not remote:
        if choice not in ('local','automatic'):
            return [],status+'. The reviewed remote image is excluded from this local comparison.'
        return result,status
    if choice=='local':return result,LOCAL_ONLY
    if result and not targets and choice=='automatic':return result,status
    if choice!='automatic':result=[]
    try:mid=release_id(edition)
    except ValueError:return result,CHANGED_RELEASE if choice!='automatic' else 'No unique accepted MusicBrainz release'
    if choice!='automatic' and decision.get('release')!=mid:return [],CHANGED_RELEASE
    now=time.monotonic()
    try:
        index=cached_index(mid,config)
        selected,status=select(index['choices'],choice)
        if not selected:return result,status
        cache_key=(mid,targets,selected['image_id'],selected['image_url'],tuple(selected['thumbnails']))
        cached=_candidate_cache.get(cache_key)
        if cached and now-cached[0]<300:
            return result+cached[1],cached[2]
        downloaded=[]
        for url in [selected['image_url']]+(selected['thumbnails'] if targets else []):
            try:
                body,_=paced(url,MAX_IMAGE,'image/jpeg,image/png',config)
                try:pic=embedded_art.picture(body)
                except (OSError,ValueError,TypeError,Image.DecompressionBombError,Image.DecompressionBombWarning,
                        EOFError,SyntaxError,AttributeError,struct.error):
                    providers.observe('coverartarchive','invalid image')
                    continue
                providers.observe('coverartarchive','ok')
                downloaded.append(pic)
            except providers.ProviderWait:
                if not downloaded:return result,'Cover Art Archive requested a delay. See System.'
                break
            except (OSError,ValueError):continue
        if downloaded:status='staff-selected front' if choice!='automatic' else 'approved exact-release front'
        elif selected:status='approved front unavailable'
        _candidate_cache.clear()
        if downloaded and sum(len(q['data']) for q in downloaded)<=32*1024*1024:
            _candidate_cache[cache_key]=(now,downloaded,status)
        return result+downloaded,status
    except providers.ProviderWait:
        return result,'Cover Art Archive requested a delay. See System.'
    except (OSError,ValueError,TypeError,KeyError,Image.DecompressionBombError,Image.DecompressionBombWarning,EOFError,SyntaxError,AttributeError,struct.error):
        return result,'cover retrieval unavailable'


class FrontDecisionNeeded(ValueError):
    """A staff decision is required before another remote front can be used."""


def folder_outcome(edition,config,available=None,message=''):
    """Surface optional artwork issues without reversing completed audio work."""
    try:
        if master(edition,config,available):return {'status':'available'}
        return {'status':'unavailable','message':message or 'No eligible folder or approved front was available.'}
    except ProtectedCover as exc:
        return {'status':'protected','message':str(exc)}
    except FrontDecisionNeeded as exc:
        return {'status':'review artwork','message':str(exc)}
    except (OSError,ValueError):
        return {'status':'installation incomplete','message':'Check folder permissions and outstanding installations on System.'}


def open_installs(edition=None):
    rows=MaintenanceEvent.objects.filter(kind='cover_install',state__in=('staging','ready','recorded'))
    if edition is not None:rows=rows.filter(details__edition=str(edition.pk))
    return rows.order_by('pk')


def verified_stage(stage,details):
    try:info=stage.lstat()
    except FileNotFoundError:
        raise ProtectedCover('The recorded temporary cover is missing. No existing cover will be claimed.') from None
    if (not stat.S_ISREG(info.st_mode) or info.st_ino!=details.get('inode')
            or info.st_mtime_ns!=details.get('modified')):
        raise ProtectedCover('The temporary cover changed. Check the folder before closing this attempt.')
    pic=read_cover(stage,details['sha256'])
    if not pic or pic['mime']!='image/jpeg' or hashlib.sha256(pic['data']).hexdigest()!=details['sha256']:
        raise ProtectedCover('The temporary image failed JPEG or privacy validation. Files left untouched.')
    return info,pic


def complete_install(row,edition,config,path):
    """Caller holds the destination lock. Never recover from a digest alone."""
    d=row.details
    root=retention.role_root(config,'jellyfin')
    if (not config['MEDIA_WRITE_ENABLED'] or path is None or d.get('edition')!=str(edition.pk)
            or d.get('root')!=str(root) or d.get('relative')!=str(path.relative_to(root))
            or not re.fullmatch(r'\.mm-art-[0-9a-f]{32}\.tmp',d.get('stage',''))
            or not re.fullmatch('[0-9a-f]{64}',d.get('sha256','')) or cover_path(edition,config)!=path):
        raise ProtectedCover('The recorded cover destination is unavailable or changed. Review the album placement.')
    stage=(retention.workspace_file(config,d['workspace'],d['stage']) if d.get('workspace')
           else retention.safe_path(root,str(path.with_name(d['stage']).relative_to(root))))
    if row.state=='staging':
        raise ProtectedCover('Staging did not finish. Close this attempt in Review artwork before trying again.')
    if row.state=='recorded':
        if not Artwork.objects.filter(pk=d.get('record'),edition=edition,relative_path=d['relative'],
                sha256=d['sha256'],source__installation=row.pk,source__root=str(root)).exists():
            raise ProtectedCover('The ownership record for this installation is unavailable. Temporary file preserved.')
        if not managed_picture(edition,config,path):
            raise ProtectedCover('The installed cover disappeared before cleanup.')
        if not os.path.lexists(stage):
            row.state='done'
            row.save(update_fields=['state','updated_at'])
            return path
    elif row.state=='ready':
        prefix=str(path.parent.relative_to(root))+'/'
        if not Location.objects.filter(track__edition=edition,role='jellyfin',root=str(root),
                relative_path__startswith=prefix,present=True,managed=True).exists():
            raise ProtectedCover('A managed Jellyfin track is required in this folder.')
        try:mid=install_reference(edition)
        except ValueError:mid=None
        if not mid or mid!=d.get('release') or edition.provenance.get('artwork_review',{})!=d.get('decision'):
            raise ProtectedCover('The release or artwork preference changed. Close the old attempt before retrying.')
    else:raise ProtectedCover('This cover attempt is no longer active.')
    info,pic=verified_stage(stage,d)
    if row.state=='ready' and not os.path.lexists(path):
        try:os.link(stage,path,follow_symlinks=False)
        except FileExistsError:
            raise ProtectedCover('Another cover appeared. Existing file left untouched.') from None
    # The surviving temporary link distinguishes an interrupted installation
    # from an independently created file with identical image bytes.
    if not os.path.samestat(info,path.lstat()) or not os.path.samestat(info,stage.lstat()):
        raise ProtectedCover('A different folder cover exists. It cannot be claimed, replaced or distributed.')
    if row.state=='ready':
        sync_folder(path.parent)
        with os.fdopen(os.open(stage,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK),'rb') as source:
            unchanged=(os.path.samestat(info,os.fstat(source.fileno())) and
                       hashlib.file_digest(source,'sha256').hexdigest()==d['sha256'])
        if (not unchanged or not os.path.samestat(info,path.lstat())
                or not os.path.samestat(info,stage.lstat()) or info.st_mtime_ns!=stage.lstat().st_mtime_ns):
            raise ProtectedCover('The linked image changed. No installation was recorded.')
        with transaction.atomic():
            locked=MaintenanceEvent.objects.select_for_update().get(pk=row.pk)
            if locked.state!='ready' or locked.details!=d:
                raise ProtectedCover('The cover attempt changed. Reload Review artwork.')
            source={'kind':MASTER_KIND,'root':str(root),'width':pic['width'],'height':pic['height'],
                    'installation':row.pk}
            if d.get('decision',{}).get('choice')=='upload':
                source.update(origin='staff upload',actor=d['decision'].get('actor'),decision_event=d['decision'].get('event'))
                # Ordinary eligibility and publication scheduling remain in
                # charge; a draft cannot publish and no audio is rewritten here.
                from .models import Edition
                Edition.objects.filter(pk=edition.pk).update(publication_dirty=True,artwork_retry_at=None)
            record=Artwork.objects.create(edition=edition,relative_path=d['relative'],sha256=d['sha256'],source=source)
            row.details={**d,'record':record.pk}
            row.state='recorded'
            row.save(update_fields=['state','details','updated_at'])
    if (not os.path.samestat(info,path.lstat()) or not os.path.samestat(info,stage.lstat())
            or stage.lstat().st_mtime_ns!=info.st_mtime_ns):
        raise ProtectedCover('The cover changed before temporary link cleanup. Check Review artwork.')
    stage.unlink()
    sync_folder(stage.parent)
    row.state='done'
    row.save(update_fields=['state','updated_at'])
    return path


def master(edition,config,available=None):
    """Only install in an actual Jellyfin album directory; never overwrite.
    Keep native dimensions, no padded/upscaled fixed 1200px rendition.
    """
    path=cover_path(edition,config)
    if path is None:return None
    if not config['MEDIA_WRITE_ENABLED']:raise ProtectedCover('Media writes are disabled.')
    with retention.resource_lock('native-destination:'+str(path)):
        pending=open_installs(edition).first()
        if pending:
            return complete_install(pending,edition,config,path)
        if os.path.lexists(path):
            return path if managed_picture(edition,config,path) else None
        prefix=str(path.parent.relative_to(retention.role_root(config,'jellyfin')))+'/'
        if not Location.objects.filter(track__edition=edition,role='jellyfin',root=str(retention.role_root(config,'jellyfin')),relative_path__startswith=prefix,present=True,managed=True).exists():return None
        if edition.provenance.get('artwork_review',{}).get('choice')=='upload':
            raise FrontDecisionNeeded('Selected uploaded front unavailable. Review artwork.')
        if available is None:
            available,status=candidates(edition,config)
            if not available and status in (MULTIPLE_FRONTS,STALE_FRONT,CHANGED_RELEASE,LOCAL_ONLY):
                raise FrontDecisionNeeded(status)
        best=embedded_art.select(available,{'mode':'force_embed','size_kb':0,'dimensions':0})
        if not best:return None
        return stage_install(edition,config,path,folder_jpeg(best))


def folder_jpeg(picture):
    """Sanitized native-dimension JPEG, same policy for uploads and providers."""
    data=picture['data']
    if picture['mime']!='image/jpeg':
        with Image.open(io.BytesIO(data)) as im:
            image=Image.new('RGB',im.size,(255,255,255))
            if 'A' in im.getbands() or 'transparency' in im.info:
                rgba=im.convert('RGBA')
                image.paste(rgba,mask=rgba.getchannel('A'))
            else:image.paste(im.convert('RGB'))
            out=io.BytesIO();image.save(out,format='JPEG',quality=95,subsampling=0)
            data=embedded_art.jpeg_without_metadata(out.getvalue())
    require(0<len(data)<=MAX_IMAGE,'Converted folder cover exceeds size budget')
    return data


def can_install(edition,config,path):
    if path is None or not config['MEDIA_WRITE_ENABLED']:return False
    root=retention.role_root(config,'jellyfin')
    prefix=str(path.parent.relative_to(root))+'/'
    return Location.objects.filter(track__edition=edition,role='jellyfin',root=str(root),
        relative_path__startswith=prefix,present=True,managed=True).exists()


def stage_install(edition,config,path,data):
    """Caller holds the destination lock. Journal before writing any bytes."""
    if not can_install(edition,config,path) or cover_path(edition,config)!=path:
        raise ProtectedCover('A current managed Jellyfin album directory is required.')
    if os.path.lexists(path) or open_installs(edition).exists():
        raise ProtectedCover('A cover or incomplete installation already exists. No file was replaced.')
    digest=hashlib.sha256(data).hexdigest()
    decision=edition.provenance.get('artwork_review',{})
    if decision.get('choice')=='upload' and decision.get('sha256')!=digest:
        raise ProtectedCover('Uploaded image no longer matches the selected digest.')
    root=retention.role_root(config,'jellyfin')
    row=MaintenanceEvent.objects.create(kind='cover_install',state='staging',details={
        'edition':str(edition.pk),'root':str(root),'relative':str(path.relative_to(root)),
        'stage':'.mm-art-'+uuid.uuid4().hex+'.tmp','sha256':digest,
        'workspace':str(retention.workspace_root(config)),
        'release':install_reference(edition),'decision':edition.provenance.get('artwork_review',{})})
    stage=retention.workspace_file(config,row.details['workspace'],row.details['stage'],create=True)
    with stage.open('xb') as stream:
        stream.write(data);stream.flush();os.fsync(stream.fileno())
        info=os.fstat(stream.fileno())
    sync_folder(stage.parent)
    row.details.update(inode=info.st_ino,modified=info.st_mtime_ns)
    row.state='ready'
    row.save(update_fields=['state','details','updated_at'])
    return complete_install(row,edition,config,path)
