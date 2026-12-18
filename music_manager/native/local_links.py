"""Non-destructive MusicBrainz reconciliation for independent local recordings."""
from django.contrib.auth.decorators import login_required
from django.core import signing
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Q
from django.http import HttpResponseForbidden
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_http_methods

from . import identity, local_identity, matching, metadata_fields, providers, review_comparison
from .catalog_views import maintenance
from .configuration import effective
from .local_editions import gate
from .models import Edition, Event, ExternalIdentity, Recording, Track
from .reviews import conflict


# A recording association is intentionally distinct from the provider's
# registration namespace. Registration may never take over a local UUID.
KIND = 'local_recording_evidence'
SALT = 'native.local.recording'
MB = ExternalIdentity.objects.filter(provider='musicbrainz')


def fetch(post, config):
    mid = post.get('recording','').strip()
    release = review_comparison.release_uuid(post.get('release','').strip())
    if bool(mid) == bool(release):
        raise ValueError('Choose a recording UUID or an exact release and position.')
    source = {}
    if mid:
        mid = identity.valid_id(mid)
        record = providers.get(config, 'recording/' + mid, {'inc':'artist-credits'})
    else:
        disc, position = int(post.get('disc','')), int(post.get('position',''))
        detail = identity.release_detail(config, release)
        if not detail:
            raise ValueError('Release unavailable.')
        entry = next((t for m in detail['media'] if m['position']==disc
                      for t in m['tracks'] if t['position']==position), None)
        if not entry:
            raise ValueError('That release does not contain the selected position.')
        record = entry['recording']
        mid = identity.valid_id(record['id'])
        source = dict(release=release, release_title=metadata_fields.safe_display(detail.get('title')),
                      disc=disc, position=position, track=identity.valid_id(entry['id']))
    title = metadata_fields.safe_display(record.get('title'))
    duration = record.get('length')
    if record.get('id') != mid or not title or (duration is not None and (type(duration)!=int or duration<0)):
        raise ValueError('Incomplete recording evidence.')
    return dict(source, recording=mid, title=title, duration=duration,
                artist=metadata_fields.safe_display(matching.artist_credit(record.get('artist-credit'))))


def related(mid, recording):
    previous = MB.filter(kind=KIND, external_id=mid).values('entity_id')
    owners = MB.filter(kind='recording', external_id=mid).values('entity_id')
    return Recording.objects.filter(Q(pk__in=owners) | Q(pk__in=previous,
        provenance__local_link__recording=mid)).exclude(pk=recording.pk).order_by('pk')


def comparison(track, candidate, actor):
    recording = track.recording
    mid = candidate.external_id
    others = related(mid, recording)
    canonical = sorted(set(MB.filter(kind='recording', entity_id=recording.pk)
                           .values_list('external_id', flat=True)))
    placements = Track.objects.filter(recording=recording)
    return dict(actor=actor, track=str(track.pk), recording=str(recording.pk), candidate=candidate.pk,
                title=recording.title, artist=recording.artist.name if recording.artist else '',
                duration=recording.duration_ms, placement=local_identity.text_for(track),
                current=recording.provenance.get('local_link'), revision=recording.provenance.get('link_revision'),
                canonical=canonical, duplicates=[str(pk) for pk in others.values_list('pk',flat=True)[:26]],
                count=placements.count(), shared=placements.filter(edition__local_state='').exists())


def decide(request, pk):
    expected = signing.loads(request.POST.get('token',''), salt=SALT, max_age=1800)
    action = request.POST.get('action')
    if action not in ('link','dismiss','unlink'):
        raise ValueError('Choose a link decision.')
    with maintenance():
        track = get_object_or_404(Track.objects.select_related('edition','recording__artist'),
                                  pk=pk, edition__local_state__in=['draft','confirmed'])
        row = Recording.objects.select_for_update().get(pk=track.recording_id)
        candidate = get_object_or_404(MB, pk=expected['candidate'], kind=KIND, entity_id=row.pk)
        state = comparison(track, candidate, request.user.pk)
        if expected != state:
            raise ValueError('Recording or competing links changed. Compare again.')
        current = state['current']
        if action == 'link':
            if state['shared'] or state['canonical']:
                raise ValueError('Existing provider identities are protected. Keep this as competing evidence.')
            if request.POST.get('confirm') != 'yes' or (state['duplicates'] and request.POST.get('separate') != 'yes'):
                raise ValueError('Confirm the recording and how to handle matching catalog entries.')
            current = dict(recording=candidate.external_id, evidence=candidate.pk, actor=request.user.pk)
        elif action == 'unlink':
            if not current or current['evidence'] != candidate.pk:
                raise ValueError('This association is no longer current.')
            current = None
        elif current and current['evidence'] == candidate.pk:
            raise ValueError('Unlink the current association before dismissing it.')
        event = Event.objects.create(kind='local_recording_link', message=action,
            data={**state, 'action':action, 'next':current, 'provider_id':candidate.external_id})
        # Append the decision to indexed evidence history, including the prior
        # association. Never redirect another recording's tracks or media.
        MB.create(provider='musicbrainz', kind=KIND, entity_id=row.pk, external_id=candidate.external_id,
                  evidence={'action':action, 'actor':request.user.pk, 'candidate':candidate.pk,
                            'event':event.pk, 'previous':state['current'], 'next':current})
        row.provenance = {**row.provenance, 'local_link':current, 'link_revision':event.pk}
        row.manual_fields = sorted(set(row.manual_fields) | {'local_link'})
        row.save(update_fields=['provenance','manual_fields'])
        if action != 'dismiss':
            Edition.objects.filter(track__recording=row).update(publication_dirty=True)


@login_required
@require_http_methods(['GET','POST'])
def reconcile(request, pk):
    if not request.user.is_staff:
        return HttpResponseForbidden()
    track = get_object_or_404(Track.objects.select_related('edition','recording__artist'), pk=pk,
                              edition__local_state__in=['draft','confirmed'])
    recording = track.recording
    history = MB.filter(kind=KIND, entity_id=recording.pk).order_by('-pk')
    if request.method == 'POST':
        try:
            if request.POST.get('action') == 'lookup':
                config = effective()
                evidence = fetch(request.POST, config)
                with transaction.atomic():
                    gate()
                    if config != effective() or not Track.objects.filter(pk=pk, recording=recording).exists():
                        raise ValueError('Recording or settings changed. Repeat the lookup.')
                    item = MB.create(provider='musicbrainz', kind=KIND, entity_id=recording.pk,
                        external_id=evidence['recording'], evidence={**evidence, 'actor':request.user.pk,
                        'action':'lookup', 'placement':str(pk)})
                return redirect(request.path + '?candidate=' + str(item.pk))
            decide(request, pk)
            return redirect('local-links', pk=pk)
        except signing.BadSignature:
            return conflict('Comparison expired. Reopen the recording.')
        except providers.ProviderWait:
            return conflict('MusicBrainz requested a delay. Retry after the provider cooldown.')
        except (OSError, TypeError, KeyError, AttributeError, OverflowError):
            return conflict('MusicBrainz recording unavailable or incomplete.')
        except ValueError as exc:
            return conflict(str(exc))
    context = dict(track=track, record=recording, active=recording.provenance.get('local_link'),
                   section='albums', page=Paginator(history,25).get_page(request.GET.get('page')))
    key = request.GET.get('candidate','')
    if key.isascii() and key.isdecimal() and len(key)<19:
        item = get_object_or_404(history, pk=key, evidence__action='lookup')
        state = comparison(track, item, request.user.pk)
        context.update(item=item, state=state, token=signing.dumps(state,salt=SALT),
            matches=Track.objects.filter(recording_id__in=state['duplicates']).select_related(
                'edition','recording').order_by('recording_id','pk')[:25])
    return render(request, 'native/local_links.html', context)
