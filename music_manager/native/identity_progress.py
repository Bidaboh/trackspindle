"""Indexed evidence notifications and one current identification outcome per job."""
from django.db import transaction
from django.db.models import Count, Q
from . import matching
from .album_context import digest
from .models import (IdentityProgress, IdentityNotice, Review, Job, Control,
                     MaintenanceEvent, StatisticsDirty, Event)


def signal(keys,reason):
    keys=sorted({key for key in keys if key})
    if keys:
        IdentityNotice.objects.create(keys=keys,reason=reason)


def album_key(value):
    title=matching.discovery_text(value)
    return digest('edition',title) if len(title)>=3 else ''


def keys_for(data):
    from .associations import scopes
    tags=data.get('tags',{})
    group=data.get('album_context') or {}
    keys=list(scopes(data).values())
    if data.get('original_folder'):
        keys.append(data['original_folder'])
    keys.extend(album_key(v) for v in tags.get('album',[]))
    keys.extend(digest('recording',v.lower()) for v in tags.get('musicbrainz_recordingid',[]))
    keys.extend(digest('recording',hit['recording_id']) for hit in (data.get('acoustid') or {}).get('matches',[])[:16])
    if group.get('temporary_provider'):
        keys.append('provider/'+group['temporary_provider'])
    if (data.get('acoustid') or {}).get('transient'):
        keys.append('provider/acoustid')
    return sorted(set(filter(None,keys)))


def record(job,review=None,choice=None,manual=False):
    data=job.result.get('analysis') or {}
    group=data.get('album_context') or {}
    tags=data.get('tags') or {}
    stage='Placed'
    if review:
        proposals=review.reviewcandidate_set
        if not proposals.exists():
            stage='No candidates'
        elif proposals.filter(evidence__assessment__recording='supported',
                              evidence__assessment__edition='supported').exists():
            stage='Position or policy'
        elif proposals.filter(evidence__assessment__recording='supported').exists():
            stage='Edition unresolved'
        else:
            stage='Recording unresolved'
    keys=keys_for(data)
    progress,_=IdentityProgress.objects.select_for_update().get_or_create(job=job)
    previous=progress.outcome
    prior_review = progress.review_id
    progress.review=review
    if review and job.result.get('asset_id'):
        keys.append(digest('acoustic-asset',str(job.result['asset_id'])))
    progress.keys=keys if review else []
    progress.status='Watching' if review else ''
    progress.reason=(group.get('diagnostics') or {}).get('category','')[:64] if review else ''
    progress.profile=group.get('profile',progress.profile or 'unknown')
    progress.family=str(data.get('technical',{}).get('format_family','unknown'))[:32]
    progress.category=('Compilation' if matching.discovery_text((tags.get('albumartist') or [''])[0])
        in ('various','various artists','va') or tags.get('compilation') in (['1'],['true']) else
        'Multi-disc' if tags.get('disctotal') and tags['disctotal']!=['1'] else 'Other')
    progress.stage=stage
    progress.revision=digest(36,keys,group.get('profile'),group.get('limits'),progress.reason,
                              group.get('members'),group.get('search_stages'))
    progress.outcome=('Pending' if review else 'Manual' if manual else 'Recovered' if
                      previous in ('Pending','Rechecking','Recovered') else 'Automatic')
    progress.save()
    if previous == 'Rechecking' and prior_review:
        from .models import ReviewDecision
        # The reviewed identity outcome, not a claim that retention succeeded.
        request = ReviewDecision.objects.filter(review_id=prior_review,
            decision__action__in=('retry','reconsider','automatic_reconsider')).order_by('-pk').first()
        ReviewDecision.objects.create(review_id=prior_review,decision={
            'action':'retry_outcome','outcome':progress.outcome,'engine':group.get('engine'),
            'retry_event':str(request.pk) if request else None,
            'next_review':str(review.pk) if review else None,
            'next_code':review.diagnostic_code if review else None,
            'sparse_discovery':group.get('sparse_discovery') or {},
            'artist_browse_recovered':bool(progress.outcome=='Recovered' and choice
                                           and choice.get('artist_browse')),
            'candidate':{k:choice[k] for k in ('recording_id','release_id','track_id','local_track_id',
                'evidence_recording_id','provider_link') if choice and k in choice},
        })
    if choice:
        text=choice.get('text') or {}
        rec=choice.get('recording_id') or choice.get('evidence_recording_id')
        signal([album_key(text.get('album')),data.get('original_folder'),
                digest('recording',rec) if rec else '',*keys_for_audio(data),
                *(digest('acoustic-asset',v) for v in group.get('matching_assets',[]))],
               'Manual placement' if manual else 'Related placement')
    dirty()


def keys_for_audio(data):
    from .associations import scopes
    return [v for k,v in scopes(data).items() if k in ('bytes','album')]


def dirty():
    StatisticsDirty.objects.update_or_create(key='identification',defaults={'source':'identification'})


@transaction.atomic
def dispatch(config):
    event=IdentityNotice.objects.select_for_update(skip_locked=True).order_by('pk').first()
    if not event:
        return
    setting={'Provider recovered':'IDENTIFY_WATCH_PROVIDER','Approved suggestion':'IDENTIFY_WATCH_RULES',
             'Recording link':'IDENTIFY_WATCH_RULES'}.get(event.reason,'IDENTIFY_WATCH_ALBUM')
    if not config['IDENTIFY_WATCH'] or not config[setting]:
        event.delete()
        return
    query=Q(pk__in=[])
    for key in event.keys:
        query |= Q(keys__contains=[key])
    rows=IdentityProgress.objects.filter(query,outcome='Pending',review__state='pending',
        updated_at__lte=event.created_at,job__state='review',job__step='identity_review')
    if event.cursor:
        rows=rows.filter(job_id__gt=event.cursor)
    ids=list(rows.order_by('job_id').values_list('job_id',flat=True)[:128])
    if ids:
        rows.filter(job_id__in=ids).update(status='Evaluate' if config['IDENTIFY_WATCH_RETRY']
            and config['IDENTIFY_PROFILE']!='review' else event.reason)
    if len(ids)<128:
        event.delete()
    else:
        event.cursor=ids[-1]
        event.save(update_fields=['cursor'])


def tick(stop):
    from .configuration import effective
    from . import reviews, identification_wait
    if stop.is_set() or not (IdentityNotice.objects.exists() or IdentityProgress.objects.filter(status='Evaluate').exists()):
        return
    config=effective()
    for _ in range(12):
        if stop.is_set() or not IdentityNotice.objects.exists():
            break
        dispatch(config)
    if Control.objects.filter(pk=1).filter(Q(paused=True)|Q(review_sweeping=True)).exists():
        return
    item=IdentityProgress.objects.filter(status='Evaluate').select_related('review__job__location').order_by('job_id').first()
    if not item:
        return
    row=item.review
    if (not config['IDENTIFY_WATCH'] or not config['IDENTIFY_WATCH_RETRY'] or
            config['IDENTIFY_PROFILE']=='review' or item.automatic or not row or
            row.state!='pending' or identification_wait.constrained(row.job)):
        IdentityProgress.objects.filter(pk=item.pk,status='Evaluate').update(status='Evidence changed')
        return
    version=reviews.version(row,row.job)
    available=reviews.sources_current([row],config)
    with transaction.atomic():
        control=Control.objects.select_for_update().get(pk=1)
        if (stop.is_set() or control.paused or control.review_sweeping or effective()!=config or
                MaintenanceEvent.objects.filter(kind='restore',state__in=['queued','running']).exists()):
            return
        job=Job.objects.select_for_update().get(pk=row.job_id)
        locked=Review.objects.select_for_update().get(pk=row.pk)
        current=IdentityProgress.objects.select_for_update().get(pk=item.pk)
        if current.status!='Evaluate' or current.review_id!=row.pk:
            return
        if (locked.state!='pending' or job.state!='review' or job.step!='identity_review' or
                reviews.version(locked,job)!=version or identification_wait.constrained(job)):
            current.status='Case changed'
        elif not available:
            control.review_sweeping=True
            control.save(update_fields=['review_sweeping','updated_at'])
            current.status='Source unavailable'
        else:
            reviews.retry_or_dismiss(None,locked,job,'retry',reconsider=True)
            current.automatic+=1
            current.status='Queued'
            current.outcome='Rechecking'
            Event.objects.create(job=job,kind='identity_reconsidered',message='New related evidence',
                                 data={'previous_revision':current.revision})
        current.save()


def snapshot():
    rows=IdentityProgress.objects.values('outcome','stage','reason','profile','family','category','job__kind').annotate(n=Count('job'))
    result={k:{} for k in ('outcome','stage','reason','profile','family','category','job__kind')}
    for row in rows.iterator():
        for key,counts in result.items():
            label=row[key]
            if label:
                counts[label]=counts.get(label,0)+row['n']
    total=sum(result['outcome'].values())
    pending=result['outcome'].get('Pending',0)
    placed=sum(result['outcome'].get(k,0) for k in ('Automatic','Recovered'))
    manual=result['outcome'].get('Manual',0)
    return dict(breakdown=result,total=total,per_thousand=round(pending*1000/total,1) if total else 0,
                automatic_rate=round(100*placed/total,1) if total else 0,
                manual_rate=round(100*manual/total,1) if total else 0)

