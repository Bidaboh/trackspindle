"""Paginated album completeness and publication management."""
from uuid import UUID
from urllib.parse import urlencode
from django.contrib.auth.decorators import login_required
from django.core.paginator import Paginator
from django.core import signing
from pathlib import Path
from django.db import transaction
from django.db.models import Count, Exists, F, OuterRef, Q, Subquery, CharField, Case, When, BooleanField
from django.db.models.fields.json import KeyTextTransform
from django.db.models.functions import Cast
from django.http import Http404,HttpResponse, HttpResponseForbidden
from django.shortcuts import render,redirect,get_object_or_404
from django.views.decorators.http import require_POST, require_safe
from .configuration import effective
from .models import Artwork,Control,Edition,Event,Job,Location,Profile,Publication,Track,FileOperation,MaintenanceEvent,Review
from . import publication,conversion
from .album_browse import albums, jellyfin_sources, safe_return, url, ISSUES
from .library_browse import library_page, page_size
from django.views.decorators.cache import never_cache

def linked_reviews(config):
    """Pending confirmed placements; holds outlive a replaced raw observation."""
    roots=Q()
    for role,setting in (('raw','RAW_FILES_DIRECTORY_PATH'),('pre-share','PRE_SHARE_DIRECTORY_PATH'),
                         ('jellyfin','JELLYFIN_MUSIC_LIBRARY_DIRECTORY_PATH'),('share','SHARE_DIRECTORY_PATH')):
        roots |= Q(job__location__role=role,job__location__root=config[setting])
    base=Review.objects.filter(state='pending',job__state='review',job__kind__in=['raw','adopt'])
    current=base.filter(job__location__present=True,job__generation=F('job__location__generation')).filter(roots)
    held=base.filter(held_location__role='hold',held_location__root=config['PRE_SHARE_DIRECTORY_PATH'],
        held_location__present=True).annotate(recorded_track=KeyTextTransform('track_id','job__result'))
    return current,held


def returned_reviews(**tracks):
    # Detached locations no longer point at a track. Use the explicit rejected
    # placement rather than inferring the track from candidate evidence.
    return Review.objects.filter(state='pending', job__state='review',
        placementreturn__restored_at=None, **tracks)


def possible_reviews(rows, edition, config):
    # Candidate evidence never participates in the availability or work counts.
    from .models import ExternalIdentity, ReviewCandidate
    missing = {r.pk:r for r in rows if not r.retained}
    if not missing or edition.local_state:
        return
    ids = ExternalIdentity.objects.filter(provider='musicbrainz')
    releases = list(ids.filter(kind='edition',entity_id=edition.pk).values_list('external_id',flat=True).distinct()[:2])
    if len(releases)!=1 or not releases[0] or ids.filter(kind='edition',external_id=releases[0]).exclude(entity_id=edition.pk).exists():
        return
    slots = {(mid,missing[pk].disc,missing[pk].position):missing[pk] for mid,pk in
             ids.filter(kind='track',entity_id__in=missing).values_list('external_id','entity_id') if mid}
    if not slots:
        return
    current,held = linked_reviews(config)
    candidates = ReviewCandidate.objects.filter(
        Q(review_id__in=current.values('pk')) | Q(review_id__in=held.values('pk')),
        review__job__step='identity_review', evidence__release_id=releases[0],
        evidence__edition_match=True, evidence__placement_match=True,
        evidence__track_id__in=[key[0] for key in slots]).order_by('review_id','pk')
    for pk,e in candidates.values_list('review_id','evidence').iterator():
        if e.get('manual_lookup') or not isinstance(e.get('track_id'),str) or any(
                type(e.get(k)) is not int for k in ('disc','position')):
            continue
        row = slots.get((e['track_id'],e['disc'],e['position']))
        if row:
            if not hasattr(row,'possible_reviews'):
                row.possible_reviews = []
            if pk not in row.possible_reviews:
                if len(row.possible_reviews)<3:
                    row.possible_reviews.append(pk)
                else:
                    row.more_possible = True


def edition_tracks(edition,config):
    """Availability and explicitly linked source work, not guessed placements."""
    eligible=publication.eligible_sources(config).filter(track_id=OuterRef('pk'))
    jellyfin=jellyfin_sources(config)
    roots=Q()
    for role,setting in (('raw','RAW_FILES_DIRECTORY_PATH'),('pre-share','PRE_SHARE_DIRECTORY_PATH'),
                         ('jellyfin','JELLYFIN_MUSIC_LIBRARY_DIRECTORY_PATH'),('share','SHARE_DIRECTORY_PATH')):
        roots |= Q(location__role=role,location__root=config[setting])
    jobs=Job.objects.filter(location__track_id=OuterRef('pk'),generation=F('location__generation'),
        location__present=True,kind__in=['raw','adopt']).filter(roots)
    current,held=linked_reviews(config)
    # Current source jobs use the indexed location/track relationship. A
    # pending held review's stored accepted track ID is independent of the
    # current raw path. Use an uncorrelated active-review membership set
    # instead of scanning all review history for every expected track.
    current_review=Exists(current.filter(job__location__track_id=OuterRef('pk')))
    returned=Exists(returned_reviews(placementreturn__track_id=OuterRef('pk')))
    held_tracks=held.order_by().values('recorded_track')
    # A completed better-version rejection is an expected quality-protection
    # decision, not a defect in the retained album. Do not let a newer rejected
    # candidate mask an older actionable blocker. A retry can retain its old
    # step, so keep newer errors and unfinished/conflicting file intents visible.
    outstanding = FileOperation.objects.filter(job_id=OuterRef('pk'), state__in=['pending','conflict'])
    blocked = jobs.filter(state='blocked').exclude(
        Q(step='better_version_exists', error='') & ~Exists(outstanding)
    ).order_by('-updated_at','pk')
    failed=jobs.filter(state='failed').order_by('-updated_at','pk')
    processing=jobs.filter(state__in=['queued','running']).order_by('-updated_at','pk')
    return Track.objects.filter(edition=edition).alias(track_key=Cast('pk',output_field=CharField())).annotate(
        retained=Exists(eligible), jellyfin_copy=Exists(jellyfin),
        verified_source=Exists(eligible.filter(asset__quality__lossless__verified_genuine=True)),
        inconclusive_source=Exists(eligible.filter(asset__quality__lossless__verdict='INCONCLUSIVE',
                                                  asset__quality__lossless__scan_validated=True)),
        has_review=Case(When(current_review | returned,then=True),
            When(track_key__in=Subquery(held_tracks),then=True),default=False,output_field=BooleanField()),
        blocked_id=Subquery(blocked.values('pk')[:1]),
        failed_id=Subquery(failed.values('pk')[:1]),
        processing_id=Subquery(processing.values('pk')[:1]),
    )


def page_sources(rows,config):
    """Show one source per visible placement without choosing among alternatives."""
    visible={row.pk:row for row in rows if row.retained}
    sources=publication.eligible_sources(config).filter(track_id__in=visible.keys()
    ).select_related('asset').only('id','track_id','relative_path','asset__quality','asset__technical'
    ).order_by('track_id','asset_id','pk').distinct('track_id','asset_id')
    for loc in sources.iterator(chunk_size=100):
        if publication.source_eligibility_issue(loc.asset):continue
        row=visible[loc.track_id]
        row.source_count=getattr(row,'source_count',0)+1
        if row.source_count==1 or str(loc.asset_id)==row.provenance.get('preferred_pre_share_asset'):
            row.source_example=loc
    for row in visible.values():
        if getattr(row,'source_count',0):
            loc=row.source_example
            row.source_preferred=str(loc.asset_id)==row.provenance.get('preferred_pre_share_asset')
            row.compatible_profiles=[pid for pid in conversion.PROFILES if conversion.catalog_plan(pid,loc)['action']!='INCOMPATIBLE']


def page_reviews(rows,config):
    """Choose the latest linked case per visible track without per-row queries."""
    if not rows:return {}
    ids=[row.pk for row in rows]
    current,held=linked_reviews(config)
    latest={}
    detached=returned_reviews(placementreturn__track_id__in=ids)
    for field,qs in (('job__location__track_id',current.filter(job__location__track_id__in=ids)),
                     ('placementreturn__track_id',detached.distinct()),
                     ('recorded_track',held.filter(recorded_track__in=[str(pk) for pk in ids]))):
        for item in qs.order_by('-created_at','pk').values('pk','reason','created_at',field).iterator(chunk_size=200):
            key=str(item[field])
            previous=latest.get(key)
            if previous is None or item['created_at']>previous['created_at'] or (item['created_at']==previous['created_at'] and item['pk']<previous['pk']):
                latest[key]=item
    return latest


def copy_salt(request, edition_id):
    return f'native.external-copy.{request.user.pk}.{request.session.session_key}.{edition_id}'


def reviewed_copy(request, edition_id):
    """Accept only one server-generated proposal, never a user-supplied destination."""
    from .confirmations import payload
    fields = payload(request)
    if len(fields) != 1 or fields[0][0] != 'external_copy_ticket' or len(fields[0][1]) != 1:
        raise signing.BadSignature('Invalid copy selection')
    reviewed = signing.loads(fields[0][1][0], salt=copy_salt(request, edition_id), max_age=900)
    if not isinstance(reviewed, dict) or len(reviewed) != 1 or next(iter(reviewed)) not in conversion.PROFILES:
        raise signing.BadSignature('Invalid copy scope')
    return reviewed


def destination_preview(request, edition, pid, config, history):
    """One staff-selected profile. No probes, mutation or ownership inference."""
    from . import external_publication as ext, retention
    root = retention.role_root(config, 'share')
    preview = {'profile': pid}
    try:
        dest = retention.safe_path(root, publication.album_relative(edition, pid, config))
        preview['pending'] = publication.publication_path_intents(root, dest).exists()
        tracks = Track.objects.filter(edition=edition).only('pk')
        inventory = ext.inspect(root, dest, tracks, config, history=history)
        preview['counts'] = {**inventory.counts, **inventory.issues}
        preview['files'] = Paginator(sorted(inventory.entries.items()), 50).get_page(request.GET.get('files'))
    except FileNotFoundError:
        preview['warning'] = 'Directory or entry missing. Check configured paths and rescan before making a decision.'
    except (OSError, ValueError):
        preview['warning'] = 'Cannot safely inspect the current directory. Check access, names and symbolic links.'
    return preview


@login_required
@require_safe
@never_cache
def detail(request,pk):
    from .metadata_fields import safe_display
    edition=get_object_or_404(Edition.objects.select_related('album_artist','album'),pk=pk)
    from . import edition_status
    edition.edit_title=safe_display(edition.title) or ''
    edition.edit_credit=safe_display(edition.album_artist_credit) or ''
    edition.display_artist=safe_display(edition.album_artist.name) if edition.album_artist else ''
    edition.edit_date=safe_display(edition.date) or ''
    config=effective()
    edition.inactive = edition_status.inactive(config).filter(pk=edition.pk).exists()
    tracks=edition_tracks(edition,config)
    attention=Q(has_review=True)|Q(blocked_id__isnull=False)|Q(failed_id__isnull=False)
    blocked_or_failed=Q(blocked_id__isnull=False)|Q(failed_id__isnull=False)
    in_progress=Q(processing_id__isnull=False)
    no_linked_issue=Q(retained=False)&~(attention|in_progress)
    filters=[
        ('all','All tracks',Q()),('retained','Retained',Q(retained=True)),
        ('unavailable','No playback source',Q(retained=False,jellyfin_copy=False)),
        ('not_retained','Not retained',Q(retained=False)),('review','Needs review',Q(has_review=True)),
        ('blocked','Blocked / failed',blocked_or_failed),('processing','In progress',in_progress),
        ('missing','No lossless source — no actionable linked work',no_linked_issue),
    ]
    aggregate=tracks.aggregate(total_count=Count('pk'),playable_count=Count('pk',filter=Q(jellyfin_copy=True)|Q(retained=True)),retained_count=Count('pk',filter=Q(retained=True)),
        verified_source_count=Count('pk',filter=Q(verified_source=True)),
        inconclusive_only_count=Count('pk',filter=Q(inconclusive_source=True,verified_source=False)),
        not_retained_count=Count('pk',filter=Q(retained=False)),review_count=Count('pk',filter=Q(has_review=True)),
        blocked_count=Count('pk',filter=blocked_or_failed),processing_count=Count('pk',filter=in_progress),
        missing_count=Count('pk',filter=no_linked_issue),attention_count=Count('pk',filter=attention))
    counts={key.removesuffix('_count'):value for key,value in aggregate.items()}
    counts['unavailable'] = counts['total'] - counts['playable']
    tab = request.GET.get('tab', 'tracks')
    if tab not in ('tracks', 'publication', 'artwork', 'identity'):
        tab = 'tracks'
    from_group = request.GET.get('from_group') == '1'
    back = safe_return(request.GET.get('back', ''), group_detail=from_group)
    navigation = {'back': back, 'from_group': '1' if from_group else ''}
    back_url = (url('album-group', [edition.album_id]) if from_group else url('albums')) + '?' + back
    group_url = url('album-group', [edition.album_id])
    size = page_size(request.GET)
    selected = request.GET.get('status', 'all')
    q = request.GET.get('q', '').strip()[:512]
    focus = ''
    if request.GET.get('track'):
        try:
            focus = str(UUID(request.GET['track']))
        except ValueError:
            raise Http404
        if not Track.objects.filter(pk=focus, edition=edition).exists():
            raise Http404
        selected = 'focus'
        q = ''
        counts['focus'] = 1
        filters.append(('focus', 'Selected track', Q(pk=focus)))
    if selected not in {key for key,_,_ in filters}:
        selected = 'all'
    # Summary counts describe the whole edition, even when the list is filtered.
    track_params = {**navigation, 'size': size, 'status': selected, 'q': q, 'track': focus}
    links = [{'key': key, 'label': label, 'selected': tab == key,
              'url': '?' + urlencode({**track_params, 'tab': key})}
             for key, label in (('tracks','Tracks'), ('publication','Publication & sources'),
                                ('artwork','Artwork'), ('identity','Identity & history'))]
    status_tabs = [{'key': key, 'label': label, 'count': counts['total' if key == 'all' else key],
                   'selected': key == selected,
                   'url': '?' + urlencode({**navigation, 'tab': 'tracks', 'size': size,
                                           'status': key, 'track': focus if key == 'focus' else '', 'q': q}) + '#expected-tracks'}
                  for key, label, _ in filters]
    summary_links = {key: '?' + urlencode({**navigation, 'tab': 'tracks', 'status': key, 'size': size}) + '#expected-tracks'
                     for key, _, _ in filters if key != 'focus'}
    context = {'edition': edition, 'counts': counts, 'tab': tab, 'tabs': links, 'navigation': navigation,
               'back_url': back_url, 'group_url': group_url, 'status_tabs': status_tabs,
               'summary_links': summary_links, 'track_query': q, 'selected_status': selected,
               'focus': focus, 'section': 'albums', 'writes': config['MEDIA_WRITE_ENABLED'],
               'automatic_publication': config['AUTOMATIC_ALBUM_COMPLETION'],
               'completion_percent': counts['retained']*100//counts['total'] if counts['total'] else 0,
               'complete': bool(edition.local_state != 'draft' and counts['total'] and not counts['not_retained']),
               'cover_record': Artwork.objects.filter(edition=edition).order_by('-pk').first()}
    context['can_search_artwork']=bool(request.user.is_staff and not context['cover_record']
        and not edition.local_state and edition.provenance.get('artwork_review',{}).get('choice','automatic')=='automatic')
    if tab=='artwork' and context['cover_record']:
        from . import artwork
        try:
            path=artwork.cover_path(edition,config)
            if not artwork.managed_picture(edition,config,path):
                raise artwork.ProtectedCover('The recorded cover is unavailable in the current Jellyfin folders.')
            context['cover_record']=artwork.master_record(edition,config,path)
        except artwork.ProtectedCover as exc:
            context.update(cover_record=None,cover_warning=str(exc))
        except (OSError,ValueError,RuntimeError):
            context.update(cover_record=None,cover_warning='The recorded cover could not be verified. Review library paths.')
    profile_rows = list(Profile.objects.order_by('name').only('name', 'enabled'))
    pub_states = dict(Publication.objects.filter(edition=edition).values_list('profile_id','state'))
    context['enabled_count'] = sum(profile.enabled for profile in profile_rows)
    context['published_count'] = sum(profile.enabled and pub_states.get(profile.pk)=='published' for profile in profile_rows)
    context['external_count'] = sum(profile.enabled and pub_states.get(profile.pk)=='external' for profile in profile_rows)
    context['publication_issues'] = sum(profile.enabled and pub_states.get(profile.pk) in ISSUES for profile in profile_rows)
    # Disabled profiles can still have managed copies from earlier publication.
    context['withdrawal_pending'] = sum(state == 'withdrawal_pending' for state in pub_states.values())
    context['withdrawal_blocked'] = sum(state == 'withdrawal_blocked' for state in pub_states.values())
    context['publication_url'] = '?' + urlencode({**track_params, 'tab':'publication'}) + '#album-publication'
    if tab == 'tracks':
        predicate = next(condition for key, _, condition in filters if key == selected)
        qs = tracks.filter(predicate).select_related('recording__artist')
        from .file_details import current_sources, decision_locations
        sources = current_sources(config)
        if request.user.is_staff:
            qs = qs.annotate(returnable=Exists(sources.filter(track_id=OuterRef('pk'))))
        if q:
            qs = qs.filter(Q(title__icontains=q) | Q(recording__title__icontains=q))
        context.update(library_page(request, qs, ('disc','position','pk'), {'tab':'tracks', **track_params}))
        page = context['page']
        # Only retrieve the job/review details referenced on this page. Counts
        # above cover the entire edition and do not depend on pagination.
        rows=list(page.object_list)
        job_ids={job_id for row in rows for job_id in (row.blocked_id,row.failed_id,row.processing_id) if job_id}
        page_sources(rows,config)
        # A bounded visible-page projection. Only offer an unambiguous role source;
        # competing versions remain explicit choices in Audio catalog.
        ids=[row.pk for row in rows]
        # Surface a specific source. A different copy of the same track can
        # have a different decision, including a manual one.
        choices = decision_locations(sources.filter(track_id__in=ids), 'best_match').order_by(
            'track_id', '-edition_inferred', 'source_rank', 'pk').distinct('track_id')
        accepted = {loc.track_id:loc for loc in choices.only('id','track_id')}
        candidates=(Location.objects.filter(present=True,asset__isnull=False,role='jellyfin',
            root=config['JELLYFIN_MUSIC_LIBRARY_DIRECTORY_PATH']) |
            publication.eligible_sources(config)).filter(track_id__in=ids)
        grouped=candidates.values('track_id','role').annotate(count=Count('pk'),location=Subquery(
            candidates.filter(track_id=OuterRef('track_id'),role=OuterRef('role')).order_by('pk').values('pk')[:1]))
        by_role={(v['track_id'],v['role']):v for v in grouped}
        selections={}
        for row in rows:
            item=by_role.get((row.pk,'jellyfin')) or by_role.get((row.pk,'pre-share'))
            if item and item['count']==1:selections[row.pk]=item['location']
        playback=Location.objects.only('pk','generation','asset_id','relative_path','role').in_bulk(selections.values())
        for row in rows:row.playback=playback.get(selections.get(row.pk))
    
        review_details=page_reviews(rows,config)
        possible_reviews(rows,edition,config)
        job_details=Job.objects.only('id','step','state').in_bulk(job_ids)
        from .catalog_views import track_editor
        for row in rows:
            track_editor(row,edition,request.user)
            row.automatic_source=accepted.get(row.pk)
            row.pending_review=review_details.get(str(row.pk))
            row.blocked_job=job_details.get(row.blocked_id)
            row.failed_job=job_details.get(row.failed_id)
            row.processing_job=job_details.get(row.processing_id)
        page.object_list=rows
    elif tab == 'publication':
        publications = list(Publication.objects.filter(edition=edition).select_related('profile').order_by('profile_id'))
        records = {pub.profile_id:pub for pub in publications}
        context['profile_rows'] = [(profile, records.get(profile.pk)) for profile in profile_rows]
        pid = request.GET.get('inspect')
        if request.user.is_staff and pid in records and pid in conversion.PROFILES and (not records[pid].details.get('manifest') or records[pid].state in ('conflict', 'upgrade_pending')):
            details = records[pid].details
            history = details.get('manifest') or details.get('previous_install', {}).get('manifest', [])
            context['inspection'] = destination_preview(request, edition, pid, config, history)
        relocation_preview={}
        naming_errors=[]
        if request.user.is_staff and config['MEDIA_WRITE_ENABLED'] and edition.local_state!='draft':
            from . import naming
            root=Path(config['SHARE_DIRECTORY_PATH'])
            rule=naming.policy(config,'share')
            placements=Track.objects.filter(edition=edition).select_related('edition__album_artist','recording__artist')
            for pub in publications:
                if not pub.profile.enabled or pub.state in ('withdrawal_pending', 'withdrawal_blocked', 'withdrawn'):
                    continue
                if (pub.profile_id in conversion.PROFILES and pub.details.get('external_destination')
                        and not pub.details.get('manifest')):
                    try:
                        proposal = publication.external_copy_proposal(pub, edition, config)
                    except (ValueError, OSError):
                        pub.copy_problem = 'Check both paths, pending file operations and current library findings before requesting a new copy.'
                    else:
                        if proposal:
                            pub.copy_preview = proposal
                            pub.copy_ticket = signing.dumps({pub.profile_id: proposal}, salt=copy_salt(request, edition.pk))
                if not pub.details.get('manifest') or not pub.details.get('directory'):continue
                try:
                    old=pub.details['directory']
                    new=str(root/publication.album_relative(edition,pub.profile_id,config))
                    if old!=new:
                        publication.publication_names(Path(new).relative_to(root),pub.profile_id,rule,placements,config)
                        change={'old':old,'new':new,'manifest':publication.manifest_hash(pub.details['manifest'])}
                        if rule['preset']=='custom':change['naming']=rule
                        relocation_preview[pub.profile_id]=change
                except ValueError as exc:naming_errors.append(str(exc))
        relocation_ticket=signing.dumps(relocation_preview,salt=f'native.share-layout.{request.user.pk}.{request.session.session_key}.{edition.pk}') if relocation_preview else ''
        context.update(relocation_preview=relocation_preview, relocation_ticket=relocation_ticket,
                       naming_errors=naming_errors)
    elif tab == 'identity':
        # Show only validated recorded release IDs and leave arbitrary evidence to the existing protected evidence view.
        from .models import ExternalIdentity
        values = list(ExternalIdentity.objects.filter(kind='edition', entity_id=edition.pk, provider='musicbrainz')
                      .order_by('pk').values_list('external_id', flat=True)[:4])
        ids = []
        for value in values:
            try:
                ids.append(str(UUID(value)))
            except ValueError:
                ids.append('Invalid recorded release ID')
        if request.user.is_staff:
            context['date_only'] = request.GET.get('correct') == 'date'
            context['edit_snapshot'] = signing.dumps(
                album_revision(edition),
                salt=f'native.album-edit.{request.user.pk}.{edition.pk}')
        context.update(reconciliations=list(edition_status.history(edition)),release_ids=ids[:3], more_release_ids=len(ids)>3,
            metadata_requests=MaintenanceEvent.objects.filter(kind='album_metadata_request',details__edition=str(edition.pk)).order_by('-pk')[:5],
            enrichment_requests=MaintenanceEvent.objects.filter(kind='album_enrichment_request',details__edition=str(edition.pk)).order_by('-pk')[:5],
            recent_jobs=Job.objects.filter(edition=edition,kind__in=['publish','metadata_update','enrich']).order_by('-created_at')[:10])
    if request.user.is_staff and tab in ('tracks','identity') and not edition.local_state:
        from .extended_editions import proposal
        context['extra']=proposal(edition)
    return render(request, 'native/album.html', context)


def preview_sources(edition,params):
    decisions={}
    tracks,selected,missing,conflicts,reasons=publication.source_map(edition,effective(),preview=True,decisions=decisions)
    missing=set(missing)
    conflicts=set(conflicts)
    enabled=list(Profile.objects.filter(enabled=True,name__in=conversion.PROFILES).order_by('name')
                 .values_list('name',flat=True))
    compare=params.get('compare','')
    if compare not in enabled:compare=''
    counts=dict.fromkeys(enabled,0)
    rows=[]
    for track in tracks:
        key=str(track.pk)
        loc=selected.get(track.pk)
        blocked={}
        if loc:
            for name in enabled:
                plan=conversion.catalog_plan(name,loc)
                if plan['action']=='INCOMPATIBLE':
                    counts[name]+=1
                    blocked[name]=conversion.explanation(plan)
        state='missing' if key in missing else 'conflict' if key in conflicts else 'selected'
        rows.append({'track':track,'state':state,'reason':reasons.get(key),'location':loc,'blocked':blocked,
                     **decisions.get(track.pk,{})})
    filters=[('all','All tracks',len(rows)),('conflict','Source conflicts',len(conflicts)),
             ('missing','Missing sources',len(missing))]
    filters.append(('multiple','Multiple eligible versions',sum(r.get('versions',0)>1 for r in rows)))
    filters.extend((name,name+' incompatible',count) for name,count in counts.items())
    focus=params.get('show','all')
    if focus in ('missing','conflict'):
        rows=[r for r in rows if r['state']==focus]
    elif focus=='multiple':
        rows=[r for r in rows if r.get('versions',0)>1]
    elif focus in counts:
        rows=[r for r in rows if focus in r['blocked']]
    else:
        focus='all'
    page=Paginator(rows,50).get_page(params.get('page'))
    for row in page.object_list:
        if row['location']:
            row['plans']=[(pid,conversion.explanation(conversion.catalog_plan(pid,row['location'])))
                          for pid in enabled if pid not in row['blocked']]
    warning=publication.compare_manifest(edition,compare,tracks,page) if compare else ''
    return {'filters':filters,'focus':focus,'total':len(tracks),'ready':len(selected),
            'compare':compare,'comparison_warning':warning,
            'complete':bool(edition.local_state != 'draft' and tracks and not reasons),'enabled':enabled,
            'page':page}


def recorded_sources(edition,params):
    # Use recorded membership only. Changes to current tracks or eligibility
    # cannot put a different track in a historical group.
    profile=params.get('profile','')
    job=None
    if 'job' in params:
        try:
            job_id=UUID(params['job'])
        except ValueError:
            raise Http404
        job=get_object_or_404(Job.objects.only('id','result'),pk=job_id,edition=edition,kind='publish')
        result=job.result
        check=result.get('profile_checks',{}).get(profile,{})
    else:
        result=get_object_or_404(Publication,edition=edition,profile_id=profile).details
        check=result.get('profile_check',{})
    group=None
    issues=result.get('source_issues',{})
    if 'group' in params:
        group=next((g for g in check.get('groups',[]) if g.get('blocked') and
                    g.get('group_id') and g['group_id']==params['group']),None)
        if not group:
            raise Http404('This source check has changed. Reopen the profile results.')
        ids=group['track_ids']
        conflicts=set()
    else:
        conflicts=set(result.get('conflicts',[]))
        ids=result.get('conflicts',[])+result.get('missing',[])
    page=Paginator(ids,50).get_page(params.get('page'))
    tracks={str(t.pk):t for t in Track.objects.filter(edition=edition,pk__in=page.object_list)
            .only('title','disc','position')}
    page.object_list=[{'track':tracks.get(key),'key':key,'reason':group['reason'] if group else issues.get(key),
                       'state':'incompatible' if group else 'conflict' if key in conflicts else 'missing'}
                      for key in page.object_list]
    return {'recorded':True,'job':job,'profile':profile,'group':group,'page':page}


@login_required
def source_report(request,pk):
    edition=get_object_or_404(Edition,pk=pk)
    params=request.GET.copy()
    if 'job' in params or 'profile' in params:
        context=recorded_sources(edition,params)
    else:
        context=preview_sources(edition,params)
    params.pop('page',None)
    return render(request,'native/source_report.html',{**context,'edition':edition,
                  'section':'albums','query':params.urlencode()})


@login_required
@require_POST
def request_publication(request,pk):
    from .confirmations import problem as confirmation_problem
    from .restore_dispatch import staff_allowed
    if not request.user.is_staff:
        return HttpResponseForbidden()
    config=effective()
    if not config['MEDIA_WRITE_ENABLED']:
        return confirmation_problem(request, 'Media writes are disabled')
    relocating=request.POST.get('relocate')=='1'
    copying='external_copy_ticket' in request.POST
    if copying and (relocating or getattr(request, 'confirmed_action', None) != 'COPY PROFILE'):
        return confirmation_problem(request, 'Review one independent copy before submitting.', status=400)
    if not copying and not relocating and ('_approval' in request.POST or 'relocation_ticket' in request.POST):
        return confirmation_problem(request, 'The publication request changed. Review the album again.', status=400)
    if relocating and getattr(request, 'confirmed_action', None)!='RELOCATE':
        return HttpResponse('Confirm the action to approve changed share album directories',status=400)
    with transaction.atomic():
        control=Control.objects.select_for_update().get(pk=1)
        if not staff_allowed(request.user.pk, config, reconciled=True):
            return confirmation_problem(request, 'Access, settings or restore status changed. Reload this album.')
        edition=get_object_or_404(Edition.objects.select_for_update(),pk=pk)
        if edition.local_state == 'draft':
            return confirmation_problem(request, 'Confirm the local tracklist before publication')
        if not control.adoption_scanned or control.adoption_error:
            return confirmation_problem(request, 'Initial adoption must finish first')
        from .models import MetadataRequestItem
        if MetadataRequestItem.objects.filter(edition=edition,kind='edition',outcome='pending',request__state='running').exists():
            return confirmation_problem(request, 'Finish or stop the active metadata request for this album first')
        if Job.objects.filter(edition=edition,kind='publish',state__in=['queued','running']).exists():
            return redirect('album',pk=pk)
        pending=FileOperation.objects.filter(job__edition=edition,job__kind__in=['publish','metadata_update'],state__in=['pending','conflict']).select_related('job').first()
        if pending:
            return redirect('job',pk=pending.job_id)
        if copying:
            try:
                reviewed = reviewed_copy(request, pk)
                pid = next(iter(reviewed))
                pub = (Publication.objects.select_for_update().select_related('profile')
                       .get(edition=edition, profile_id=pid, profile__enabled=True))
                current = publication.external_copy_proposal(pub, edition, config)
            except (signing.BadSignature, Publication.DoesNotExist, ValueError, OSError):
                return confirmation_problem(request, 'The paths or approval are unavailable. Reopen the album and review this profile again.')
            if not current or current != reviewed[pid]:
                return confirmation_problem(request, 'The destination or prior verification changed. Review this profile again.')
            job = Job.objects.create(kind='publish', edition=edition, step='publication_queued',
                                     result={'external_copy': reviewed})
            Event.objects.create(job=job, kind='manual_publication', message='Independent share copy requested',
                                 data={'actor': request.user.pk, 'external_copy': reviewed})
            return redirect('job', pk=job.pk)
        relocation={}
        if relocating:
            from . import retention
            root=retention.role_root(config,'share')
            placements=Track.objects.filter(edition=edition).select_related('edition__album_artist','recording__artist')
            try:
                for pub in Publication.objects.filter(edition=edition,profile__enabled=True):
                    if not pub.details.get('manifest') or not pub.details.get('directory'):continue
                    old=publication.recorded_directory(root,pub.details['directory'],pub.profile_id)
                    new=root/publication.album_relative(edition,pub.profile_id,config)
                    if old!=new:
                        if issue:=publication.ownership_issue(pub,root,old,pub.details['manifest'],verify_legacy_bytes=False):
                            raise ValueError('Profile '+pub.profile_id+': '+issue+'; existing directory remains read-only')
                        relocation[pub.profile_id]={'old':str(old),'new':str(new),'manifest':publication.manifest_hash(pub.details['manifest'])}
                        from . import naming
                        rule=naming.policy(config,'share')
                        publication.publication_names(new.relative_to(root),pub.profile_id,rule,placements,config)
                        if rule['preset']=='custom':relocation[pub.profile_id]['naming']=rule
            except (ValueError,OSError) as exc:
                from .logfiles import diagnostic
                return confirmation_problem(request, diagnostic(exc))
            if not relocation:return confirmation_problem(request, 'No enabled published profiles have changed directories')
            try:
                reviewed=signing.loads(request.POST.get('relocation_ticket',''),
                    salt=f'native.share-layout.{request.user.pk}.{request.session.session_key}.{edition.pk}',max_age=900)
            except signing.BadSignature:
                return confirmation_problem(request, 'Directory preview expired. Reopen the album and review the paths again.')
            if reviewed!=relocation:
                return confirmation_problem(request, 'Naming, profile selection or publication manifest changed. Review the paths again.')
        job=Job.objects.create(kind='publish',edition=edition,step='publication_queued',result={'relocation':relocation})
        if not relocating:
            edition.publication_dirty=False;edition.save(update_fields=['publication_dirty'])
        Event.objects.create(job=job,kind='manual_publication',message='Publication relocation requested' if relocation else 'Publication requested',data={'actor':request.user.pk,'relocation':relocation})
    return redirect('job',pk=job.pk)

def profile_label(name):
    codec, depth, bitrate = conversion.PROFILES[name]
    quality = f'{depth}-bit' if depth else f'{bitrate} kbps'
    return f'{codec.upper()} {quality}'


def profile_records():
    # PostgreSQL's row version detects even a change followed by a reversal.
    # Only compare it for equality on this short-lived form, never as a date.
    from django.db.models.expressions import RawSQL
    return Profile.objects.annotate(revision=RawSQL('xmin::text', (), output_field=CharField()))


def recorded_outcomes(name):
    labels = {
        'published': 'Published', 'external': 'Satisfied externally', 'incompatible': 'Incompatible', 'incomplete': 'Incomplete',
        'upgrade_pending': 'Upgrade pending', 'conflict': 'Conflict', 'failed': 'Failed',
        'pending': 'Pending', 'installing': 'Installing',
    }
    # One recorded state per edition/profile. Include disabled profiles and
    # preserve unexpected states rather than silently losing their counts.
    counts = dict(Publication.objects.filter(profile_id=name).order_by()
                  .values_list('state').annotate(total=Count('*')))
    ordered = [*labels, *sorted(counts.keys() - labels.keys())]
    return [(labels.get(key, key.replace('_', ' ').capitalize()), counts[key])
            for key in ordered if key in counts]


@login_required
@never_cache
@require_safe
def profiles(request):
    selected = request.GET.get('outcomes')
    records = profile_records().in_bulk()
    if selected is not None and (selected not in records or selected not in conversion.PROFILES):
        raise Http404('Unknown publication profile')
    rows = []
    for name, (codec, depth, _) in conversion.PROFILES.items():
        if name not in records:
            continue
        row = records[name]
        row.label = profile_label(name)
        row.kind = {'aiff': 'Lossless · Uncompressed', 'flac': 'Lossless · Compressed',
                    'mp3': 'Lossy'}[codec]
        row.rule = f'At least {depth} effective bits' if depth else 'Mono or stereo only'
        if not depth:
            row.explanation = ('Encode eligible lossless sources at 44.1 or 48 kHz. '
                               'Multichannel tracks are never automatically mixed down.')
        elif depth == 24:
            row.explanation = ('Keep each track’s sample rate and channels. A 16-bit track stored '
                               'in a 24-bit file still rules out this profile.')
        else:
            row.explanation = ('Keep each track’s sample rate and channels. Reducing real precision '
                               'uses dither. Removing padding preserves the samples.')
        if name == selected:
            row.outcomes = recorded_outcomes(name)
        rows.append(row)
    return render(request, 'native/profiles.html', {
        'profiles': rows, 'enabled_count': sum(row.enabled for row in rows),
        'selected': selected, 'section': 'publication',
        'notice': request.session.pop('profile_notice', '') if selected is None else '',
    })


@login_required
@require_POST
def change_profile(request, name):
    if not request.user.is_staff:
        return HttpResponseForbidden()
    if getattr(request, 'confirmed_action', None) != 'PROFILE':
        return HttpResponse('Confirm this profile change first.', status=400)
    value = request.POST.get('enabled')
    if value not in ('true', 'false') or name not in conversion.PROFILES:
        return HttpResponse('Invalid publication profile change.', status=400)
    enabled = value == 'true'
    label = profile_label(name)
    with transaction.atomic():
        Control.objects.select_for_update().get(pk=1)
        from .restore_dispatch import staff_allowed
        if not staff_allowed(request.user.pk):
            return HttpResponseForbidden('Access or restore status changed. Reload publication profiles.')
        profile = get_object_or_404(profile_records().select_for_update(), pk=name)
        level, title = 'success', 'Publication profile updated'
        if profile.enabled == enabled:
            level, title = 'info', 'Profile already set'
            notice = f'{label} is already {"enabled" if enabled else "disabled"}. No change made.'
        elif request.POST.get('revision') != profile.revision:
            level, title = 'warning', 'Change not applied'
            notice = f'{label} changed since you opened the page. Review the current setting and try again.'
        else:
            profile.enabled = enabled
            profile.save(update_fields=['enabled'])
            event = Event.objects.create(kind='profile_setting', message='Publication profile changed',
                                         data={'profile': name, 'enabled': enabled, 'actor': request.user.pk})
            if enabled:
                MaintenanceEvent.objects.create(kind='profile_catchup', state='marking',
                    details={'profile': name, 'revision': event.pk, 'cursor': ''})
                notice = f'{label} enabled. Editions will be marked for re-evaluation in batches.'
            else:
                notice = f'{label} disabled. Existing files and history were kept.'
    request.session['profile_notice'] = {'title': title, 'level': level, 'body': notice, 'name': name}
    return redirect('profiles')


@login_required
@require_POST
def reconcile(request):
    from .restore_dispatch import staff_allowed
    if not request.user.is_staff:
        return HttpResponseForbidden()
    with transaction.atomic():
        control=Control.objects.select_for_update().get(pk=1)
        if not staff_allowed(request.user.pk):
            return HttpResponseForbidden('Access or restore status changed. Reload the library.')
        if MaintenanceEvent.objects.filter(kind='source_check',state__in=['queued','running']).exists():
            return HttpResponse('Wait for the individual file check to finish',status=409)
        if not control.paused or Job.objects.filter(state='running').exists():
            return HttpResponse('Pause processing and wait for active jobs to finish before reconciling',status=409)
        control.adoption_scanned=False;control.adoption_error=''
        control.save(update_fields=['adoption_scanned','adoption_error','updated_at'])
        Event.objects.create(kind='reconcile_requested',message='Permanent library scan requested',data={'actor':request.user.pk})
    return redirect('permanent' if request.POST.get('return_to') == 'permanent' else 'dashboard')

def album_revision(edition):
    from .identification_evidence import digest
    return digest([edition.title, edition.album_artist_credit, edition.date, str(edition.album_id),
                   str(edition.album_artist_id), edition.local_state, edition.manual_fields])


@login_required
@require_POST
def edit_album(request,pk):
    """Database-only manual corrections; do not rename adopted directories."""
    if not request.user.is_staff:
        return HttpResponseForbidden()
    from .catalog_views import artist_plan, apply_artist
    from .identification_evidence import digest
    from . import retention,identity
    from .metadata_fields import normalized_value, safe_display
    edition=get_object_or_404(Edition,pk=pk)
    date_only=request.POST.get('date_only')=='1'
    try:
        snapshot=signing.loads(request.POST.get('snapshot',''),salt=f'native.album-edit.{request.user.pk}.{pk}')
    except signing.BadSignature:
        return HttpResponse('Reopen the album before saving a correction.',status=409)
    if 'date' not in request.POST:
        return HttpResponse('Enter a release date or leave the field blank for unknown.',status=400)
    date=request.POST['date'].strip()
    try:
        if date:normalized_value('date',date)
    except ValueError:
        return HttpResponse('Enter YYYY, YYYY-MM or YYYY-MM-DD, or leave blank for unknown.',status=400)
    if snapshot != album_revision(edition):
        return HttpResponse('Album details changed. Reload the album and review before saving.',status=409)
    previous={'title':edition.title,'album_artist':edition.album_artist_credit,'date':edition.date}
    current={**previous,'date':date}
    choice=request.POST.get('credit_identity','').strip() if not date_only else ''
    if not date_only:
        current.update(title=request.POST.get('title','').strip(),album_artist=request.POST.get('album_artist','').strip())
        if not current['title'] or not current['album_artist'] or len(current['album_artist'])>512:
            return HttpResponse('Album title and album artist are required',status=400)
    if not date and edition.date and not safe_display(edition.date):
        return HttpResponse('The old date cannot be displayed safely. Supply a replacement date.',status=400)
    changed={key for key in current if current[key].strip()!=previous[key].strip()}
    if choice and choice!=str(edition.album_artist_id):
        changed.add('album_artist')
    if any(not safe_display(current[key]) for key in changed if key in ('title','album_artist')):
        return HttpResponse('Enter an album title and artist credit without private data or file paths.',status=400)
    if not changed:return redirect('album',pk=pk)
    salt=f'native.album-artist.{request.user.pk}.{pk}'
    if 'album_artist' in changed and 'artist_approval' not in request.POST:
        try:plan=artist_plan(current['album_artist'],choice)
        except ValueError as exc:return HttpResponse(str(exc),status=409)
        if not safe_display(current['title']):
            return HttpResponse('Replace the unavailable album title before reviewing the artist.',status=400)
        ticket=signing.dumps(digest([snapshot,current,choice,plan]),salt=salt)
        return render(request,'native/album.html',dict(album_change=True,edition=edition,proposal=current,
            choice=choice,plan=plan,snapshot=request.POST['snapshot'],artist_approval=ticket,section='albums'))
    with retention.resource_lock('native-edition:'+str(edition.pk)),transaction.atomic():
        Control.objects.select_for_update().get(pk=1)
        from .metadata_requests import active
        if active().exists():return HttpResponse('Finish or stop active metadata requests before correcting catalog identity',status=409)
        identity.lock_key('native-catalog-identity')
        row=Edition.objects.select_for_update().get(pk=pk)
        if FileOperation.objects.filter(job__edition=row,state__in=['pending','conflict']).exists() or FileOperation.objects.filter(job__location__track__edition=row,state__in=['pending','conflict']).exists():
            return HttpResponse('Finish pending operations before editing the album',status=409)
        if MaintenanceEvent.objects.filter(kind='restore',state__in=['queued','running']).exists():
            return HttpResponse('Restore queued or running',status=409)
        if snapshot != album_revision(row):
            return HttpResponse('Album details changed. Reload the album and review before saving.',status=409)
        from .reviews import staff_current
        if not staff_current(request.user):return HttpResponseForbidden()
        updates=['manual_fields','provenance','publication_dirty']
        if 'album_artist' in changed:
            credit=current['album_artist']
            try:
                plan=artist_plan(credit,choice)
                ticket=signing.loads(request.POST.get('artist_approval',''),salt=salt,max_age=1800)
                if ticket!=digest([snapshot,current,choice,plan]):raise signing.BadSignature
                previous['artist_id']=str(row.album_artist_id or '')
                row.album_artist=apply_artist(plan)
                current['artist_id']=str(row.album_artist_id)
            except signing.BadSignature:
                return HttpResponse('The proposed artist changed or the preview expired. Review the album again.',status=409)
            except ValueError as exc:return HttpResponse(str(exc),status=409)
            row.album_artist_credit=credit
            updates.extend(['album_artist','album_artist_credit'])
        for key in ('title','date'):
            if key in changed:
                setattr(row,key,current[key])
                updates.append(key)
        row.manual_fields=sorted(set(row.manual_fields)|changed)
        row.provenance={**row.provenance,'last_manual_edit_by':request.user.pk}
        row.publication_dirty=True
        row.save(update_fields=updates)
        Event.objects.create(kind='album_edit',message='Album metadata corrected',data={
            'edition':str(row.pk),'previous':previous,'current':current,'changed':sorted(changed),'actor':request.user.pk})
    return redirect('album',pk=pk)

@login_required
@require_POST
def update_album_metadata(request,pk):
    if not request.user.is_staff:return HttpResponseForbidden()
    if getattr(request, 'confirmed_action', None)!='UPDATE ALBUM':return HttpResponse('Confirm the action to confirm',status=400)
    get_object_or_404(Edition,pk=pk)
    from .metadata_requests import create
    try:record=create('edition',pk,'apply',False,False,request.user.pk,effective())
    except ValueError as exc:return HttpResponse(str(exc),status=409)
    return redirect('metadata-request',pk=record.pk)


@login_required
@require_POST
def enrich_track(request,pk):
    if not request.user.is_staff:return HttpResponseForbidden()
    get_object_or_404(Track,pk=pk)
    return redirect('metadata-request-scope',scope='track',pk=pk)


@login_required
@require_POST
def enrich_album(request,pk):
    if not request.user.is_staff:return HttpResponseForbidden()
    get_object_or_404(Edition,pk=pk)
    return redirect('metadata-request-scope',scope='edition',pk=pk)
