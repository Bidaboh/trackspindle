"""Review source handling and authenticated candidate decisions."""
import uuid
from django.core import signing
from django.urls import reverse
from django.contrib.auth.decorators import login_required
from . import acoustid
from django.core.paginator import Paginator
from django.db import transaction
from django.http import FileResponse, HttpResponseForbidden, HttpResponse
from django.shortcuts import render,redirect,get_object_or_404
from django.utils import timezone
from django.views.decorators.http import require_POST
from .configuration import effective
from .models import Control, MaintenanceEvent, Review, ReviewCandidate, ReviewDecision, Job, Event, Track, Edition, ExternalIdentity
from . import processing, identity, local_identity, review_comparison
from .pagination import page as keyset_page

def conflict(message):
    return HttpResponse(message,status=409,content_type='text/plain; charset=utf-8')

def available(review,config):
    try:
        # Every successful source_for branch checks the recorded digest when
        # present. Require it here so a page of selections needs one hash each.
        return processing.source_for(review.job,config,require_digest=True)
    except (OSError,ValueError):
        return None


def sources_current(rows,config):
    from .discovery import signature
    observations=[]
    try:
        for row in rows:
            path=available(row,config)
            if not path:return False
            observations.append((path,signature(path.stat())))
        # A large selection may take time. Recheck the earliest observations
        # before acquiring database locks, without another full audio read.
        return all(not path.is_symlink() and signature(path.stat())==stamp for path,stamp in observations)
    except OSError:
        return False

def sweep(config):
    # Leave the persisted flag set on an interrupted/error sweep; the supervisor
    # retries it. No decisions may proceed until the entire sweep completes.
    for review in Review.objects.filter(state='pending').select_related('job__location','held_location').iterator(chunk_size=200):
        if not available(review,config):
            with transaction.atomic():
                job=Job.objects.select_for_update().get(pk=review.job_id)
                row=Review.objects.select_for_update().get(pk=review.pk)
                if row.state=='pending' and job.state=='review':
                    row.state='source_missing';row.save(update_fields=['state','updated_at'])
                    job.state='blocked';job.step='review_source_missing';job.save(update_fields=['state','step','updated_at'])
                    Event.objects.create(job=job,kind='review_source_missing',message='Review source no longer available')
    Control.objects.filter(pk=1).update(review_sweeping=False)

def missing(config):
    with transaction.atomic():
        control=Control.objects.select_for_update().get(pk=1)
        if control.review_sweeping:
            return conflict('Review source scan in progress')
        control.review_sweeping=True;control.save(update_fields=['review_sweeping','updated_at'])
    # Supervisor performs the persisted scan independently of HTTP timeouts.
    return redirect('reviews')

@login_required
def index(request):
    control=Control.objects.get(pk=1)
    state=request.GET.get('state','pending')
    qs=Review.objects.filter(state=state).select_related('job__location').order_by('-created_at','pk')
    kind=request.GET.get('kind','')
    if kind=='adopt':qs=qs.filter(job__kind='adopt')
    elif kind=='quality':qs=qs.filter(job__step='quality_review')
    elif kind=='identity':qs=qs.filter(job__kind='raw',job__step='identity_review')
    query=request.GET.get('q','').strip()
    if query:qs=qs.filter(job__location__relative_path__icontains=query)
    return render(request,'native/reviews.html',{'kind':kind,'query':query,
        'notice':request.session.pop('review_notice',None),
        'bulk':request.user.is_staff and state=='pending' and not control.review_sweeping,
        'page':keyset_page(qs,request,('-created_at','pk')),'state':state,'sweeping':control.review_sweeping,'section':'reviews'})

@login_required
def detail(request,pk):
    review=get_object_or_404(Review.objects.select_related('job__location','held_location'),pk=pk)
    choices=review.reviewcandidate_set.all()
    lookup=None
    key=request.GET.get('lookup','')
    if key.isascii() and key.isdigit() and len(key)<19:
        lookup=Event.objects.filter(job=review.job,kind='review_search',pk=key,
            data__review=str(review.pk)).first()
        if lookup and lookup.data.get('added'):
            choices=choices.filter(pk__range=lookup.data['range'])
    candidates=Paginator(choices.order_by('-score','pk'),50).get_page(request.GET.get('page'))
    # Annotate this page with existing catalog editions without changing candidate
    # evidence, ordering or approval rules. Distinct provider editions remain distinct.
    rows=list(candidates.object_list)
    release_ids={c.evidence['release_id'] for c in rows if c.evidence.get('release_id')}
    mapped={}
    for external,entity in ExternalIdentity.objects.filter(provider='musicbrainz',kind='edition',
            external_id__in=release_ids,entity_id__isnull=False).values_list('external_id','entity_id'):
        mapped.setdefault(external,set()).add(entity)
    edition_ids={next(iter(ids)) for ids in mapped.values() if len(ids)==1}
    existing=set(Edition.objects.filter(pk__in=edition_ids).values_list('pk',flat=True))
    analysis=review.job.result.get('analysis') or {}
    acoustic=acoustid.evidence(analysis.get('acoustid'))
    for candidate in rows:
        review_comparison.explain(candidate,analysis,acoustic['scores'])
        ids=mapped.get(candidate.evidence.get('release_id'),set())
        if len(ids)==1 and next(iter(ids)) in existing:
            candidate.catalog_edition_id=next(iter(ids))
    discogs_editions = {}
    discogs_ready = False
    if request.user.is_staff and review.state == 'pending':
        from .provider_keys import status
        discogs_ready = status('discogs')[0]
        for candidate in rows:
            rid = candidate.evidence.get('release_id')
            if rid and rid not in discogs_editions:
                discogs_editions[rid] = candidate.visible_text
                candidate.edition_anchor = rid
    candidates.object_list=rows
    loc=review.job.location
    stale=review.job.kind=='adopt' and (not loc or not loc.present or
          loc.generation!=review.job.generation or loc.signature!=review.job.signature)
    visible=review_comparison.visible_tags(analysis)
    discogs_artist = identity.first(visible, 'albumartist') or identity.first(visible, 'artist')
    if ' '.join(discogs_artist.split()).casefold() == 'various artists':
        discogs_artist = 'Various'
    local=review.job.evidence_set.filter(kind='local_identity').order_by('-pk').values_list('payload',flat=True).first()
    return render(request,'native/review.html',{'review':review,'candidates':candidates,'lookup':lookup,'stale':stale,
        'discogs_artist':discogs_artist,'discogs_ready':discogs_ready, 'discogs_slots':('first','second'), 'discogs_editions':discogs_editions,
        'prefill':{k:identity.first(visible,k)
                   for k in ('artist','album','albumartist','title','date')},
        'local':review_comparison.local_summary(local),
        'original_tags':visible.items(),'acoustic':acoustic,
        'sweeping':Control.objects.get(pk=1).review_sweeping,'section':'reviews'})

@login_required
def preview(request,pk):
    review=get_object_or_404(Review,pk=pk,state='pending')
    if Control.objects.get(pk=1).review_sweeping:
        return conflict('Review source scan in progress')
    config=effective()
    path=available(review,config)
    if not path:
        return missing(config)
    try:
        from .preview import audio,fallback
        return fallback(request,path,config) if request.GET.get('compatible')=='1' else audio(request,path)
    except (ValueError,OSError):
        return missing(config)

@login_required
@require_POST
def decide(request,pk):
    if not request.user.is_staff:
        return HttpResponseForbidden()
    config=effective()
    review=get_object_or_404(Review,pk=pk,state='pending')
    if Control.objects.get(pk=1).review_sweeping:
        return conflict('Review source scan in progress')
    if not available(review,config):
        return missing(config)
    action=request.POST.get('action')
    playback_path=None
    if action=='playback_only':
        try:playback_path=processing.source_for(review.job,config)
        except (OSError,ValueError):return missing(config)
    if action not in ('approve','retry','search','playback_only','local_search','dismiss'):
        return HttpResponseForbidden()
    # Provider calls happen outside the transaction, and the review is rechecked afterwards.
    if action in ('search','local_search'):
        if not review.job.result.get('analysis'):
            return conflict('Retry analysis before searching for placements.')
        try:
            release_id=review_comparison.release_uuid(request.POST.get('release_id','').strip())
            limits={}
            for name in ('disc','position'):
                value=request.POST.get(name,'').strip()
                if value:
                    if not value.isdecimal() or int(value)<1:
                        raise ValueError('Disc and track numbers must be positive integers')
                    limits[name]=int(value)
            query={'album':request.POST.get('album','').strip(),'artist':request.POST.get('album_artist','').strip(),'date':request.POST.get('date','').strip(),'recording_title':request.POST.get('recording_title','').strip(),'recording_artist':request.POST.get('recording_artist','').strip()}
            if action=='local_search':
                track_id=request.POST.get('local_track','').strip()
                if track_id:
                    tracks=Track.objects.filter(pk=uuid.UUID(track_id))
                else:
                    title=request.POST.get('title','').strip()
                    if not title or not query['album']:
                        raise ValueError('Enter both a track title and album title, or a track UUID')
                    tracks=Track.objects.filter(title__icontains=title,edition__title__icontains=query['album'])
                    if query['artist']:
                        tracks=tracks.filter(edition__album_artist_credit__icontains=query['artist'])
                rows=list(tracks.select_related('edition','recording__artist').order_by('pk')[:101])
                if len(rows)>100:
                    raise ValueError('More than 100 local placements; narrow the search')
                options=[local_identity.candidate(track,review.job.result['analysis'],'manual_catalog') for track in rows]
            else:
                options,_,notice=identity.candidates(config,review.job.result['analysis'],release_id or None, None if release_id else query)
                if not options and notice.startswith('Too many'):
                    raise ValueError(notice)
            options=[o for o in options if all(o.get(k)==v for k,v in limits.items())]
        except (ValueError,OSError,KeyError,identity.release_pages.DiscoveryError) as exc:
            return conflict('Release lookup failed: '+str(exc)[:500])
        if not available(review,config):
            return missing(config)
        with transaction.atomic():
            control=Control.objects.select_for_update().get(pk=1)
            if control.review_sweeping:
                return conflict('Review source scan in progress')
            row=get_object_or_404(Review.objects.select_for_update(),pk=pk,state='pending')
            def key(e):return ('local',e['local_track_id']) if e.get('local_track_id') else ('provider',e.get('release_id'),e.get('track_id'))
            existing={key(c.evidence) for c in row.reviewcandidate_set.iterator()}
            found={key(o):o for o in options}
            added=ReviewCandidate.objects.bulk_create([ReviewCandidate(review=row,evidence=o,score=o['score'])
                  for k,o in found.items() if k not in existing])
            event=Event.objects.create(job=row.job,kind='review_search',message='Manual placement lookup',
                data={'actor':request.user.pk,'release':release_id,'query':query,'limits':limits,
                      'review':str(row.pk),'found':len(found),'added':len(added),
                      'range':[added[0].pk,added[-1].pk] if added else []})
        return redirect(reverse('review',args=[pk])+f'?lookup={event.pk}#placements')
    with transaction.atomic():
        control=Control.objects.select_for_update().get(pk=1)
        if control.review_sweeping:
            return conflict('Review source scan in progress')
        job=get_object_or_404(Job.objects.select_for_update(),pk=review.job_id,state='review')
        row=get_object_or_404(Review.objects.select_for_update(),pk=pk,state='pending')
        if effective()!=config or MaintenanceEvent.objects.filter(kind='restore',state__in=['queued','running']).exists():
            return conflict('Settings changed or restore in progress. Reload Review.')
        if action in ('retry','dismiss'):
            retry_or_dismiss(request.user,row,job,action,request.POST.get('reason','').strip()[:1000])
            return redirect('reviews')
        if action=='approve':
            candidate=get_object_or_404(ReviewCandidate,pk=request.POST.get('candidate'),review=row)
            if candidate.evidence.get('local_track_id'):
                track=get_object_or_404(Track.objects.select_for_update(of=('self',)).select_related(
                    'edition','recording__artist'),pk=candidate.evidence['local_track_id'])
                fresh = local_identity.candidate(track, job.result['analysis'], 'manual_catalog')
                if (candidate.evidence.get('text') != fresh['text'] or
                    candidate.evidence.get('evidence_recording_id') != fresh['evidence_recording_id'] or
                    candidate.evidence.get('conflicts') != fresh['conflicts'] or
                    candidate.evidence.get('recording_uuid',str(track.recording_id)) != str(track.recording_id)):
                    return conflict('Catalog placement changed. Retry identification before approving.')
            ReviewDecision.objects.create(review=row,actor=request.user,decision={'action':'approve','candidate':candidate.evidence})
            row.state='approved'
        elif action=='playback_only':
            if job.kind=='adopt' or not row.reason.startswith('Quality') or not job.result.get('track_id') or not job.result.get('asset_id'):
                return conflict('Playback-only approval requires an identified track with a quality review')
            if not config['MEDIA_WRITE_ENABLED']:
                return conflict('Media writes are disabled')
            ReviewDecision.objects.create(review=row,actor=request.user,decision={'action':'playback_only'})
            row.state='approved'
            job.result={**job.result,'source':str(playback_path),'manual_playback_only':True}
        row.save(update_fields=['state','updated_at'])
        job.state='queued';job.finished_at=None;job.retry_baseline=job.attempts;job.step='retaining' if action=='playback_only' else 'review_retry';job.available_at=timezone.now()
        job.save(update_fields=['state','finished_at','retry_baseline','step','result','available_at','updated_at'])
        Event.objects.create(job=job,kind='review_decision',message=action,data={'actor':request.user.pk})
    return redirect('reviews')


@login_required
def related(request,release_id):
    release_id=str(release_id)
    qs=Review.objects.filter(state='pending',reviewcandidate__evidence__release_id=release_id).select_related('job__location').distinct().order_by('pk')
    page=Paginator(qs,25).get_page(request.GET.get('page'))
    rows=list(page.object_list)
    candidates={}
    analyses={r.pk:r.job.result.get('analysis') or {} for r in rows}
    scores={key:acoustid.evidence(data.get('acoustid'))['scores'] for key,data in analyses.items()}
    for candidate in ReviewCandidate.objects.filter(review_id__in=[r.pk for r in rows],evidence__release_id=release_id).order_by('-score','pk'):
        review_comparison.explain(candidate,analyses[candidate.review_id],scores[candidate.review_id])
        candidates.setdefault(candidate.review_id,[]).append(candidate)
    return render(request,'native/review_group.html',{'page':page,'rows':[{'review':r,'candidates':candidates.get(r.pk,[])} for r in rows],
        'release_id':release_id,'section':'reviews','sweeping':Control.objects.get(pk=1).review_sweeping})

@login_required
@require_POST
def approve_group(request,release_id):
    if not request.user.is_staff:
        return HttpResponseForbidden()
    config=effective()
    if Control.objects.get(pk=1).review_sweeping:
        return conflict('Review source scan in progress')
    # Each row requires an explicit candidate selection; no blanket approval.
    selections=[]
    selected_jobs=set()
    for field,value in request.POST.items():
        if not field.startswith('candidate_') or not value:
            continue
        if len(request.POST.getlist(field))!=1 or len(selections)>=25:
            return conflict('Choose one placement per review on this page.')
        try:
            review_id=uuid.UUID(field[10:])
            candidate_id=int(value)
            if not 0<candidate_id<2**63:raise ValueError
        except ValueError:
            return conflict('Invalid selection. Refresh the review list.')
        candidate=get_object_or_404(ReviewCandidate.objects.select_related('review__job'),
            pk=candidate_id,review_id=review_id,review__state='pending',evidence__release_id=str(release_id))
        if candidate.review.job_id in selected_jobs:
            return conflict('Choose only one placement per source job.')
        selected_jobs.add(candidate.review.job_id)
        selections.append(candidate)
    if not selections:
        return conflict('Select one or more candidates on the current page')
    if not sources_current((candidate.review for candidate in selections),config):
        return missing(config)
    with transaction.atomic():
        control=Control.objects.select_for_update().get(pk=1)
        if control.review_sweeping:
            return conflict('Review source scan in progress')
        if effective()!=config or MaintenanceEvent.objects.filter(kind='restore',state__in=['queued','running']).exists():
            return conflict('Settings or maintenance state changed. Refresh the selected cases.')
        locked=[]
        for candidate in sorted(selections,key=lambda c:str(c.review.job_id)):
            job=Job.objects.select_for_update().get(pk=candidate.review.job_id)
            row=Review.objects.select_for_update().get(pk=candidate.review_id)
            if (row.state!='pending' or job.state!='review' or
                    version(row,job)!=version(candidate.review,candidate.review.job)):
                return conflict('A selected case changed; refresh and try again')
            locked.append((row,job,candidate))
        for row,job,candidate in locked:
            ReviewDecision.objects.create(review=row,actor=request.user,decision={'action':'approve','candidate':candidate.evidence,'group_release':str(release_id)})
            row.state='approved';row.save(update_fields=['state','updated_at'])
            job.state='queued';job.finished_at=None;job.retry_baseline=job.attempts;job.step='review_retry';job.available_at=timezone.now()
            job.save(update_fields=['state','finished_at','retry_baseline','step','available_at','updated_at'])
            Event.objects.create(job=job,kind='review_decision',message='Explicit grouped approval',data={'actor':request.user.pk,'release':str(release_id)})
    return redirect('review-group',release_id=release_id)


def retry_or_dismiss(actor, review, job, action, reason='', batch=None):
    """Caller holds the job and review locks. Never approve a placement here."""
    data = {'action': action}
    if batch:
        data['batch'] = batch
    if action == 'dismiss':
        data['reason'] = reason
        review.state = 'dismissed'
        job.state, job.step = 'blocked', 'review_dismissed'
        job.save(update_fields=['state','step','updated_at'])
        kind = 'review_dismissed'
        message = 'Administrator closed review without accepting audio. No files removed.'
    elif action == 'retry':
        review.state = 'retrying'
        job.result = {k:v for k,v in job.result.items() if k not in ('analysis','manual_playback_only')}
        job.state, job.step = 'queued', 'review_retry'
        job.finished_at = None
        job.retry_baseline = job.attempts
        job.available_at = timezone.now()
        job.save(update_fields=['state','finished_at','retry_baseline','step','result','available_at','updated_at'])
        kind, message = 'review_decision', 'Retry analysis'
    else:
        raise ValueError('Unknown review action')
    ReviewDecision.objects.create(review=review, actor=actor, decision=data)
    review.save(update_fields=['state','updated_at'])
    Event.objects.create(job=job, kind=kind, message=message, data={'actor':actor.pk,'batch':batch})


def version(row, job):
    return [str(row.pk), row.updated_at.isoformat(), str(job.pk), job.updated_at.isoformat()]


@login_required
@require_POST
def bulk(request):
    if not request.user.is_staff:
        return HttpResponseForbidden()
    if Control.objects.get(pk=1).review_sweeping:
        return conflict('Checking pending sources. Wait for the scan to finish.')
    token = request.POST.get('selection')
    salt = 'review-bulk-' + str(request.user.pk)
    try:
        if token:
            selection = signing.loads(token, salt=salt, max_age=900)
            ids = [uuid.UUID(v[0]) for v in selection['versions']]
            action = selection['action']
        else:
            ids = [uuid.UUID(v) for v in request.POST.getlist('review')]
            action = request.POST.get('action')
    except (ValueError, signing.BadSignature):
        return conflict('Selection expired or invalid. Return to Reviews and select the files again.')
    if action not in ('retry','dismiss') or not 1 <= len(ids) <= 50 or len(set(ids)) != len(ids):
        return conflict('Select distinct pending reviews on one page and choose retry or dismiss.')
    rows = list(Review.objects.filter(pk__in=ids,state='pending',job__state='review')
                .select_related('job__location','held_location').order_by('job_id'))
    if len({r.job_id for r in rows}) != len(ids):
        return conflict('A selected case changed. Refresh Reviews before continuing.')
    versions = [version(r,r.job) for r in rows]
    if not token:
        token = signing.dumps({'versions':versions,'action':action}, salt=salt, compress=True)
        return render(request,'native/review_confirm.html',{'rows':rows,'selection':token,
                      'action':action,'section':'reviews'})
    if versions != selection['versions']:
        return conflict('A selected case changed. No decisions were applied.')
    config = effective()
    if not sources_current(rows,config):
        return missing(config)
    reason = request.POST.get('reason','').strip()[:1000]
    batch = uuid.uuid4().hex
    with transaction.atomic():
        control = Control.objects.select_for_update().get(pk=1)
        if (control.review_sweeping or effective()!=config or
                MaintenanceEvent.objects.filter(kind='restore',state__in=['queued','running']).exists()):
            return conflict('Settings or maintenance state changed. No decisions were applied.')
        jobs = {j.pk:j for j in Job.objects.select_for_update().filter(
            pk__in=[r.job_id for r in rows],state='review').order_by('pk')}
        locked = list(Review.objects.select_for_update().filter(pk__in=ids,state='pending').order_by('job_id'))
        if [version(r,jobs[r.job_id]) for r in locked if r.job_id in jobs] != versions:
            return conflict('A selected case changed. No decisions were applied.')
        for row in locked:
            retry_or_dismiss(request.user,row,jobs[row.job_id],action,reason,batch)
    request.session['review_notice'] = (f'Queued {len(rows)} files for analysis.' if action=='retry'
                                        else f'Dismissed {len(rows)} reviews. No files removed.')
    return redirect('reviews')
