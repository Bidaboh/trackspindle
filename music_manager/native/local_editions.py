"""Explicit local identities. Preview reads the catalog, approval commits once."""
import datetime
import hashlib
import json
import re
import uuid
from itertools import islice
from pathlib import Path

from django import forms
from django.contrib.auth.decorators import login_required
from django.core import signing
from django.core.paginator import Paginator
from django.db import IntegrityError, transaction
from django.db.models import Exists, OuterRef
from django.http import HttpResponseForbidden
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_http_methods

from . import identity, local_identity, metadata_fields, review_comparison, reviews, retention
from .catalog_views import named_artist
from .configuration import effective
from .discovery import signature, observation_matches
from .models import (Album, Control, Edition, Event, Job, Location, MaintenanceEvent,
                     Medium, Recording, Review, ReviewCandidate, ReviewDecision, Track)


def safe_text(value):
    if value and not metadata_fields.safe_display(value):
        raise forms.ValidationError('Use plain music metadata without private paths or links.')


def field(label, required=False):
    return forms.CharField(label=label, required=required, max_length=512, validators=[safe_text])


class EditionForm(forms.Form):
    album = forms.UUIDField(required=False, label='Album group UUID (optional for a new edition)',
                            help_text='Groups contain editions. Leave blank to create a new album group.')
    name = field('Edition title', True)
    credit = field('Album artist credit', True)
    date = field('Edition date if known (YYYY, YYYY-MM or YYYY-MM-DD)')

    def clean_date(self):
        value = self.cleaned_data['date']
        if value:
            try:
                if not re.fullmatch(r'[0-9]{4}(?:-[0-9]{2}(?:-[0-9]{2})?)?', value):
                    raise ValueError
                datetime.date.fromisoformat(value + {4:'-01-01', 7:'-01', 10:''}[len(value)])
            except ValueError:
                raise forms.ValidationError('Enter a valid date or leave it blank.') from None
        return value


class PlacementForm(forms.Form):
    recording = forms.UUIDField(required=False, label='Reuse recording UUID (blank creates a recording)')
    recording_title = field('New recording title (defaults to track title)')
    performer = field('New recording artist if known')
    title = field('Track title', True)
    artist = field('Track credit if known (independent of recording artist)')
    disc = forms.IntegerField(min_value=1, max_value=65535)
    position = forms.IntegerField(label='Track number', min_value=1, max_value=65535)


def album_group(pk):
    album = Album.objects.filter(pk=pk, merged_into=None).first()
    if album is None:
        if Edition.objects.filter(pk=pk).exists():
            raise ValueError('This UUID identifies an edition. To add a track to an existing local draft, use the draft edition field. To create another edition under the same group, use its Album group UUID.')
        raise ValueError('Album group not found. Check the UUID or search the catalog.')
    return album


def draft_edition(pk):
    edition = Edition.objects.filter(pk=pk).first()
    if edition is None:
        if Album.objects.filter(pk=pk).exists():
            raise ValueError('This is an album group UUID. Select a local draft edition from the search results.')
        raise ValueError('Local draft not found. Check the UUID or search the catalog.')
    if edition.local_state != 'draft':
        raise ValueError('This edition does not accept new positions. Select a local draft, create a separate edition, or use local placement search for an existing track.')
    return edition


def existing_recording(pk):
    recording = Recording.objects.select_related('artist').filter(pk=pk).first()
    if recording is None:
        raise ValueError('Recording not found. Check the recording UUID or leave it blank to create a recording.')
    return recording


class ManualForm(PlacementForm, EditionForm):
    target_mode = forms.ChoiceField(label='Where should this track go?', widget=forms.RadioSelect,
        choices=[('existing','Add to an existing local draft'), ('new','Create a new local edition')])
    draft = forms.UUIDField(required=False, label='Existing local draft edition UUID',
        help_text='Use the UUID shown beside Local draft on the edition page or choose a draft above.')
    name = field('New edition title')
    credit = field('New album artist credit')
    field_order = ['target_mode','draft','album','name','credit','date','recording',
                   'recording_title','performer','title','artist','disc','position']

    def clean(self):
        data = super().clean()
        mode = data.get('target_mode')
        if mode == 'existing':
            if not data.get('draft') and 'draft' not in self.errors:
                self.add_error('draft','Choose the local draft edition to receive this track.')
            elif data.get('draft'):
                try:
                    draft_edition(data['draft'])
                except ValueError as exc:
                    self.add_error('draft', str(exc))
        elif mode == 'new':
            if data.get('draft'):
                self.add_error('draft','Clear this field when creating a new edition, or choose Add to an existing local draft.')
            if data.get('album'):
                try:
                    album_group(data['album'])
                except ValueError as exc:
                    self.add_error('album', str(exc))
            for key in ('name','credit'):
                if not data.get(key) and key not in self.errors:
                    self.add_error(key,'This field is required for a new edition.')
        if data.get('recording'):
            try:
                existing_recording(data['recording'])
            except ValueError as exc:
                self.add_error('recording', str(exc))
        return data


def lookup(request):
    q = request.GET.get('q', '').strip()[:512]
    if not q:
        return {}
    return dict(q=q, recordings=Recording.objects.filter(title__icontains=q).select_related('artist').order_by('pk')[:25],
                albums=Album.objects.filter(title__icontains=q, merged_into=None).select_related('artist').order_by('pk')[:25],
                drafts=Edition.objects.filter(local_state='draft', title__icontains=q).order_by('pk')[:25])


def gate():
    control = Control.objects.select_for_update().get(pk=1)
    if control.review_sweeping or MaintenanceEvent.objects.filter(kind='restore', state__in=['queued','running']).exists():
        raise ValueError('Wait for the review scan or restore to finish.')
    identity.lock_key('native-catalog-identity')


def new_edition(data, audit, edition_id=None):
    artist = named_artist(data['credit'])
    if data['album']:
        album = album_group(data['album'])
    else:
        album = Album.objects.create(title=data['name'], artist=artist, provenance=audit,
                                     manual_fields=['title','artist'])
    return Edition.objects.create(id=edition_id or uuid.uuid4(), album=album, title=data['name'], album_artist=artist,
        album_artist_credit=data['credit'], date=data['date'], local_state='draft',
        provenance=audit, manual_fields=['title','album_artist','date'], publication_dirty=False)


def placement(edition, data, audit, save=False, duration=0):
    if edition.local_state != 'draft':
        raise ValueError('Only an unconfirmed local edition accepts additional positions.')
    if Track.objects.filter(edition=edition, disc=data['disc'], position=data['position']).exists():
        raise ValueError('Position occupied. Use local placement search to approve the existing track or choose another position.')
    if data['recording']:
        recording = existing_recording(data['recording'])
    else:
        recording = Recording(title=data['recording_title'] or data['title'], provenance=audit, duration_ms=duration,
                              manual_fields=['title','artist'])
        if save:
            if data['performer']:
                recording.artist = named_artist(data['performer'])
            recording.save()
    track = Track(edition=edition, recording=recording, title=data['title'], disc=data['disc'],
                  position=data['position'], manual_fields=['title','artist','disc','position','recording'],
                  provenance={**audit, 'track_artist_credit':data['artist']})
    if save:
        Medium.objects.get_or_create(edition=edition, position=track.disc)
        track.save()
    return track


def suggestions(row):
    tags = review_comparison.visible_tags(row.job.result['analysis'])
    hints = local_identity.filename(row.job.location.relative_path)

    def value(key, hint):
        values = tags.get(key, [])
        if values:
            return values[0] if len(set(values)) == 1 else ''
        return metadata_fields.safe_display(hints.get(hint + '_hint')) or ''

    return dict(title=value('title','title'), artist=value('artist','artist'),
                name=value('album','album'), credit=value('albumartist','albumartist'),
                position=value('tracknumber','track').split('/')[0],
                disc=value('discnumber','disc').split('/')[0])


def proposal(row, data):
    if data['draft']:
        edition = draft_edition(data['draft'])
    else:
        if not data['name'] or not data['credit']:
            raise ValueError('Enter the new edition title and album artist or select a draft.')
        edition = Edition(title=data['name'], album_artist_credit=data['credit'],
                          date=data['date'], local_state='draft')
        if data['album']:
            edition.album = album_group(data['album'])
    track = placement(edition, data, {})
    candidate = local_identity.candidate(track, row.job.result['analysis'], 'manual_local')
    return dict(text=candidate['text'], conflicts=candidate['conflicts'], delta=candidate['duration_delta_ms'],
                recording=track.recording.title, performer=(track.recording.artist.name if track.recording.artist else '')
                if data['recording'] else data['performer'], group=edition.album.title if edition.album_id else '',
                group_id=str(edition.album_id or ''), draft=str(data['draft'] or ''), reuse=str(data['recording'] or ''))


def snapshot(row, data, actor):
    return [actor, reviews.version(row, row.job), row.job.result['analysis']['sha256'],
            str(row.held_location_id or ''), {k:str(v or '') for k,v in data.items()}, proposal(row, data)]


def approve(request, row, data, token):
    expected = signing.loads(token, salt='manual-placement', max_age=1800)
    config = effective()
    path = reviews.available(row, config)
    if not path:
        return reviews.missing(config)
    stamp = signature(path.stat())
    with transaction.atomic():
        gate()
        job = Job.objects.select_for_update().filter(pk=row.job_id, state='review', step='identity_review').first()
        if not job:
            raise ValueError('This job is no longer awaiting identity review. Return to Reviews.')
        current = Review.objects.select_for_update().filter(pk=row.pk, job=job, state='pending').first()
        if not current:
            raise ValueError('This review is no longer pending. Return to Reviews.')
        current.job = job
        if effective() != config or snapshot(current, data, request.user.pk) != expected:
            raise ValueError('The proposal or review changed. Preview it again.')
        locations = Location.objects.select_for_update()
        held = False
        if current.held_location_id and job.kind != 'adopt':
            loc = locations.get(pk=current.held_location_id)
            held = (loc.role == 'hold' and loc.root == config['PRE_SHARE_DIRECTORY_PATH']
                    and Path(loc.root) / loc.relative_path == path)
        if not held:
            loc = locations.get(pk=job.location_id)
            if (loc.generation != job.generation or loc.signature != job.signature
                    or Path(loc.root) / loc.relative_path != path):
                raise ValueError('Source observation changed. Reopen the review.')
        if (not loc.present or not observation_matches(path.stat(), loc.signature, loc.portable_signature)
                or str(loc.asset_id) != str(job.result['asset_id']) or path.is_symlink()
                or signature(path.stat()) != stamp):
            raise ValueError('Source changed. Reopen the review.')
        audit = dict(source='manual', actor=request.user.pk, review=str(row.pk),
                     location=str(loc.pk), sha256=expected[2])
        edition = (Edition.objects.select_for_update().get(pk=data['draft']) if data['draft']
                   else new_edition(data, audit))
        duration = job.result['analysis']['technical'].get('duration_ms')
        track = placement(edition, data, audit, save=True,
                          duration=duration if type(duration) == int and duration > 0 else 0)
        evidence = local_identity.candidate(track, job.result['analysis'], 'manual_local')
        ReviewCandidate.objects.create(review=current, evidence=evidence, score=evidence['score'])
        ReviewDecision.objects.create(review=current, actor=request.user, decision={
            'action':'approve', 'candidate':evidence, 'manual':audit, 'proposal':expected[-1],
            'edition':str(edition.pk), 'recording':str(track.recording_id)})
        current.state = 'approved'
        current.save(update_fields=['state','updated_at'])
        job.state, job.step, job.finished_at = 'queued', 'review_retry', None
        job.retry_baseline, job.available_at = job.attempts, timezone.now()
        job.save(update_fields=['state','step','finished_at','retry_baseline','available_at','updated_at'])
        Event.objects.create(job=job, kind='review_decision', message='Approved manual placement',
                             data={**audit,'track':str(track.pk),'edition':str(edition.pk)})
    return redirect('album', pk=edition.pk)


@login_required
@require_http_methods(['GET','POST'])
def manual(request, pk):
    if not request.user.is_staff:
        return HttpResponseForbidden()
    row = get_object_or_404(Review.objects.select_related('job__location'), pk=pk)
    if row.state != 'pending' or row.job.state != 'review' or row.job.step != 'identity_review':
        return reviews.conflict('This review is no longer awaiting identification. Return to Reviews.')
    if not (row.job.result.get('analysis') or {}).get('sha256') or Control.objects.get(pk=1).review_sweeping:
        return reviews.conflict('Finish the review scan and source analysis first.')
    initial = suggestions(row)
    if request.GET.get('draft'):
        initial.update(draft=request.GET['draft'], target_mode='existing')
    form = ManualForm(request.POST if request.method == 'POST' else None, initial=initial)
    context = dict(lookup(request), form=form, row=row, section='reviews', manual_lookup=True)
    if not context.get('q'):
        context['drafts'] = Edition.objects.filter(local_state='draft').order_by('title','pk')[:25]
    try:
        selected = uuid.UUID(str(form['draft'].value()))
    except (ValueError, TypeError):
        selected = None
    if selected:
        context['selected_draft'] = Edition.objects.filter(pk=selected, local_state='draft').first()
    context['destination_fields'] = [form[k] for k in ('target_mode','draft')]
    context['new_edition_fields'] = [form[k] for k in ('album','name','credit','date')]
    context['recording_fields'] = [form[k] for k in ('recording','recording_title','performer')]
    context['placement_fields'] = [form[k] for k in ('title','artist','disc','position')]
    if form.is_valid():
        try:
            if request.POST.get('approve'):
                return approve(request, row, form.cleaned_data, request.POST.get('token',''))
            state = snapshot(row, form.cleaned_data, request.user.pk)
            if not form.cleaned_data['recording']:
                context['similar'] = Recording.objects.filter(
                    title__iexact=state[-1]['recording']).select_related('artist').order_by('pk')[:5]
            context.update(preview=state[-1], token=signing.dumps(state, salt='manual-placement'))
        except signing.BadSignature:
            form.add_error(None, 'Expired or invalid preview. Preview again.')
        except (IntegrityError, OSError):
            return reviews.conflict('Source or catalog changed. Reopen the review.')
        except ValueError as exc:
            form.add_error(None, str(exc))
    return render(request, 'native/manual.html', context)


def roster(edition):
    return Track.objects.filter(edition=edition).select_related('recording__artist').order_by('disc','position')


def fingerprint(edition):
    if not edition:
        return ''
    digest = hashlib.sha256()
    def feed(values):
        digest.update(json.dumps(values, ensure_ascii=False, default=str).encode())
    feed([edition.id, edition.album_id, edition.title, edition.album_artist_credit, edition.date, edition.local_state])
    for t in roster(edition).iterator(chunk_size=250):
        feed([t.pk, t.disc, t.position, t.title, t.recording_id, t.recording.title, local_identity.track_artist(t)])
    return digest.hexdigest()


def copy_list(source, target, audit):
    # One explicit catalog operation. Never copy ownership, file references,
    # selected versions, provider mappings, or placement-specific evidence.
    rows = roster(source).iterator(chunk_size=250)
    previous = 0
    while batch := list(islice(rows, 250)):
        placements = []
        for t in batch:
            if previous != t.disc:
                Medium.objects.get_or_create(edition=target, position=t.disc)
                previous = t.disc
            placements.append(Track(edition=target, recording_id=t.recording_id, disc=t.disc,
                position=t.position, title=t.title, manual_fields=['title','artist','recording','disc','position'],
                provenance={**audit, 'based_on_track':str(t.pk), 'track_artist_credit':local_identity.track_artist(t)}))
        Track.objects.bulk_create(placements)


def confirm(edition, actor, revision):
    previous_disc = position = 0
    for disc, number in roster(edition).values_list('disc','position').iterator():
        if disc == previous_disc + 1:
            previous_disc, position = disc, 0
        if not disc or disc != previous_disc or number != position + 1:
            raise ValueError('Fill missing discs and track positions starting at 1 before confirming.')
        position = number
    if not position:
        raise ValueError('Add the expected tracks first.')
    edition.local_state = 'confirmed'
    edition.publication_dirty = True
    edition.provenance = {**edition.provenance, 'confirmed_by':actor, 'confirmed_at':timezone.now().isoformat(),
                          'expected_list':revision}
    edition.save(update_fields=['local_state','publication_dirty','provenance'])


@login_required
@require_http_methods(['GET','POST'])
def manage(request, pk=None, clone=False, target=None):
    if not request.user.is_staff:
        return HttpResponseForbidden()
    base = get_object_or_404(Edition, pk=pk) if pk else None
    if clone and not target and request.GET.get('target'):
        try:
            destination = uuid.UUID(request.GET['target'].strip())
        except ValueError:
            return reviews.conflict('Enter the destination draft UUID.')
        return redirect('local-import', pk=pk, target=destination)
    destination = get_object_or_404(Edition, pk=target, local_state='draft') if target else None
    editing = bool(base and not clone)
    if editing and base.local_state != 'draft':
        return reviews.conflict('Create a separate local edition to change this tracklist.')
    initial = dict(name=base.title, credit=base.album_artist_credit, album=base.album_id) if clone else {}
    form_class = PlacementForm if editing else EditionForm
    action = request.POST.get('action')
    form = form_class(request.POST if request.method == 'POST' and action != 'confirm' else None, initial=initial)
    actor = request.user.pk
    state = [actor, str(pk or ''), clone, fingerprint(destination), fingerprint(base)]
    context = dict(lookup(request), base=base, destination=destination, editing=editing, form=form, clone=clone, section='albums',
                   token=signing.dumps([state, str(uuid.uuid4())], salt='local-tracklist'))
    if base:
        context['page'] = Paginator(roster(base), 100).get_page(request.GET.get('page'))
    if request.method == 'POST' and (target or (editing and action == 'confirm') or form.is_valid()):
        try:
            previous, nonce = signing.loads(request.POST.get('token',''), salt='local-tracklist', max_age=3600)
            if state != previous:
                raise ValueError('Tracklist changed. Review the current list again.')
            if (clone or action == 'confirm') and request.POST.get('agree') != 'yes':
                raise ValueError('Confirm the entire list, including other pages, before continuing.')
            audit = dict(source='local_catalog', actor=actor)
            with retention.resource_lock('native-edition:' + str(target or pk or nonce)), transaction.atomic():
                gate()
                if base:
                    base = Edition.objects.select_for_update().get(pk=pk)
                    if fingerprint(base) != previous[-1]:
                        raise ValueError('Edition changed. Reload the tracklist.')
                if editing:
                    edition = base
                    if action == 'confirm':
                        confirm(edition, actor, previous[-1])
                        audit.update(action='confirmed', revision=previous[-1])
                    else:
                        track = placement(edition, form.cleaned_data, audit, save=True)
                        audit.update(action='added', track=str(track.pk), recording=str(track.recording_id))
                else:
                    if clone:
                        audit.update(based_on=str(pk), revision=previous[-1])
                    if target:
                        edition = Edition.objects.select_for_update().get(pk=target)
                        if edition.local_state != 'draft' or fingerprint(edition) != previous[-2]:
                            raise ValueError('Destination changed. Reload the draft.')
                        occupied = Track.objects.filter(edition=edition, disc=OuterRef('disc'),
                                                        position=OuterRef('position'))
                        if Track.objects.filter(edition=base).filter(Exists(occupied)).exists():
                            raise ValueError('One or more positions are occupied. Nothing was imported.')
                    else:
                        edition = new_edition(form.cleaned_data, audit, uuid.UUID(nonce))
                    if clone:
                        if not Track.objects.filter(edition=base).exists():
                            raise ValueError('The source has no tracks to reuse.')
                        copy_list(base, edition, audit)
                    audit.update(action='extended' if target else 'created')
                Event.objects.create(kind='local_tracklist', message='Local edition ' + audit['action'],
                                     data={**audit, 'edition':str(edition.pk)})
            return redirect('album', pk=edition.pk)
        except (signing.BadSignature, IntegrityError):
            return reviews.conflict('Expired or already applied. Reload the catalog before continuing.')
        except ValueError as exc:
            context['error'] = str(exc)
    return render(request, 'native/local_tracklist.html', context)
