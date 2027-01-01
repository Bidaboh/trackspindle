"""Explicit local identities. Preview reads the catalog, approval commits once."""
import datetime
import hashlib
import json
import re
import uuid
from itertools import islice
from pathlib import Path
from urllib.parse import urlencode

from django import forms
from django.contrib.auth.decorators import login_required
from django.core import signing
from django.db import IntegrityError, transaction
from django.http import HttpResponseForbidden
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods

from . import manual_desk

from . import identity, local_identity, metadata_fields, review_comparison, reviews, retention
from .catalog_views import artist_plan, apply_artist
from .configuration import effective
from .discovery import observation_matches
from .models import (Album, Control, Edition, Event, Job, Location, MaintenanceEvent,
                     Medium, Recording, Review, ReviewCandidate, ReviewDecision, Track)


def safe_text(value):
    if value and not metadata_fields.safe_display(value):
        raise forms.ValidationError('Use plain music metadata without private paths or links.')


def field(label, required=False):
    return forms.CharField(label=label, required=required, max_length=512, validators=[safe_text])


def artist_choice(label):
    return forms.CharField(label=label, required=False, max_length=36,
        help_text='Leave blank to preview a single exact match or create if none. Enter an artist UUID to reuse it or “new” for a separate artist.')


class EditionForm(forms.Form):
    extend = forms.BooleanField(required=False, label='Include the suggested extra tracks')
    album = forms.UUIDField(required=False, label='Album group UUID (optional for a new edition)',
                            help_text='Groups contain editions. Leave blank to create a new album group.')
    name = field('Edition title', True)
    credit = field('Album artist credit', True)
    credit_identity = artist_choice('Album artist identity')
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
    performer_identity = artist_choice('Recording artist identity')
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
    edition = Edition.objects.select_related('album').filter(pk=pk).first()
    if edition is None:
        if Album.objects.filter(pk=pk).exists():
            raise ValueError('This is an album group UUID. Select a local draft edition from the search results.')
        raise ValueError('Local draft not found. Check the UUID or search the catalog.')
    if edition.local_state != 'draft' or edition.album.merged_into_id:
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
    field_order = ['target_mode','draft','album','name','credit','credit_identity','date','recording',
                   'recording_title','performer','performer_identity','title','artist','disc','position']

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


def new_edition(data, audit, artist_choice, edition_id=None):
    artist = apply_artist(artist_choice)
    if data['album']:
        album = album_group(data['album'])
    else:
        album = Album.objects.create(title=data['name'], artist=artist, provenance=audit,
                                     manual_fields=['title','artist'])
    return Edition.objects.create(id=edition_id or uuid.uuid4(), album=album, title=data['name'], album_artist=artist,
        album_artist_credit=data['credit'], date=data['date'], local_state='draft',
        provenance=audit, manual_fields=['title','album_artist','date'], publication_dirty=False)


def placement(edition, data, audit, save=False, duration=0, performer_plan=None):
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
                recording.artist = (edition.album_artist if performer_plan.get('same_album_artist')
                                    else apply_artist(performer_plan))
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
    from .path_hints import filename
    hints = filename(row.job.location.relative_path) if row.job.location else {}

    def value(key, hint):
        values = tags.get(key, [])
        if values:
            return values[0] if len(set(values)) == 1 else ''
        return metadata_fields.safe_display(hints.get(hint + '_hint')) or ''

    return dict(title=value('title','title'), artist=value('artist','artist'),
                name=value('album','album'), credit=value('albumartist','albumartist'),
                position=value('tracknumber','track').split('/')[0],
                disc=value('discnumber','disc').split('/')[0])


def recording_plan(recording, data, album_artist=None):
    from .identification_evidence import digest
    if data['recording']:
        from .catalog_manifest import recording_duration
        link=recording.provenance.get('local_link') or {}
        return dict(target=str(recording.artist_id or ''), duration=recording.duration_ms,
                    compared_duration=recording_duration(recording),
                    link=metadata_fields.safe_display(link.get('recording')) or '',
                    revision=digest([link, recording.manual_fields, recording.provenance.get('recording_credit_members')]))
    if not data['performer']:
        if data['performer_identity']:
            raise ValueError('Enter the performer name to select an artist.')
        return {}
    if album_artist and data['performer']==album_artist['name'] and not data['performer_identity']:
        return {**album_artist, 'same_album_artist':True}
    return artist_plan(data['performer'], data['performer_identity'])


def proposal(row, data):
    from . import identifiers, identification_policy
    album_artist=None
    if data['draft']:
        edition = draft_edition(data['draft'])
    else:
        if not data['name'] or not data['credit']:
            raise ValueError('Enter the new edition title and album artist or select a draft.')
        album_artist=artist_plan(data['credit'],data['credit_identity'])
        edition = Edition(title=data['name'], album_artist_credit=data['credit'],
                          date=data['date'], local_state='draft')
        if data['album']:
            edition.album = album_group(data['album'])
    track = placement(edition, data, {})
    analysis=row.job.result['analysis']
    candidate = local_identity.candidate(track, analysis, 'manual_local')
    identification_policy.compare_facts([candidate], identifiers.claims(analysis['tags']))
    # Unsaved objects receive random UUIDs. Only bind catalog IDs for subjects
    # that already exist. New subjects have no selected facts to compare.
    compared={}
    for key,(scope,pk,selection) in candidate.get('compared_facts',{}).items():
        existing={'recording_id':data['recording'], 'edition_id':data['draft'], 'track_id':None}[scope]
        compared[key]=[scope,pk if existing else '',selection]
    performer=recording_plan(track.recording,data,album_artist)
    return dict(text=candidate['text'], conflicts=candidate['conflicts'], delta=candidate['duration_delta_ms'],
                local_comparison=candidate['local_comparison'],
                album_artist=album_artist, draft_artist_id=str(edition.album_artist_id or ''),
                performer_plan=performer, recording_mbid=candidate.get('evidence_recording_id'),
                catalog_revision=candidate['catalog_revision'], compared_facts=compared,
                identifiers=candidate.get('identifiers',{}), identifier_values=candidate.get('identifier_values',{}),
                recording=track.recording.title, performer=(track.recording.artist.name if track.recording.artist else '')
                if data['recording'] else data['performer'], group=edition.album.title if edition.album_id else '',
                group_id=str(edition.album_id or ''), draft=str(data['draft'] or ''), reuse=str(data['recording'] or ''))


def snapshot(row, data, actor):
    return [actor, reviews.version(row, row.job), row.job.result['analysis']['sha256'],
            str(row.held_location_id or ''), {k:str(v or '') for k,v in data.items()}, proposal(row, data)]


class SourceDrift(ValueError):
    """Roll back the new catalog rows before requesting a source sweep."""


def approve(request, row, data, token):
    expected = signing.loads(token, salt='manual-placement', max_age=1800)
    config = effective()
    observed = reviews.observe_source(row, config)
    if not observed:
        return reviews.missing(config, request)
    path = observed.path
    with transaction.atomic():
        gate()
        job = Job.objects.select_for_update().filter(pk=row.job_id, state='review', step='identity_review').first()
        if not job:
            raise ValueError('This job is no longer awaiting identity review. Return to Reviews.')
        current = Review.objects.select_for_update().filter(pk=row.pk, job=job, state='pending').first()
        if not current:
            raise ValueError('This review is no longer pending. Return to Reviews.')
        current.job = job
        if data['recording'] and not Recording.objects.select_for_update().filter(pk=data['recording']).exists():
            raise ValueError('The recording changed. Choose a recording again.')
        if not reviews.staff_current(request.user,config) or snapshot(current, data, request.user.pk) != expected:
            raise ValueError('The proposal or review changed. Preview it again.')
        if not reviews.sources_locked([current],{current.pk:observed}):
            raise SourceDrift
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
        if observed.model is not Location or observed.pk!=loc.pk:
            raise ValueError('Use the current original or held source for a manual placement.')
        try:
            if (not loc.present or not observation_matches(path.lstat(), loc.signature, loc.portable_signature)
                    or str(loc.asset_id) != str(job.result['asset_id'])):
                raise SourceDrift
        except OSError:
            raise SourceDrift from None
        audit = dict(source='manual', actor=request.user.pk, review=str(row.pk),
                     location=str(loc.pk), sha256=expected[2])
        plan=expected[-1]
        edition = (Edition.objects.select_for_update().get(pk=data['draft']) if data['draft']
                   else new_edition(data, audit, plan['album_artist']))
        duration = job.result['analysis']['technical'].get('duration_ms')
        track = placement(edition, data, audit, save=True, performer_plan=plan['performer_plan'],
                          duration=duration if type(duration) == int and duration > 0 else 0)
        evidence = local_identity.candidate(track, job.result['analysis'], 'manual_local')
        from . import identifiers, identification_policy
        identification_policy.compare_facts([evidence], identifiers.claims(job.result['analysis']['tags']))
        if not reviews.sources_locked([current],{current.pk:observed}):
            raise SourceDrift
        signing.loads(token, salt='manual-placement', max_age=1800)
        candidate = ReviewCandidate.objects.create(review=current, evidence=evidence, score=evidence['score'])
        ReviewDecision.objects.create(review=current, actor=request.user, decision={
            'action':'approve', 'candidate':evidence, 'manual':audit, 'proposal':expected[-1],
            'candidate_id':candidate.pk, 'original_rank':'manual_unranked',
            'edition':str(edition.pk), 'recording':str(track.recording_id)})
        current.state = 'approved'
        current.save(update_fields=['state','updated_at'])
        job.state, job.step, job.finished_at = 'queued', 'review_retry', None
        job.retry_baseline, job.available_at = job.attempts, timezone.now()
        job.save(update_fields=['state','step','finished_at','retry_baseline','available_at','updated_at'])
        Event.objects.create(job=job, kind='review_decision', message='Approved manual placement',
                             data={**audit,'track':str(track.pk),'edition':str(edition.pk)})
    if request.POST.get('approve') == 'folder' and row.job.location_id:
        query = urlencode({'folder': 1, 'inbox': request.GET.get('inbox', '') if reviews.inbox_query(request) else ''})
        return redirect(reverse('review', args=[row.pk]) + '?' + query + '#folder-reviews')
    return redirect('album', pk=edition.pk)


@login_required
@never_cache
@require_http_methods(['GET','POST'])
def manual(request, pk):
    if not request.user.is_staff:
        return HttpResponseForbidden()
    row = get_object_or_404(Review.objects.select_related('job__location'), pk=pk)
    if row.state != 'pending' or row.job.state != 'review' or row.job.step != 'identity_review':
        return reviews.conflict('This review is no longer awaiting identification. Return to Reviews.')
    if not (row.job.result.get('analysis') or {}).get('sha256') or Control.objects.get(pk=1).review_sweeping:
        return reviews.conflict('Finish the review scan and source analysis first.')
    if MaintenanceEvent.objects.filter(kind='restore', state__in=['queued', 'running']).exists():
        return reviews.conflict('Wait for the database restore to finish.')
    loc = row.job.location
    if row.job.kind == 'adopt' and (not loc or not loc.present or
            loc.generation != row.job.generation or loc.signature != row.job.signature):
        return reviews.conflict('The original library file changed. Reopen the review.')
    inbox = request.GET.get('inbox', '') if reviews.inbox_query(request) else ''
    if request.method == 'GET':
        desk = request.GET.get('desk')
        if desk in ('album', 'recording', 'draft'):
            return manual_desk.matches(request, desk)
        if desk == 'positions':
            info = manual_desk.positions(request.GET.get('draft'), request.GET.get('disc'),
                                         request.GET.get('position'), request.GET.get('start'))
            return render(request, 'native/manual_positions.html', dict(info, row=row, inbox=inbox))
    initial = suggestions(row)
    if request.GET.get('draft'):
        initial.update(draft=request.GET['draft'], target_mode='existing')
    post = request.POST if request.method == 'POST' else None
    if post is not None and post.get('target_mode') == 'existing':
        post = post.copy()
        for key in ('album', 'name', 'credit', 'credit_identity', 'date'):
            post[key] = ''
    form = ManualForm(post, initial=initial)
    context = dict(form=form, row=row, section='reviews', inbox=inbox,
                   recent_drafts=[edition for edition in reviews.recent_local_editions(request.user)
                                  if edition.local_state == 'draft'])
    context.update(manual_desk.context(row, form))
    if request.GET.get('q'):
        context.update(lookup(request))
    else:
        context['drafts'] = context['recent_drafts']
    if form.is_valid():
        try:
            if request.POST.get('approve'):
                return approve(request, row, form.cleaned_data, request.POST.get('token',''))
            state = snapshot(row, form.cleaned_data, request.user.pk)
            if not form.cleaned_data['recording']:
                context['similar'] = Recording.objects.filter(
                    title__iexact=state[-1]['recording']).select_related('artist').order_by('pk')[:5]
            context.update(preview=state[-1], token=signing.dumps(state, salt='manual-placement'),
                           mapping_checks=[(name,state[-1]['local_comparison'][key])
                                           for key,name in review_comparison.MB_FIELDS.items()
                                           if key in state[-1]['local_comparison']],
                           differences=list(manual_desk.comparison(context['tags'], state[-1])))
        except signing.BadSignature:
            form.add_error(None, 'Expired or invalid preview. Preview again.')
        except SourceDrift:
            return reviews.missing(effective(),request)
        except (IntegrityError, OSError, Location.DoesNotExist, Edition.DoesNotExist):
            return reviews.conflict('Source or catalog changed. Reopen the review.')
        except ValueError as exc:
            form.add_error(None, str(exc))
    return render(request, 'native/manual.html', context)


def roster(edition):
    return Track.objects.filter(edition=edition).select_related('recording__artist').order_by('disc','position')


def fingerprint(edition):
    if not edition:
        return ''
    # The edition row is read again under the catalog gate before a write.
    # Statement triggers cover the whole roster, including bulk edits,
    # performer changes and both sides of a moved track. The workspace
    # paginates placements independently of this constant-size comparison.
    group = edition.album
    artist = edition.album_artist
    fields = ['roster-v2', edition.pk, edition.roster_revision, edition.album_id,
              group.title, group.artist_id, group.merged_into_id, edition.title,
              edition.album_artist_id, edition.album_artist_credit, edition.date,
              edition.country, edition.local_state, edition.manual_fields,
              edition.provenance.get('album_credit_members'),
              [artist.name, artist.merged_into_id, artist.manual_fields] if artist else None]
    return hashlib.sha256(json.dumps(fields, sort_keys=True, default=str).encode()).hexdigest()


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
    from .identity_progress import signal, album_key, edition_key
    edition.local_state = 'confirmed'
    edition.publication_dirty = True
    edition.provenance = {**edition.provenance, 'confirmed_by':actor, 'confirmed_at':timezone.now().isoformat(),
                          'expected_list':revision}
    edition.save(update_fields=['local_state','publication_dirty','provenance'])
    key=edition_key(edition.title,edition.album_artist_credit)
    signal([album_key(edition.title),key],'Local edition confirmed',scoped=[key],
           fact=dict(edition=str(edition.pk),revision=revision))


@login_required
@never_cache
@require_http_methods(['GET', 'POST'])
def manage(request, pk=None, clone=False, target=None):
    from . import edition_workspace
    if not request.user.is_staff:
        return HttpResponseForbidden()
    return edition_workspace.workspace(request, pk, clone, target)
