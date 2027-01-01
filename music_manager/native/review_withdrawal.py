"""Withdraw completed manager publications after a staff placement challenge.

The staff transaction stores pending intents, never moves files. An ordinary
publish worker owns the edition lock and moves each still-proven installation
to a private sibling using the existing no-replace, journaled album protocol.
"""
from contextlib import contextmanager
from pathlib import Path
import uuid

from django.db import transaction
from django.utils import timezone

from . import publication as pub, queue, retention
from .association_guard import fence
from .configuration import effective
from .discovery import invalidate_external, path_key
from .models import Edition, Event, FileOperation, Job, Location, PlacementReturn, Publication, Review


def _busy(edition):
    if FileOperation.objects.filter(job__edition=edition, job__kind__in=['publish', 'metadata_update'],
                                    state__in=['pending', 'conflict']).exists():
        return 'An earlier Share or metadata operation needs attention before this placement can change.'
    active = Job.objects.filter(edition=edition, kind__in=['publish', 'metadata_update'],
                                state__in=['queued', 'running'])
    for row in active:
        if row.kind != 'publish' or row.state != 'queued' or row.attempts or pub.scoped_result(row.result):
            return 'Wait for the current album operation to finish before returning this song to review.'
    return ''


def _plan(edition, config, excluding_ids=(), *, lock=False):
    tracks, sources, missing, conflicts, _ = pub.source_map(
        edition, config, preview=True, excluding_ids=excluding_ids)
    selected = {str(pk): str(loc.asset_id) for pk, loc in sources.items()}
    records = Publication.objects.filter(edition=edition).order_by('profile_id')
    if lock:
        records = records.select_for_update()
    profiles = {}
    blocked = _busy(edition)
    root = retention.role_root(config, 'share')
    for record in records:
        d = record.details
        directory, manifest = d.get('directory'), d.get('manifest')
        if not directory and not manifest:
            # External satisfaction grants no write authority.
            continue
        if (not isinstance(directory, str) or not Path(directory).is_relative_to(root)
                or not isinstance(manifest, list) or not manifest
                or any(not isinstance(item, dict) for item in manifest)):
            blocked = 'Review the incomplete publication history or changed Share path before continuing.'
            continue
        before = {item['track']: item.get('source_asset') for item in manifest if item.get('track')}
        if not tracks or missing or conflicts or selected != before:
            profiles[record.profile_id] = record
    revision = pub.manifest_hash([str(edition.pk), str(root), selected, missing, conflicts,
        [[name, record.updated_at.isoformat(), record.details.get('directory'),
          pub.manifest_hash(record.details.get('manifest'))] for name, record in profiles.items()]])
    return {'profiles': list(profiles), 'missing': missing, 'conflicts': conflicts,
            'revision': revision, 'blocked': blocked}, profiles


def preview(edition, config, excluding_ids):
    """Catalog-only estimate. File and ownership checks belong to the worker."""
    return _plan(edition, config, excluding_ids)[0]


@transaction.atomic
def enqueue(edition, config, actor_id, review_id, expected_profiles, *, affected_tracks=()):
    """Caller holds the edition lock; locations are already detached in this transaction."""
    Edition.objects.select_for_update().get(pk=edition.pk)
    queued = list(Job.objects.select_for_update().filter(edition=edition, kind='publish', state='queued'))
    plan, records = _plan(edition, config, lock=True)
    if plan['blocked']:
        raise ValueError(plan['blocked'])
    if sorted(expected_profiles) != plan['profiles']:
        raise ValueError('The affected Share profiles changed. Review the impact again.')
    invalidate_external([edition.pk])
    Edition.objects.filter(pk=edition.pk).update(publication_dirty=True)
    if not records:
        return None
    # An unstarted ordinary evaluation carries no file intent or special approval.
    for row in queued:
        row.step = 'placement_reopened'
        queue.finish_locked(row, 'superseded', 'Replaced by a staff-requested Share withdrawal.')
    request = {'review': str(review_id), 'actor': str(actor_id), 'profiles': plan['profiles'],
               'tracks': sorted({str(pk) for pk in affected_tracks})}
    job = Job.objects.create(edition=edition, kind='publish', priority=50, step='withdrawal_pending',
        result={'review_withdrawal': request, 'profiles': {key:'withdrawal_pending' for key in records}})
    root = retention.role_root(config, 'share')
    for name, record in records.items():
        uid = uuid.uuid4()
        old = Path(record.details['directory'])
        if pub.publication_path_intents(root, old).exists():
            raise ValueError('Another operation owns this Share directory. Review its status first.')
        archive = old.parent / ('.mm-previous-' + str(uid))
        manifest = record.details['manifest']
        FileOperation.objects.create(id=uid, job=job, source=str(old), destination=str(archive),
            resource_key=pub.publication_resource_key(root, old), expected_sha256=pub.manifest_hash(manifest),
            details={'kind': 'review_withdrawal', 'edition': str(edition.pk), 'profile': name,
                     'review': str(review_id), 'root': str(root), 'old_directory': str(old),
                     'old_manifest': manifest, 'album_move_version': 1})
        pub.state(record, 'withdrawal_pending', review_withdrawal={
            'job': str(job.pk), 'review': str(review_id), 'status': 'withdrawal_pending'})
    Event.objects.create(job=job, kind='withdrawal_requested',
                         message='Placement reopened. Share withdrawal queued.', data=request)
    return job.pk


def _current(job, op, record, root):
    """Validate the exact journal and original publication before mutating either."""
    cfg = effective()
    if not cfg['MEDIA_WRITE_ENABLED'] or retention.role_root(cfg, 'share') != root:
        raise ValueError('Media writes are disabled or the Share root changed.')
    if (not FileOperation.objects.select_for_update().filter(pk=op.pk, job=job,
            state='pending', details=op.details, updated_at=op.updated_at, source=op.source,
            destination=op.destination, resource_key=op.resource_key, expected_sha256=op.expected_sha256).exists()
            or not Publication.objects.select_for_update().filter(pk=record.pk,
                details=record.details, updated_at=record.updated_at).exists()
            or pub.publication_path_intents(root, Path(op.source)).exclude(pk=op.pk).exists()):
        raise ValueError('Publication or withdrawal changed. Preserve both paths for inspection.')


def paths(job, op, record, config):
    """Validate the operation before either inspection or execution."""
    root = retention.role_root(config, 'share')
    name = record.profile_id
    d = op.details
    manifest = d['old_manifest']
    old = pub.recorded_directory(root, op.source, name)
    archive = old.parent / ('.mm-previous-' + str(op.pk))
    request = job.result['review_withdrawal']
    marker = record.details.get('review_withdrawal', {})
    if (op.state != 'pending' or d.get('kind') != 'review_withdrawal'
            or d.get('edition') != str(job.edition_id) or d.get('profile') != name
            or d.get('review') != request['review'] or marker.get('review') != d['review']
            or marker.get('job') != str(job.pk) or d.get('root') != str(root)
            or op.destination != str(archive) or d.get('old_directory') != str(old)
            or op.resource_key != pub.publication_resource_key(root, old)
            or record.details.get('manifest') != manifest or record.details.get('directory') != str(old)
            or op.expected_sha256 != pub.manifest_hash(manifest)):
        raise ValueError('Withdrawal no longer matches the recorded publication.')
    return root, old, archive


def _restored(request):
    # Only an explicit approval through return_review.register stamps these
    # rows. A different placement or a merely closed review cannot cancel.
    tracks = set(request['tracks'])
    # A stale approval can reopen the same source job with a new review ID.
    original = Review.objects.filter(pk=request['review']).values('job_id')
    returned = PlacementReturn.objects.filter(review__job_id__in=original, track_id__in=tracks)
    rows = list(returned.values_list('track_id', 'restored_at'))
    return bool(rows and all(stamp for _, stamp in rows) and {str(pk) for pk, _ in rows} == tracks)


def _original_sources(edition, config, manifest):
    tracks, selected, missing, conflicts, _ = pub.source_map(edition, config)
    audio = [item for item in manifest if item.get('track')]
    expected = {item['track']:item.get('source_asset') for item in audio}
    if (tracks and not missing and not conflicts and len(audio) == len(tracks)
            and {str(pk):str(loc.asset_id) for pk,loc in selected.items()} == expected):
        return tracks, selected
    return None


def _start_or_supersede(job, op, record, config, root, old, archive, original, receipt):
    """Only a pristine intent may be superseded. Never cancel an interrupted move."""
    request = job.result['review_withdrawal']
    manifest = op.details['old_manifest']
    if any(k in op.details for k in ('archive_evidence','archive_arrival','install_phase')):
        raise ValueError('The withdrawal has incomplete move evidence. Inspect it before continuing.')
    # Serialize the first durable receipt with explicit placement restoration.
    with retention.claim_guard(job, operation=op):
        fence(decision=True)
        _current(job, op, record, root)
        sources = _restored(request) and _original_sources(job.edition, config, manifest)
        if not sources:
            pub._record_move(op, withdrawal_receipt=receipt)
            return False
    # Hash outside row locks. An incomplete album still needs withdrawal.
    tracks, selected = sources
    observations = {}
    try:
        for track in tracks:
            pub._verified_source(track, selected, config, observations=observations)
    except ValueError:
        pub._record_move(op, withdrawal_receipt=receipt)
        return False
    pub._verified_album(old, manifest)
    with retention.claim_guard(job, operation=op):
        fence(decision=True)
        current = effective()
        edition = pub._lock_sources(job.edition_id, current, {}, observations)
        _current(job, op, record, root)
        if not _restored(request) or not _original_sources(edition, current, manifest):
            raise ValueError('The restored album changed during verification. Check its sources and retry.')
        for loc in selected.values():
            info = pub.checked_path(loc, current).lstat()
            if observations[loc.pk][-2:] != (pub.signature(info), info.st_ctime_ns):
                raise ValueError('A restored source changed during verification. Inspect it and retry.')
        if issue := pub.ownership_issue(record, root, old, manifest, verify_legacy_bytes=False):
            raise ValueError(issue)
        pub._require_snapshot(old, original)
        if pub.present(archive) or not pub.catalog_destination_free(root, old, edition):
            raise ValueError('The Share directory or recovery path changed. Preserve both paths.')
        marker = record.details['review_withdrawal']
        pub.state(record, 'published', review_withdrawal={
            **marker, 'status':'withdrawal_superseded', 'operation':str(op.pk)})
        op.state = 'superseded'
        op.save(update_fields=['state','updated_at'])
        Event.objects.create(job=job, kind='withdrawal_superseded',
            message='Staff restored the original placement. The verified Share album was kept.',
            data={'operation':str(op.pk), 'profile':record.profile_id, 'review':request['review']})
    return True


def _withdraw(job, op, record, config):
    root, old, archive = paths(job, op, record, config)
    d = op.details
    name = record.profile_id
    manifest = d['old_manifest']
    marker = record.details['review_withdrawal']
    request = job.result['review_withdrawal']
    with pub.destination_locks(old, archive):
        pub.check_registration(root, old, manifest)
        if not pub.catalog_destination_free(root, old, job.edition):
            raise ValueError('Another catalog placement occupies the album directory.')
        if not pub.present(archive):
            if d.get('archive_arrival') or d.get('install_phase') not in (None, 'archive_prepared'):
                raise ValueError('Withdrawal archive disappeared. Preserve the operation.')
            original = pub._album_snapshot(old)
            if issue := pub.ownership_issue(record, root, old, manifest):
                raise ValueError(issue)
            if 'cover.jpg' in original[2]:
                pub._prior_cover(record, root, old, manifest)
            if set(original[2]) != {item['name'] for item in manifest}:
                raise ValueError('Directory differs from the intended manifest. Inspect all additional or missing files.')
            receipt = pub._receipt(original)
            if d.get('withdrawal_receipt', receipt) != receipt:
                raise ValueError('The original Share directory changed after withdrawal started.')
            if 'withdrawal_receipt' not in d and _start_or_supersede(
                    job, op, record, config, root, old, archive, original, receipt):
                return 'published'

            @contextmanager
            def admit():
                with retention.claim_guard(job, operation=op):
                    fence()
                    _current(job, op, record, root)
                    pub._require_snapshot(old, original)
                    yield
            pub.install_directory(old, archive, op=op, manifest=manifest, phase='archive', admission=admit)
        snapshot = pub._verify_move(op, 'archive', old, archive, manifest)
        arrival = pub.move_arrival(op, 'archive')
        departure = arrival['departure'] if arrival else pub._receipt(snapshot)
        if pub.present(old) or not departure or departure != op.details.get('withdrawal_receipt'):
            raise ValueError('Cannot verify the original Share withdrawal. Preserve both paths.')
        with retention.claim_guard(job, operation=op):
            fence()
            _current(job, op, record, root)
            pub._require_snapshot(archive, snapshot)
            if pub.present(old):
                raise ValueError('The Share directory was reoccupied. Inspect before proceeding.')
            for item in manifest:
                if not item.get('track'):
                    continue
                relative = str((old / item['name']).relative_to(root))
                # A concurrent scan can already have observed the deliberate absence.
                rows = Location.objects.filter(path_key=path_key('share', root, relative),
                    role='share', root=str(root), relative_path=relative, track_id=item['track'],
                    asset__sha256=item['sha256'])
                if rows.filter(present=True, managed=True).update(
                        present=False, managed=False, updated_at=timezone.now()) != 1 and not rows.filter(present=False).exists():
                    raise ValueError('A managed Share registration changed. Inspect before proceeding.')
            previous = {k: record.details.pop(k) for k in
                        ('manifest','directory','source_signature','metadata_summary') if k in record.details}
            previous['withdrawn_tracks'] = request['tracks']
            pub.state(record, 'withdrawn', previous_install=previous, review_withdrawal={
                **marker, 'status':'withdrawn', 'operation': str(op.pk)})
            op.state = 'done'
            op.save(update_fields=['state','updated_at'])
            Event.objects.create(job=job, kind='share_withdrawn', message=name,
                                 data={'operation': str(op.pk), 'review': request['review']})
    return 'withdrawn'


def process(job, config):
    """Resume each individual profile. A blocked path must not prevent the others."""
    with retention.resource_lock('native-edition:' + str(job.edition_id)):
        request = job.result['review_withdrawal']
        errors, outcomes = {}, {}
        for name in request['profiles']:
            op = FileOperation.objects.get(job=job, details__profile=name, details__kind='review_withdrawal')
            if op.state in ('done','superseded'):
                outcomes[name] = 'withdrawn' if op.state == 'done' else 'published'
                continue
            record = Publication.objects.get(edition_id=job.edition_id, profile_id=name)
            try:
                if not config['MEDIA_WRITE_ENABLED']:
                    raise ValueError('Media writes are disabled. Enable them before withdrawal.')
                outcomes[name] = _withdraw(job, op, record, config)
            except (ValueError, OSError, KeyError, TypeError) as exc:
                from .logfiles import diagnostic
                errors[name] = diagnostic(exc)[:1000] or 'Check the Share album and retry the withdrawal.'
                with retention.claim_guard(job):
                    record = Publication.objects.select_for_update().get(pk=record.pk)
                    marker = record.details.get('review_withdrawal', {})
                    if marker.get('job') == str(job.pk):
                        pub.state(record, 'withdrawal_blocked', error=errors[name],
                                  review_withdrawal={**marker, 'status':'withdrawal_blocked'})
                outcomes[name] = 'withdrawal_blocked'
        with transaction.atomic():
            row = queue.owned(job)
            row.result = {**row.result, 'profiles': outcomes, 'profile_errors': errors}
            kept = set(outcomes.values()) == {'published'}
            row.step = ('withdrawal_blocked' if errors else
                        'withdrawal_superseded' if kept else 'share_withdrawn')
            row.progress = 100
            if not errors:
                Edition.objects.filter(pk=job.edition_id).update(publication_dirty=True)
            queue.finish_locked(row, 'blocked' if errors else 'superseded' if kept else 'succeeded',
                                'Inspect the affected Share profiles before retrying.' if errors else '')
