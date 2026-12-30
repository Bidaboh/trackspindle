"""Staff reconciliation of a local recording without merging identities or media."""
import hashlib
import json
from urllib.parse import urlsplit

from django.contrib.auth import get_user_model
from django.contrib.auth.decorators import login_required
from django.core import signing
from django.db import transaction
from django.db.models import CharField, Count, Exists, OuterRef, Q
from django.db.models.fields.json import KT
from django.db.models.functions import Cast
from django.http import HttpResponseForbidden
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods

from . import identity, local_identity, manual_desk, matching, metadata_fields, providers, review_comparison
from .catalog_views import maintenance
from .configuration import effective
from .library_browse import library_page, page_size
from .local_editions import gate
from .models import (Control, Edition, Event, ExternalIdentity, FileOperation, Job, Location,
                     MaintenanceEvent, ProviderLimit, Recording, Track)

KIND = 'local_recording_evidence'
MB = ExternalIdentity.objects.filter(provider='musicbrainz')
LABELS = {'lookup': 'Lookup', 'link': 'Linked', 'replace': 'Replaced',
          'unlink': 'Removed', 'dismiss': 'Dismissed'}
ACTIONS = {'link': 'Link recording', 'replace': 'Replace association',
           'unlink': 'Remove association', 'dismiss': 'Reject evidence'}


class Problem(ValueError):
    """Safe, actionable validation feedback."""


def lookup_terms(post):
    mid = post.get('recording', '').strip()
    release = post.get('release', '').strip()
    if bool(mid) == bool(release):
        raise Problem('Choose one recording or one exact release and position.')
    if mid:
        try:
            if '://' in mid:
                url = urlsplit(mid)
                parts = url.path.strip('/').split('/')
                if (url.scheme not in ('http', 'https') or url.netloc.lower() not in
                        ('musicbrainz.org', 'www.musicbrainz.org') or len(parts) != 2 or parts[0] != 'recording'):
                    raise ValueError
                mid = parts[1]
            return dict(recording=identity.valid_id(mid))
        except ValueError:
            raise Problem('Enter a recording UUID or an official MusicBrainz recording link.') from None
    try:
        release = review_comparison.release_uuid(release)
    except ValueError:
        raise Problem('Enter an exact MusicBrainz release URL or UUID. Release groups have no track positions.') from None
    disc, position = (manual_desk.number(post.get(k)) for k in ('disc', 'position'))
    if not disc or not position:
        raise Problem('Enter a disc and track number between 1 and 65535.')
    return dict(release=release, disc=disc, position=position)


def fetch(terms, config):
    mid, release = terms.get('recording'), terms.get('release')
    source = {}
    if mid:
        record = providers.get(config, 'recording/' + mid, {'inc':'artist-credits'})
    else:
        disc, position = terms['disc'], terms['position']
        detail = identity.release_detail(config, release)
        if not detail:
            raise Problem('Release unavailable.')
        entry = next((t for m in detail['media'] if m['position']==disc
                      for t in m['tracks'] if t['position']==position), None)
        if not entry:
            raise Problem('That release does not contain the selected position.')
        record = entry['recording']
        mid = identity.valid_id(record['id'])
        source = dict(release=release, release_title=metadata_fields.safe_display(detail.get('title')),
                      disc=disc, position=position, track=identity.valid_id(entry['id']))
    title = metadata_fields.safe_display(record.get('title'))
    duration = record.get('length')
    if record.get('id') != mid or not title or (duration is not None and (type(duration)!=int or duration<0)):
        raise Problem('Incomplete recording evidence.')
    return dict(source, recording=mid, title=title, duration=duration,
                artist=metadata_fields.safe_display(matching.artist_credit(record.get('artist-credit'))))


def related(mid, recording):
    owners = MB.filter(kind='recording', external_id=mid).values('entity_id')
    return (Recording.objects.alias(linked_mbid=KT('provenance__local_link__recording'))
            .filter(Q(pk__in=owners) | Q(linked_mbid=mid)).exclude(pk=recording.pk).order_by('pk'))



def duration(ms):
    if not ms:
        return 'Unknown'
    minutes, remainder = divmod(ms, 60000)
    return f'{minutes}:{remainder // 1000:02d}.{remainder % 1000:03d}'


def fields(record, active_item, candidate):
    previous = active_item.evidence if active_item else {}
    evidence = candidate.evidence
    for label, key, local in [('Title', 'title', record.title),
                              ('Artist', 'artist', record.artist.name if record.artist else ''),
                              ('Duration', 'duration', record.duration_ms)]:
        new, old = evidence.get(key), previous.get(key)
        status, same = 'Unknown', False
        if local and new:
            same = local == new
            status = 'Same' if same else 'Different'
            if not same and key == 'duration':
                status = f'{(new - local) / 1000:+.3f} s'
        values = [local, old, new]
        if key == 'duration':
            values = [duration(v) for v in values]
        yield dict(label=label, local=values[0], current=values[1], proposed=values[2],
                   result=status, same=same and (not active_item or old == new),
                   milliseconds=[local, old, new] if key == 'duration' else None)


def readiness():
    from .metadata_requests import active
    control = Control.objects.get(pk=1)
    issues = []
    if not control.paused:
        issues.append(('Pause processing', 'workers'))
    if Job.objects.filter(state='running').exists():
        issues.append(('Let active jobs finish', 'workers'))
    if FileOperation.objects.filter(state__in=['pending', 'conflict']).exists():
        issues.append(('Resolve pending file operations', 'system'))
    if MaintenanceEvent.objects.filter(state__in=['queued', 'running']).exclude(kind='permanent_reconcile').exists():
        issues.append(('Wait for maintenance to finish', 'system'))
    if active().exists():
        issues.append(('Finish or stop metadata requests', 'metadata-requests'))
    return issues


def lookup_block():
    if Control.objects.get(pk=1).review_sweeping:
        return 'Wait for the review source scan to finish.'
    if MaintenanceEvent.objects.filter(kind='restore', state__in=['queued', 'running']).exists():
        return 'Wait for the database restore to finish.'
    return ''


def digest(rows):
    # Sign every row in deterministic order, regardless of displayed filters or page.
    result = hashlib.sha256()
    count = 0
    for values in rows.order_by('pk').iterator(chunk_size=500):
        result.update(json.dumps(values, default=str, sort_keys=True).encode() + b'\n')
        count += 1
    return count, result.hexdigest()


def snapshot(track, candidate, actor, active_item):
    record = track.recording
    others = related(candidate.external_id, record)
    duplicates, competing = digest(others.values_list(
        'pk', 'title', 'artist_id', 'artist__name', 'duration_ms', 'provenance__local_link',
        'provenance__link_revision', 'provenance__link_decision_revision'))
    placements = Track.objects.filter(recording=record)
    columns = ('pk', 'recording_id', 'edition_id', 'edition__local_state', 'edition__title',
               'edition__album_artist_id', 'edition__album_artist_credit', 'edition__date',
               'disc', 'position', 'title', 'manual_fields', 'credit_present',
               'provenance__track_artist_credit', 'provenance__track_credit_members',
               'recording__manual_fields', 'recording__artist_id', 'recording__artist__name',
               'recording__provenance__recording_credit_members')
    def placement_digest(rows):
        # All inputs to track_artist, including an explicitly blank protected
        # placement credit. A namesake change must also invalidate the view.
        return digest(rows.annotate(credit_present=Q(provenance__has_key='track_artist_credit'))
                      .values_list(*columns))
    count, impact = placement_digest(placements)
    other_tracks = Track.objects.filter(recording_id__in=others.values('pk'))
    other_count, other_impact = placement_digest(other_tracks)
    canonical = sorted(set(MB.filter(kind='recording', entity_id=record.pk).values_list('external_id', flat=True)))
    mappings = MB.filter(kind='recording', external_id=candidate.external_id).values_list('pk', 'entity_id')
    return dict(actor=actor, track=str(track.pk), recording=str(record.pk), candidate=candidate.pk,
                provider_id=candidate.external_id, evidence=candidate.evidence,
                title=record.title, artist=record.artist.name if record.artist else '',
                artist_id=str(record.artist_id), duration=record.duration_ms,
                placement=local_identity.text_for(track), current=record.provenance.get('local_link'),
                current_evidence=active_item.evidence if active_item else None,
                revision=record.provenance.get('link_revision'), canonical=canonical,
                decision_revision=record.provenance.get('link_decision_revision'),
                duplicates=duplicates, competing=competing, mappings=digest(mappings)[1],
                other_count=other_count, other_impact=other_impact, count=count, impact=impact,
                shared=placements.filter(edition__local_state='').exists())


def stamp(state):
    return hashlib.sha256(json.dumps(state, sort_keys=True, default=str).encode()).hexdigest()


def scope(request, pk, stage):
    return f'recording-links.{stage}.{pk}.{request.user.pk}.{request.session.session_key}'


def comparison(request, track, item, active_item):
    state = snapshot(track, item, request.user.pk, active_item)
    current = state['current']
    linked = bool(current and current['evidence'] == item.pk)
    same_id = bool(current and current['recording'] == item.external_id)
    action = 'unlink' if linked else 'replace' if current else 'link'
    protected = bool(state['shared'] or state['canonical'])
    token = signing.dumps([item.pk, stamp(state)], salt=scope(request, track.pk, 'view'))
    return dict(state=state, item=item, linked=linked, same_id=same_id, protected=protected,
                primary=action, label=ACTIONS[action], token=token,
                fields=list(fields(track.recording, active_item, item)))


def evidence_for(record):
    return MB.filter(kind=KIND, entity_id=record.pk)


def active_lookup(record):
    current = record.provenance.get('local_link')
    if current:
        return evidence_for(record).filter(pk=current['evidence'], evidence__action='lookup',
                                           external_id=current['recording']).first()


def validate(action, view):
    if action == 'dismiss' and not view['linked']:
        return
    if action != view['primary'] or (action != 'unlink' and view['protected']):
        raise Problem('This decision is unavailable. Check the current association and protected identities.')


def check_staff(user):
    if not get_user_model().objects.select_for_update().filter(pk=user.pk, is_active=True, is_staff=True).exists():
        raise Problem('Active staff access is required.')


def decision(request, track):
    final = 'ticket' in request.POST
    stage = 'confirm' if final else 'view'
    payload = signing.loads(request.POST.get('ticket' if final else 'token', ''),
                            salt=scope(request, track.pk, stage), max_age=900 if final else 1800)
    item_id, expected = payload[:2]
    action = payload[2] if final else request.POST.get('action')
    if action not in ACTIONS:
        raise Problem('Choose a recording decision.')
    if not final:
        if readiness():
            raise Problem('Resolve the processing restrictions before reviewing a decision.')
        item = evidence_for(track.recording).filter(pk=item_id, evidence__action='lookup').first()
        if not item:
            raise Problem('Evidence is no longer available. Refresh the recording.')
        current = active_lookup(track.recording)
        view = comparison(request, track, item, current)
        if stamp(view['state']) != expected:
            raise Problem('The recording, placements or competing evidence changed. Review again.')
        validate(action, view)
        ticket = signing.dumps([item_id, expected, action], salt=scope(request, track.pk, 'confirm'))
        view.update(section='albums', track=track, record=track.recording, current_item=current,
                    action=action, label=ACTIONS[action], ticket=ticket, back=request.get_full_path())
        return render(request, 'native/recording_link_review.html', view)
    with maintenance(request.user.pk):
        fresh = Track.objects.select_for_update(of=('self',)).select_related('edition').filter(
            pk=track.pk, edition__local_state__in=['draft', 'confirmed']).first()
        if not fresh:
            raise Problem('The local placement changed. Reopen the edition.')
        row = Recording.objects.select_for_update().get(pk=fresh.recording_id)
        fresh.recording = row
        item = evidence_for(row).select_for_update().filter(pk=item_id, evidence__action='lookup').first()
        if not item:
            raise Problem('This evidence no longer belongs to the recording.')
        view = comparison(request, fresh, item, active_lookup(row))
        state = view['state']
        if stamp(state) != expected:
            raise Problem('The recording, placements or competing evidence changed. No decision was saved.')
        validate(action, view)
        # Lock waits and a large comparison must not extend the confirmation window.
        signing.loads(request.POST['ticket'], salt=scope(request, track.pk, 'confirm'), max_age=900)
        if request.POST.get('confirm') != 'yes':
            raise Problem('Confirm the displayed decision before saving.')
        current = state['current']
        if action in ('link', 'replace'):
            if state['duplicates'] and request.POST.get('separate') != 'yes':
                raise Problem('Confirm that matching entries and audio must remain separate.')
            current = dict(recording=item.external_id, evidence=item.pk, actor=request.user.pk)
        elif action == 'unlink':
            current = None
        # Keep the established action vocabulary for existing history consumers.
        stored = 'link' if action == 'replace' else action
        # Retain the legacy bounded ID sample for audit readers. Admission uses
        # the complete, streamed fingerprints of all recordings and placements.
        sample = [str(pk) for pk in related(item.external_id, row).values_list('pk', flat=True)[:26]]
        from .identity_progress import signal, digest
        event = Event.objects.create(kind='local_recording_link', message=stored,
            data={**state, 'duplicate_count':state['duplicates'], 'duplicates':sample,
                  'action':stored, 'next':current, 'provider_id':item.external_id})
        MB.create(provider='musicbrainz', kind=KIND, entity_id=row.pk, external_id=item.external_id,
                  evidence={'action':stored, 'actor':request.user.pk, 'candidate':item.pk,
                            'event':event.pk, 'previous':state['current'], 'next':current})
        row.provenance = {**row.provenance, 'link_decision_revision':event.pk}
        if action == 'dismiss':
            # Revoke old confirmation tickets without revising the active
            # association, its notification or any placement approvals.
            row.save(update_fields=['provenance'])
        else:
            row.provenance.update(local_link=current, link_revision=event.pk)
            row.manual_fields = sorted(set(row.manual_fields) | {'local_link'})
            row.save(update_fields=['provenance', 'manual_fields'])
        if action in ('link','replace') and (state.get('current') or {}).get('recording')!=item.external_id:
            key=digest('recording',item.external_id)
            signal([key],'Recording link',scoped=[key],
                   fact=dict(recording=str(row.pk),revision=event.pk))
        if action != 'dismiss':
            Edition.objects.filter(track__recording=row).update(publication_dirty=True)
    request.session['link_notice'] = [str(track.pk), LABELS[action] + ' · ' + item.external_id]
    return redirect(request.path + '?candidate=' + str(item.pk) + '&recount=1')


def timeline(request, history, filters):
    q = filters['q']
    kind = request.GET.get('kind', '')
    kind = kind if kind in LABELS else ''
    filters['kind'] = kind
    rows = history
    if kind in ('link', 'replace'):
        rows = rows.filter(evidence__action='link')
        previous = Q(evidence__previous__recording__isnull=False)
        rows = rows.filter(previous if kind == 'replace' else ~previous)
    elif kind:
        rows = rows.filter(evidence__action=kind)
    if q:
        match = (Q(evidence__title__icontains=q) | Q(evidence__artist__icontains=q) |
                 Q(evidence__release_title__icontains=q) | Q(external_id__icontains=q))
        found = history.filter(match, evidence__action='lookup').annotate(
            key_text=Cast('pk', CharField())).values('key_text')
        rows = rows.annotate(source_key=KT('evidence__candidate')).filter(match | Q(source_key__in=found))
    ctx = library_page(request, rows, ('-pk',), filters)
    keys = [r.evidence.get('candidate') for r in ctx['page'] if r.evidence.get('candidate')]
    sources = history.filter(evidence__action='lookup').in_bulk(keys)
    actors = get_user_model().objects.in_bulk([e.evidence['actor'] for e in ctx['page']
                                                if e.evidence.get('actor')])
    for row in ctx['page']:
        row.staff = actors.get(row.evidence.get('actor'))
        action = row.evidence.get('action')
        row.source = row if action == 'lookup' else sources.get(row.evidence.get('candidate'))
        if action == 'link' and row.evidence.get('previous'):
            action = 'replace'
        row.label = LABELS.get(action, 'Evidence')
    ctx.update(labels=LABELS.items(), kind=kind)
    return ctx


def directory(request, track, item):
    tab = request.GET.get('tab', 'history')
    if tab not in ('placements', 'others', 'matches') or (not item and tab != 'placements'):
        tab = 'history'
    q = request.GET.get('q', '').replace('\x00', '').strip()[:300]
    filters = dict(tab=tab, q=q, size=page_size(request.GET) if 'size' in request.GET else 25)
    if item:
        filters['candidate'] = item.pk
    ctx = dict(tab=tab, q=q)
    if tab == 'history':
        ctx.update(timeline(request, evidence_for(track.recording), filters))
        return ctx
    ident = manual_desk.identifier(q)
    if tab == 'others':
        rows = related(item.external_id, track.recording).select_related('artist')
        if q:
            rows = rows.filter(Q(title__icontains=q) | Q(artist__name__icontains=q) | Q(pk=ident))
        ctx.update(library_page(request, rows, ('pk',), filters))
        ids = [r.pk for r in ctx['page']]
        counts = {r['recording_id']:r['n'] for r in Track.objects.filter(
            recording_id__in=ids).values('recording_id').annotate(n=Count('pk'))}
        registered = set(MB.filter(kind='recording', external_id=item.external_id,
                                   entity_id__in=ids).values_list('entity_id', flat=True))
        for row in ctx['page']:
            row.length = duration(row.duration_ms)
            row.uses = counts.get(row.pk, 0)
            row.registered = row.pk in registered
        return ctx
    owner = track.recording
    if tab == 'matches':
        owner = related(item.external_id, track.recording).filter(
            pk=manual_desk.identifier(request.GET.get('owner'))).first()
        if not owner:
            raise Problem('This other recording has changed. Refresh the comparison.')
        filters['owner'] = str(owner.pk)
        ctx['owner'] = owner
    rows = Track.objects.filter(recording=owner).select_related('edition', 'recording__artist')
    if q:
        rows = rows.filter(Q(title__icontains=q) | Q(edition__title__icontains=q) |
                           Q(edition__album_artist_credit__icontains=q) | Q(pk=ident) | Q(edition_id=ident))
    status = request.GET.get('status', '')
    if status in ('draft', 'confirmed', 'provider'):
        rows = rows.filter(edition__local_state='' if status == 'provider' else status)
        filters['status'] = status
        ctx['status'] = status
    config = effective()
    roots = Q(role='pre-share', root=config['PRE_SHARE_DIRECTORY_PATH']) | Q(
        role='jellyfin', root=config['JELLYFIN_MUSIC_LIBRARY_DIRECTORY_PATH'])
    audio = Location.objects.filter(roots, track_id=OuterRef('pk'), present=True, asset__isnull=False)
    rows = rows.annotate(has_audio=Exists(audio))
    ctx.update(library_page(request, rows, ('edition_id', 'disc', 'position'), filters))
    for placement in ctx['page']:
        placement.display_artist = metadata_fields.safe_display(local_identity.track_artist(placement))
        placement.credit_protected = ('artist' in placement.manual_fields and
                                      'track_artist_credit' in placement.provenance)
    return ctx


def lookup(request, track):
    terms = lookup_terms(request.POST)
    issue = lookup_block()
    if issue:
        raise Problem(issue)
    config = effective()
    evidence = fetch(terms, config)
    with transaction.atomic():
        gate()
        check_staff(request.user)
        if config != effective() or not Track.objects.filter(
                pk=track.pk, recording_id=track.recording_id,
                edition__local_state__in=['draft', 'confirmed']).exists():
            raise Problem('Recording or settings changed. Repeat the lookup.')
        item = MB.create(provider='musicbrainz', kind=KIND, entity_id=track.recording_id,
                         external_id=evidence['recording'], evidence={**evidence, 'actor':request.user.pk,
                         'action':'lookup', 'placement':str(track.pk)})
    request.session['link_notice'] = [str(track.pk), 'MusicBrainz evidence saved. The association is unchanged.']
    return redirect(request.path + '?candidate=' + str(item.pk) + '&recount=1')


@login_required
@never_cache
@require_http_methods(['GET', 'POST'])
def reconcile(request, pk):
    if not request.user.is_staff:
        return HttpResponseForbidden()
    tracks = Track.objects.select_related('edition', 'recording__artist').filter(
        edition__local_state__in=['draft', 'confirmed'])
    track = get_object_or_404(tracks, pk=pk)
    error = ''
    inputs = {}
    if request.method == 'POST':
        is_lookup = request.POST.get('action') == 'lookup' and 'ticket' not in request.POST
        try:
            if is_lookup:
                inputs = {k:request.POST.get(k, '')[:512] for k in ('recording', 'release', 'disc', 'position')}
                return lookup(request, track)
            return decision(request, track)
        except signing.BadSignature:
            error = 'The comparison or confirmation expired or changed. Review the current evidence again.'
        except providers.ProviderWait:
            error = 'MusicBrainz requested a delay. Retry after cooldown. Saved comparisons remain available.'
        except Problem as exc:
            error = str(exc)
        except (OSError, TypeError, KeyError, AttributeError, OverflowError, ValueError):
            error = ('MusicBrainz evidence unavailable or incomplete. Check the identifiers and try again.'
                     if is_lookup else 'Decision blocked. Check processing, maintenance and the current recording.')
        track = get_object_or_404(tracks, pk=pk)
    record = track.recording
    current = active_lookup(record)
    key = request.GET.get('candidate', '')
    item = current
    if key:
        item = evidence_for(record).filter(pk=review_comparison.candidate_id(key), evidence__action='lookup').first()
        if not item:
            error = error or 'This evidence is unavailable for this recording. Choose a saved lookup.'
    limit = ProviderLimit.objects.filter(pk='musicbrainz').first()
    health = limit.health if limit else {}
    cooldown = None
    if limit and limit.next_request > timezone.now() and (
            health.get('cooldown_until') or health.get('retry_after_seconds')):
        cooldown = limit.next_request
    checked = parse_datetime(health['checked_at']) if health.get('checked_at') else None
    ctx = dict(track=track, record=record, active=record.provenance.get('local_link'),
               current_item=current, length=duration(record.duration_ms), section='albums',
               checked=checked, provider_status=health.get('status'),
               inputs=inputs, blocked=lookup_block(), issues=readiness(), cooldown=cooldown, error=error)
    if item:
        ctx.update(comparison(request, track, item, current))
        ctx['affected'] = ctx['state']['count']
    else:
        places = Track.objects.filter(recording=record)
        ctx['affected'] = places.count()
        ctx['protected'] = (places.filter(edition__local_state='').exists() or
                            MB.filter(kind='recording', entity_id=record.pk).exists())
    try:
        ctx.update(directory(request, track, item))
    except Problem as exc:
        return render(request, 'native/local_links.html', dict(ctx, directory_error=str(exc)))
    notice = request.session.get('link_notice')
    if notice and notice[0] == str(pk):
        ctx['notice'] = request.session.pop('link_notice')[1]
    return render(request, 'native/local_links.html', ctx)
