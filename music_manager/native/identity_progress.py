"""Indexed evidence notifications and one current identification outcome per job."""
from django.db import transaction
from django.db.models import Count, Q
from . import matching, pcm
from .album_context import digest, mbid
from .identification_evidence import digest as fingerprint
from .models import (AudioAsset, Evidence, IdentityProgress, IdentityNotice, Review, Job, Control,
                     Location, StatisticsDirty, Event)


WATCH_SETTINGS={
    'Provider recovered':'IDENTIFY_WATCH_PROVIDER',
    'Approved suggestion':'IDENTIFY_WATCH_RULES',
    'Recording link':'IDENTIFY_WATCH_RULES',
    'Manual placement':'IDENTIFY_WATCH_ALBUM',
    'Related placement':'IDENTIFY_WATCH_ALBUM',
    'Local edition confirmed':'IDENTIFY_WATCH_ALBUM',
}


def signal(keys,reason,*,scoped=(),fact=None):
    # The full key set may notify staff. Only the producer's narrower
    # relationship and an independently recheckable change can queue work.
    keys=sorted({key for key in keys if key})
    if keys:
        strong=sorted(set(scoped).intersection(keys))
        evidence=None
        if strong and fact and reason in WATCH_SETTINGS:
            evidence=dict(version=1,scoped=strong,fact=fact,
                          revision=fingerprint([reason,strong,fact]))
        IdentityNotice.objects.create(keys=keys,reason=reason,evidence=evidence)


def album_key(value):
    title=matching.discovery_text(value)
    return digest('edition',title) if len(title)>=3 else ''


def edition_key(album,artist):
    title,credit=map(matching.discovery_text,(album,artist))
    if len(title)<3 or not credit or credit in ('various artists','various','va'):
        return ''
    return digest('edition-alias',title,credit)


def embedded_keys(tags):
    for name,label in (('albumid','release'),('recordingid','recording'),('releasetrackid','track')):
        values=tags.get('musicbrainz_'+name) or []
        if len(values)==1 and (key:=mbid(values[0])):
            yield digest(label,key)


def keys_for(data):
    from .associations import scopes
    tags=data.get('tags',{})
    group=data.get('album_context') or {}
    keys=list(scopes(data).values())
    keys.extend(embedded_keys(tags))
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


RETRY_ACTIONS=('retry','reconsider','automatic_reconsider','queue_retry')
RETRY_STATES={'failed':'Retry failed','blocked':'Retry blocked','cancelled':'Retry cancelled',
              'superseded':'Retry superseded'}


def projected_outcome(prefix=''):
    """Never present an unlinked historical retry or a terminal job as active."""
    from django.db.models import Case, CharField, F, Value, When
    from django.db.models.functions import Coalesce, NullIf
    stale=Q(**{prefix+'outcome':'Rechecking'}) & (
        Q(**{prefix+'retry_event_id__isnull':True}) | Q(**{prefix+'review_id__isnull':True})
        | ~Q(**{prefix+'job__state__in':('queued','running')}))
    label = F(prefix+'outcome')
    if prefix:
        # A first decision can predate lifecycle tracking. Keep it distinct
        # from a tracked retry whose current outcome cannot be established.
        label = Coalesce(NullIf(label, Value('')), Value('Untracked'))
    return Case(When(stale,then=Value('Unknown')),default=label,output_field=CharField())


def review_transition(job, review, request, *, dismissed=False):
    """Caller locked the job and the exact identity review before creating this event."""
    if request.review_id!=review.pk or review.job_id!=job.pk:
        raise ValueError('Identity review changed before retry')
    progress,_=IdentityProgress.objects.select_for_update().get_or_create(job=job)
    if progress.outcome=='Rechecking' and progress.retry_event_id:
        raise ValueError('An identity retry is already in progress')
    progress.review=review
    progress.outcome='Dismissed' if dismissed else 'Rechecking'
    progress.retry_event=None if dismissed else request
    progress.status=''
    if request.decision.get('action')!='automatic_reconsider':
        progress.pending_trigger=None
    progress.save()
    dirty()


def terminal_jobs(jobs, state):
    """Finalize only open identity requests. All supplied Job rows are locked."""
    from django.utils import timezone
    from .models import ReviewDecision
    from .identification_evidence import ENGINE
    attempts={job.pk:job.attempts for job in jobs if job.kind in ('raw','adopt')}
    if state not in RETRY_STATES or not attempts:
        return
    rows=IdentityProgress.objects.filter(job_id__in=attempts,outcome='Rechecking').order_by('job_id')
    pending=rows.select_for_update(of=('self',)).values_list('job_id','review_id','retry_event_id',
        'retry_event__review_id','retry_event__review__job_id','retry_event__decision__action')
    linked=[]
    unknown=[]
    results=[]
    for job_id,review_id,request_id,origin,owner,action in pending:
        if not request_id or origin!=review_id or owner!=job_id or action not in RETRY_ACTIONS:
            unknown.append(job_id)
            continue
        linked.append(job_id)
        results.append(ReviewDecision(review_id=review_id,actor=None,decision={
            'action':'retry_outcome','version':2,'retry_event':str(request_id),
            'engine':ENGINE,'outcome':RETRY_STATES[state],'attempt':attempts[job_id],
            'job_state':state,'next_review':None,'next_code':None}))
    if not linked and not unknown:
        return
    ReviewDecision.objects.bulk_create(results)
    updates=dict(status='',pending_trigger=None,updated_at=timezone.now())
    # Keep the closed request reference until another authorized queue retry
    # explicitly succeeds it. A later retention failure has no open request.
    if linked:
        rows.filter(job_id__in=linked).update(outcome=RETRY_STATES[state],**updates)
    if unknown:
        rows.filter(job_id__in=unknown).update(outcome='Unknown',retry_event=None,**updates)
    dirty()


def resume_retry(job, actor_id, batch=None):
    """A queue retry after an identity failure begins its own traceable request."""
    from .models import ReviewDecision
    if job.kind not in ('raw','adopt'):
        return
    progress=IdentityProgress.objects.select_for_update().filter(job=job,
        outcome__in=RETRY_STATES.values(),retry_event__isnull=False,review__isnull=False).first()
    if not progress or not ReviewDecision.objects.filter(pk=progress.retry_event_id,
            review_id=progress.review_id,review__job=job,decision__action__in=RETRY_ACTIONS).exists():
        return
    if not ReviewDecision.objects.filter(review_id=progress.review_id,actor__isnull=True,
            decision__action='retry_outcome',decision__version=2,
            decision__retry_event=str(progress.retry_event_id),decision__outcome=progress.outcome).exists():
        return
    decision=dict(action='queue_retry',version=2,previous_retry_event=str(progress.retry_event_id),
                  prior_outcome=progress.outcome,after_attempt=job.attempts)
    if batch:
        decision['batch']=batch
    progress.retry_event=ReviewDecision.objects.create(review_id=progress.review_id,actor_id=actor_id,
                                                        decision=decision)
    progress.outcome='Rechecking'
    progress.status=''
    progress.pending_trigger=None
    progress.save(update_fields=['retry_event','outcome','status','pending_trigger','updated_at'])
    dirty()


def record(job,review=None,choice=None,manual=False,track_id=None):
    from .models import ReviewDecision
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
    prior_revision=progress.revision
    prior_review = progress.review_id
    request_id=progress.retry_event_id
    linked=(previous=='Rechecking' and request_id and prior_review and
            ReviewDecision.objects.filter(pk=request_id,review_id=prior_review,review__job=job,
                                          decision__action__in=RETRY_ACTIONS).exists())
    progress.retry_event=None
    progress.pending_trigger=None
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
    if review:
        progress.outcome='Pending'
    elif manual:
        progress.outcome='Manual'
    elif linked or previous=='Recovered':
        progress.outcome='Recovered'
    elif previous not in ('','Automatic') or (not previous and ReviewDecision.objects.filter(
            review__job=job,decision__action__in=(*RETRY_ACTIONS,'retry_outcome')).exists()):
        # Missing historical links cannot establish first-time automation or recovery.
        progress.outcome='Unknown'
    else:
        progress.outcome='Automatic'
    progress.save()
    if linked:
        ReviewDecision.objects.create(review_id=prior_review,actor=None,decision={
            'action':'retry_outcome','version':2,'outcome':progress.outcome,'engine':group.get('engine'),
            'retry_event':str(request_id),'attempt':job.attempts,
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
        links=choice.get('provider_link') or {}
        release=choice.get('release_id') or links.get('release_id')
        track=choice.get('track_id') or links.get('track_id')
        # A raw placement can still fail quality review or retention. Keep
        # its independent provider and folder signals separate from audio.
        scoped=[]
        for kind,external in (('release',release),('track',track),('recording',rec)):
            if mbid(external):
                scoped.append(digest(kind,mbid(external)))
        alias=edition_key(text.get('album'),text.get('albumartist'))
        folder=data.get('original_folder')
        if folder and alias:
            scoped.append(digest('continuous',folder,alias))
        # Replaying the same placement is not new evidence. Bind the internal
        # track chosen by registration, including provider-originated choices.
        revision=fingerprint([str(track_id),data.get('sha256'),release,track,rec])
        if track_id:
            progress.revision=revision
            progress.save(update_fields=['revision'])
        if track_id and revision!=prior_revision:
            signal([album_key(text.get('album')),folder,*scoped,
                    *(digest('acoustic-asset',v) for v in group.get('matching_assets',[]))],
                   'Manual placement' if manual else 'Related placement',
                   scoped=scoped,fact=dict(job=str(job.pk),track=str(track_id),revision=revision,
                                           awaiting_audio=keys_for_audio(data)))
    dirty()


def keys_for_audio(data):
    from .associations import scopes
    return {k:v for k,v in scopes(data).items() if k in ('bytes','album')}


def permanent_audio(job,location):
    """Publish exact evidence with the placement commit or verified reuse."""
    if (job.kind not in ('adopt','raw') or location.role not in ('pre-share','jellyfin','share')
            or not location.track_id or str(location.track_id)!=job.result.get('track_id')):
        return
    data=job.result.get('analysis') or {}
    scopes=keys_for_audio(data)
    if not scopes:
        return
    loc=(Location.objects.select_for_update(of=('self',)).select_related('asset')
         .filter(pk=location.pk,track_id=location.track_id,role=location.role,present=True,
                 asset_id=location.asset_id,asset__isnull=False,generation=location.generation)
         .only('id','asset__sha256','asset__pcm_sha256').first())
    if not loc:
        return
    # Tag-only stages usually change the file digest. They can still supply
    # exact PCM evidence, but must never announce the original bytes.
    keys=[]
    if 'bytes' in scopes and data.get('sha256')==loc.asset.sha256:
        keys.append(scopes['bytes'])
    if 'album' in scopes and pcm.key(data.get('canonical_pcm'))==loc.asset.pcm_sha256:
        keys.append(scopes['album'])
    if not keys:
        return
    owner=IdentityProgress.objects.select_for_update().filter(
        pk=job.pk,outcome__in=('Automatic','Manual','Recovered')).first()
    if not owner or not owner.revision:
        return
    # The two roles and interrupted registration can supply the same proof.
    # Deduplicate against durable history, not a disposable dispatch notice.
    revision=fingerprint([owner.revision,sorted(keys)])
    notices=Evidence.objects.filter(job=job,kind='permanent_identity_notice')
    if notices.filter(payload__revision=revision).exists():
        return
    Evidence.objects.create(job=job,kind='permanent_identity_notice',payload={
        'revision':revision,'location':str(loc.pk),'asset':str(loc.asset_id),'keys':keys})
    signal(keys,'Manual placement' if owner.outcome=='Manual' else 'Related placement',
           scoped=keys,fact=dict(job=str(job.pk),track=str(location.track_id),revision=owner.revision,
                                 audio={kind:key for kind,key in scopes.items() if key in keys}))


def enabled_audio(scopes,config):
    return {scopes[kind] for kind,setting in (('bytes','IDENTIFY_EXACT_BYTES'),('album','IDENTIFY_EXACT_PCM'))
            if scopes.get(kind) and config[setting]}


def permanent_available(trigger,job,config,*,lock=False):
    """Recheck the exact method available to local_identity.matches, including older notices."""
    if trigger['reason'] not in ('Manual placement','Related placement'):
        return True
    evidence=trigger['evidence']
    data=job.result.get('analysis') or {}
    scopes=keys_for_audio(data)
    required=enabled_audio(scopes,config).intersection(evidence['scoped'])
    if not required:
        return 'audio' not in evidence['fact']
    track=mbid(evidence['fact'].get('track'))
    asset_id=mbid(job.result.get('asset_id'))
    if not track or not asset_id:
        return False
    assets=AudioAsset.objects.filter(pk=asset_id,sha256=data.get('sha256'))
    copies=Location.objects.filter(
        Q(role='pre-share',root=config['PRE_SHARE_DIRECTORY_PATH']) |
        Q(role='jellyfin',root=config['JELLYFIN_MUSIC_LIBRARY_DIRECTORY_PATH']) |
        Q(role='share',root=config['SHARE_DIRECTORY_PATH']),
        track_id=track,present=True,asset__isnull=False).exclude(pk=job.location_id)
    if lock:
        assets=assets.select_for_update(skip_locked=True)
    original=assets.only('pk','pcm_sha256').first()
    if not original:
        return False
    exact=Q(pk__in=[])
    if scopes.get('bytes') in required:
        exact |= Q(asset_id=original.pk)
    elif copies.filter(asset_id=original.pk).exists():
        # The local matcher ranks this entire placement as exact bytes
        # before looking for PCM, even if a second copy has different tags.
        return False
    if (scopes.get('album') in required and original.pcm_sha256
            and pcm.key(data.get('canonical_pcm'))==original.pcm_sha256):
        exact |= Q(asset__pcm_sha256=original.pcm_sha256) & ~Q(asset_id=original.pk)
    if lock:
        copies=copies.select_for_update(of=('self','asset'),skip_locked=True)
    return copies.filter(exact).select_related('asset').only('pk','asset__id').first() is not None


def dirty():
    StatisticsDirty.objects.update_or_create(key='identification',defaults={'source':'identification'})


def eligible(config,setting):
    return (config['IDENTIFY_WATCH'] and config['IDENTIFY_WATCH_RETRY']
            and config.get(setting) and config['IDENTIFY_PROFILE']!='review')


def policy_revision(config):
    from .identification_policy import snapshot
    roots={k:v for k,v in config.items() if k.endswith('_DIRECTORY_PATH') and k!='BACKUP_DIRECTORY_PATH'}
    return fingerprint([snapshot(config),roots,config['REVIEW_RETENTION'],config['MEDIA_WRITE_ENABLED']])


def restore_marker(event):
    return [event.pk,event.created_at.isoformat()] if event else None


def case_revision(progress,review,job):
    return fingerprint([str(job.pk),job.updated_at.isoformat(),job.generation,job.signature,
                        str(job.location_id),str(review.pk),review.updated_at.isoformat(),
                        str(review.held_location_id),progress.revision])


def validated(reason,evidence):
    if not isinstance(evidence,dict) or evidence.get('version')!=1:
        return False
    scoped=evidence.get('scoped')
    fact=evidence.get('fact')
    return (isinstance(scoped,list) and bool(scoped) and all(isinstance(k,str) and k for k in scoped)
            and isinstance(fact,dict) and bool(fact.get('revision'))
            and evidence.get('revision')==fingerprint([reason,scoped,fact]))


@transaction.atomic
def dispatch(config):
    from .backups import latest_restore
    event=IdentityNotice.objects.select_for_update(skip_locked=True).order_by('pk').first()
    if not event:
        return
    setting=WATCH_SETTINGS.get(event.reason)
    if not config['IDENTIFY_WATCH'] or not config.get(setting):
        event.delete()
        return
    query=Q(pk__in=[])
    for key in event.keys:
        query |= Q(keys__contains=[key])
    rows=IdentityProgress.objects.filter(query,outcome='Pending',review__state='pending',
        updated_at__lte=event.created_at,job__state='review',job__step='identity_review')
    if event.cursor:
        rows=rows.filter(job_id__gt=event.cursor)
    # Lock only progress rows in stable order. Do not load all source analyses
    # for a broad album-title hint or invert the worker's job lock order.
    items=list(rows.select_for_update(of=('self',)).select_related('job','review').only(
        'status','automatic','revision','keys','pending_trigger','job__updated_at','job__generation',
        'job__signature','job__location_id','review__updated_at','review__held_location_id'
        ).order_by('job_id')[:128])
    restored=latest_restore()
    automatic=(eligible(config,setting) and validated(event.reason,event.evidence)
               and (not restored or event.created_at>restored.created_at))
    # A matching embedded ID or folder in the same placement notice must
    # not pre-empt that producer's forthcoming exact-audio evidence.
    fact=event.evidence['fact'] if automatic else {}
    waiting=enabled_audio(fact.get('awaiting_audio',{}),config)
    scoped=set(event.evidence['scoped']) if automatic else set()
    if 'audio' in fact:
        scoped.intersection_update(enabled_audio(fact['audio'],config))
    policy=policy_revision(config)
    changed=[]
    for item in items:
        pending=item.pending_trigger if isinstance(item.pending_trigger,dict) else {}
        if (item.status=='Evaluate' and type(pending.get('notice')) is int
                and pending['notice']>=event.pk):
            continue
        if (automatic and not item.automatic and waiting.isdisjoint(item.keys)
                and str(item.job_id)!=fact.get('job') and not scoped.isdisjoint(item.keys)):
            item.pending_trigger=dict(notice=event.pk,category=setting,reason=event.reason,
                evidence=event.evidence,case=case_revision(item,item.review,item.job),
                policy=policy,restore=restore_marker(restored))
            item.status='Evaluate'
        elif item.status!='Evaluate':
            item.status=event.reason
            item.pending_trigger=None
        else:
            # A newer title-only hint cannot cancel stronger pending evidence.
            continue
        changed.append(item)
    IdentityProgress.objects.bulk_update(changed,['status','pending_trigger'],batch_size=128)
    if len(items)<128:
        event.delete()
    else:
        event.cursor=items[-1].job_id
        event.save(update_fields=['cursor'])


def current_change(trigger,job,review,config,*,suggestion=None):
    """Rebuild the relationship from the pending source and verify its producer."""
    from . import associations, acoustid, providers
    from .models import Edition, ProviderLimit, Recording, Track
    reason=trigger['reason']
    data=job.result.get('analysis') or {}
    tags=data.get('tags') or {}
    evidence=trigger['evidence']
    fact=evidence['fact']
    keys=set(evidence['scoped'])
    revision=fact['revision']
    if reason=='Provider recovered':
        provider=fact.get('provider')
        if provider not in providers.RECOVERY_PROVIDERS or 'provider/'+provider not in keys_for(data):
            return False
        if provider=='acoustid':
            if not config['IDENTIFY_ACOUSTID']:
                return False
            scope=acoustid.current_revision()
        else:
            if config['IDENTIFY_MUSICBRAINZ']=='off':
                return False
            scope=fingerprint(providers.lookup_context(provider,config)['scope'])
        if fact.get('scope')!=scope:
            return False
        health=ProviderLimit.objects.select_for_update().filter(pk=provider).values_list(
            'health',flat=True).first() or {}
        return (health.get('recovery_revision')==revision and health.get('outage_after') is None
                and not health.get('cooldown_until'))

    scopes=associations.matching_scopes(data,config)
    if reason=='Approved suggestion':
        scope=fact.get('scope')
        return bool(suggestion and suggestion.proof==fact and scopes.get(scope) in keys
                    and associations.current(suggestion,data,config))

    if reason=='Local edition confirmed':
        if not config['IDENTIFY_CATALOG'] or scopes.get('edition_alias') not in keys:
            return False
        from .catalog_search import single
        edition=Edition.objects.select_for_update(of=('self',)).filter(pk=mbid(fact.get('edition')) or None,
            album__merged_into__isnull=True,local_state='confirmed',provenance__expected_list=revision).first()
        if not edition or edition_key(edition.title,edition.album_artist_credit) not in keys:
            return False
        disc=matching.number_key(single(tags,'discnumber')) or '1'
        position=matching.number_key(single(tags,'tracknumber'))
        if not all(v.isdecimal() and len(v)<10 and int(v)>0 for v in (disc,position)):
            return False
        title=single(tags,'title')
        return bool(title and Track.objects.filter(edition=edition,disc=int(disc),position=int(position),
                                                   title__iexact=title).exists())

    linked=set(embedded_keys(tags))
    if reason in ('Related placement','Manual placement'):
        if config['IDENTIFY_EXACT_BYTES']:
            linked.add(scopes.get('bytes'))
        if config['IDENTIFY_EXACT_PCM']:
            linked.add(scopes.get('album'))
        if config['IDENTIFY_CATALOG'] or config['IDENTIFY_MUSICBRAINZ']=='standard':
            linked.add(scopes.get('continuous'))
    if not keys.intersection(linked):
        hits=acoustid.competition(data.get('acoustid'),config)['hits']
        if (not keys.intersection(digest('recording',mid) for mid in hits)
                or not acoustid.current(data,lock=True)):
            return False
    if reason=='Recording link':
        if not config['IDENTIFY_CATALOG']:
            return False
        link=Recording.objects.select_for_update().filter(pk=mbid(fact.get('recording')) or None,
            provenance__link_revision=revision).values_list('provenance__local_link',flat=True).first()
        return isinstance(link,dict) and digest('recording',link.get('recording')) in keys
    source=mbid(fact.get('job'))
    track=mbid(fact.get('track'))
    if (not source or not track or source==str(job.pk)
            or review.reviewcandidate_set.filter(evidence__local_track_id=track).exists()):
        return False
    # The new placement must still belong to that source, even if another
    # notice for it has not yet reached this job's dispatch page.
    producer=IdentityProgress.objects.filter(
        pk=source,revision=revision,outcome__in=('Manual','Automatic','Recovered'),
        job__result__track_id=track)
    if producer.select_related('job').only('job__id').select_for_update(
            of=('self','job'),skip_locked=True).first():
        return True
    # Preserve the notice across a concurrent producer commit.
    return None if producer.exists() else False


def source_locations(row):
    def version(loc):
        return (loc.root,loc.role,loc.relative_path,loc.asset_id,loc.generation,
                loc.signature,loc.portable_signature,loc.present)
    observed={loc.pk:version(loc) for loc in (row.job.location,row.held_location) if loc}
    locked=Location.objects.select_for_update(skip_locked=True).filter(pk__in=observed).order_by('pk')
    return observed=={loc.pk:version(loc) for loc in locked}


_evaluate_after=None


def next_evaluation():
    """A temporarily unavailable copy must not monopolize the maintenance loop."""
    global _evaluate_after
    rows=IdentityProgress.objects.filter(status='Evaluate').select_related(
        'review__job__location','review__held_location').order_by('job_id')
    item=rows.filter(job_id__gt=_evaluate_after).first() if _evaluate_after else None
    item=item or rows.first()
    _evaluate_after=item.job_id if item else None
    return item


def tick(stop):
    from .configuration import effective
    from . import reviews, identification_wait, restore_dispatch
    from .backups import latest_restore
    from .provider_keys import lock_acoustic_revision
    if stop.is_set() or not (IdentityNotice.objects.exists() or IdentityProgress.objects.filter(status='Evaluate').exists()):
        return
    config=effective()
    for _ in range(12):
        if stop.is_set() or not IdentityNotice.objects.exists():
            break
        dispatch(config)
    if (Control.objects.filter(pk=1).filter(Q(paused=True)|Q(review_sweeping=True)).exists()
            or restore_dispatch.blocked()):
        return
    item=next_evaluation()
    if not item:
        return
    row=item.review
    trigger=item.pending_trigger if isinstance(item.pending_trigger,dict) else {}
    if not row:
        IdentityProgress.objects.filter(pk=item.pk,status='Evaluate',review__isnull=True).update(
            status='Case changed',pending_trigger=None)
        return
    reason=trigger.get('reason','')
    setting=WATCH_SETTINGS.get(reason) if isinstance(reason,str) else None
    permitted=(setting and setting==trigger.get('category') and eligible(config,setting)
        and type(trigger.get('notice')) is int and trigger['notice']>0
        and validated(reason,trigger.get('evidence')) and not item.automatic
        and trigger.get('case')==case_revision(item,row,row.job)
        and trigger.get('policy')==policy_revision(config)
        and trigger.get('restore')==restore_marker(latest_restore())
        and row.state=='pending' and not identification_wait.constrained(row.job))
    suggestion=None
    if permitted and reason=='Approved suggestion':
        # Only newly discoverable evidence justifies spending this job's one
        # automatic retry. Resolve cache details before taking any write locks.
        from . import associations
        data=row.job.result.get('analysis') or {}
        if isinstance(data.get('technical'),dict) and isinstance(data.get('tags'),dict):
            suggestion,_=associations.prepare((),data,config)
    # Do not repeatedly hash a review source while its matching permanent
    # observation is unavailable. A positive probe is rechecked under lock.
    ready=permitted and permanent_available(trigger,row.job,config)
    available=(reviews.observe_source(row,config)
               if ready and (reason!='Approved suggestion' or suggestion) else None)
    with transaction.atomic():
        # Credential saves take the exclusive revision fence before Control.
        if permitted:
            lock_acoustic_revision()
        control=Control.objects.select_for_update().get(pk=1)
        if stop.is_set() or control.paused or control.review_sweeping or restore_dispatch.blocked():
            return
        job=Job.objects.select_for_update().get(pk=item.job_id)
        locked=Review.objects.select_for_update().get(pk=row.pk)
        if locked.job_id==job.pk:
            locked.job=job
        current=IdentityProgress.objects.select_for_update().get(pk=item.pk)
        if (current.status!='Evaluate' or current.review_id!=row.pk
                or current.pending_trigger!=item.pending_trigger):
            return
        active=effective()
        if (not permitted or not eligible(active,setting) or policy_revision(active)!=trigger['policy']
                or trigger.get('restore')!=restore_marker(latest_restore()) or current.automatic
                or current.outcome!='Pending' or current.retry_event_id or locked.job_id!=job.pk
                or locked.state!='pending' or job.state!='review' or job.step!='identity_review'
                or case_revision(current,locked,job)!=trigger['case'] or identification_wait.constrained(job)):
            current.status='Case changed'
        elif not source_locations(row):
            # A busy or replaced source requires a fresh observation.
            return
        elif (change:=current_change(trigger,job,locked,active,suggestion=suggestion)) is None:
            return
        elif not change:
            current.status=reason
        elif not ready or not permanent_available(trigger,job,active,lock=True):
            # Keep this exact trigger pending, without consuming the one
            # automatic request or treating the target source as missing.
            return
        elif not available or not reviews.sources_locked([locked],{locked.pk:available}):
            control.review_sweeping=True
            control.save(update_fields=['review_sweeping','updated_at'])
            current.status='Source unavailable'
        else:
            if stop.is_set():
                return
            reviews.retry_or_dismiss(None,locked,job,'retry',reconsider=True)
            current.automatic+=1
            current.status='Queued'
            Event.objects.create(job=job,kind='identity_reconsidered',message='New related evidence',
                data=dict(previous_revision=current.revision,category=setting,notice=trigger['notice'],
                          evidence_revision=trigger['evidence']['revision']))
        current.pending_trigger=None
        # retry_or_dismiss owns the retry event and outcome on this same row.
        current.save(update_fields=['status','pending_trigger','automatic'])


def snapshot():
    rows=IdentityProgress.objects.annotate(current_outcome=projected_outcome()).values(
        'current_outcome','stage','reason','profile','family','category','job__kind').annotate(n=Count('job'))
    result={k:{} for k in ('outcome','stage','reason','profile','family','category','job__kind')}
    for row in rows.iterator():
        for key,counts in result.items():
            label=row['current_outcome' if key=='outcome' else key]
            if label:
                counts[label]=counts.get(label,0)+row['n']
    total=sum(result['outcome'].values())
    pending=result['outcome'].get('Pending',0)
    placed=sum(result['outcome'].get(k,0) for k in ('Automatic','Recovered'))
    manual=result['outcome'].get('Manual',0)
    return dict(breakdown=result,total=total,per_thousand=round(pending*1000/total,1) if total else None,
                automatic_rate=round(100*placed/total,1) if total else None,
                manual_rate=round(100*manual/total,1) if total else None)

