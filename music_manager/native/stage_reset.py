"""Staff supersession of unstarted, role-specific raw metadata stages."""
import stat
from pathlib import Path
from types import SimpleNamespace

from django.contrib.auth.decorators import login_required
from django.core import signing
from django.core.exceptions import ObjectDoesNotExist, ValidationError
from django.db import connection, transaction
from django.db.models import Q
from django.http import HttpResponseForbidden
from django.shortcuts import render
from django.urls import reverse
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods

from . import metadata, metadata_policy, processing, queue, restore_dispatch, retention, reviews, upgrades
from .configuration import effective
from .confirmations import problem
from .discovery import checked_path, excluded_path, exclusion_patterns, observation_matches, path_key
from .group_approval import digest
from .models import (AudioAsset, Control, Event, Evidence, FileOperation, Job, Location,
                     MaintenanceEvent, MetadataCopy, Review, Track)


ROLES = ('pre-share', 'jellyfin')
STEPS = ('retaining', 'retention_disabled', 'existing_version_conflict', 'quality_conflict',
         'equal_lossy_quality', 'competing_versions', 'destination_conflict', 'better_version_exists',
         'existing_playback_version', 'partial_retention', 'metadata_required', 'adopted_version_protected',
         'pending_track_operation')


class Unavailable(Exception):
    """A fixed, operator-facing refusal."""


def _former_path(root, relative):
    """An absent catalog entry alone cannot supersede an installed copy."""
    path = root / relative
    with retention.open_directory(root):
        try:
            with retention.open_directory(path.parent) as parent:
                if retention.entry_info(parent, path.name) is not None:
                    raise Unavailable('An earlier installation path is occupied. Inspect both locations.')
        except FileNotFoundError:
            # An old album directory may have disappeared with the track.
            # The configured root itself must still be accessible.
            with retention.open_directory(root):
                pass


def _current_receipts(rows, done, installed, original, track, copies, config):
    """Match immutable history against one live installation per role."""
    current = {}
    if not done:
        return current
    ids = {op.details['asset'] for op in done}
    lineage = {str(original.pk): original.sha256}
    lineage.update((str(key), sha) for key, sha in rows(MetadataCopy).filter(
        source=original, track=track, output_id__in=ids).values_list('output_id','output__sha256'))
    for op in done:
        d = op.details
        role = d['role']
        loc = installed.get(role)
        root = retention.role_root(config, role)
        relative = Path(d['relative'])
        if (not loc or d.get('root') != str(root) or relative.is_absolute() or '..' in relative.parts
                or not relative.parts or str(relative) != d['relative'] or str(root/relative) != op.destination
                or op.resource_key != path_key(role,root,d['relative'])
                or d.get('track') != str(track.pk) or lineage.get(d['asset']) != op.expected_sha256
                or d.get('kind','hardlink') not in ('hardlink','track_upgrade')):
            raise Unavailable('A completed operation lacks matching placement or audio lineage. Preserve all stages.')
        if op.resource_key != loc.path_key:
            _former_path(root, relative)
            continue
        if (loc.relative_path != d['relative'] or str(loc.asset_id) != d['asset']
                or op.expected_sha256 != loc.asset.sha256
                or d.get('placement', retention.placement(track)) != retention.placement(track)
                or str(loc.asset_id) != copies.get(role, {}).get('asset', str(original.pk))):
            continue
        if d.get('kind') == 'track_upgrade':
            if not loc.managed or not loc.portable_signature or d.get('file_install',{}).get('signature') != loc.portable_signature:
                continue
        elif d.get('manager_installed') is True and (not loc.managed or not (
                d.get('installed_signature') == loc.signature or
                (loc.portable_signature and d.get('installed_portable_signature') == loc.portable_signature))):
            continue
        current[role] = op
    if set(current) != {op.details['role'] for op in done}:
        raise Unavailable('An installed copy no longer matches its file operation. Preserve all stages.')
    return current


def selection(pk, config, *, lock=False):
    """Rebuild the displayed scope from the exact role journals and current placement."""
    def rows(model):
        return model.objects.select_for_update(of=('self',)) if lock else model.objects

    job = rows(Job).get(pk=pk, kind='raw', state__in=('blocked','failed'), step__in=STEPS)
    result = job.result
    copies = result.get('metadata_copies')
    if (not isinstance(copies,dict) or not copies or not result.get('source') or set(copies).difference(ROLES)
            or not all(isinstance(r,dict) for r in copies.values())
            or result.get('metadata_copy') not in copies.values()):
        raise Unavailable('No independent role stages are available. Keep older shared copies for inspection.')
    track = rows(Track).select_related('edition','recording').get(pk=result['track_id'])
    placement = processing.placement(track)
    paths = [str(Path(r.get('workspace') or r['root']) / r['relative']) for r in copies.values()]
    if (rows(FileOperation).filter(state__in=('pending','conflict')).filter(
            Q(job=job) | Q(details__track=str(track.pk)) | Q(source__in=paths)
            | Q(destination__in=paths) | Q(details__staged__in=paths)).exists()
            or MaintenanceEvent.objects.filter(kind__in=('operation_recovery','recovery_cleanup'),
                                               state__in=('queued','running')).exists()):
        raise Unavailable('Finish outstanding file operations and recovery work before changing a stage.')
    if rows(Review).filter(job=job, state='pending').exists():
        raise Unavailable('Resolve the pending review before changing stages.')

    assets = {str(a.pk):a for a in rows(AudioAsset).filter(
        pk__in=[result['asset_id'], *(r['asset'] for r in copies.values())]).order_by('pk')}
    original = assets[result['asset_id']]
    processing.quality_binding(job, original, track)
    staff = result.get('staff_placement')
    if staff and staff != processing.approved_placement(original, track, staff['decision']):
        raise Unavailable('The approved placement changed. Inspect the original decision.')
    manual, automatic = result.get('manual_playback_only'), result.get('automatic_playback_only')
    if ((manual and not processing.playback_current(job, original, track, manual))
            or (automatic and (automatic.get('asset') != str(original.pk)
                or automatic.get('track') != str(track.pk) or not rows(Review).filter(
                    job=job, pk=automatic.get('review'), state='approved').exists()))):
        raise Unavailable('The playback decision changed. Inspect the quality review.')
    lossless = upgrades.eligible_lossless(original) and not (manual or automatic)
    if not (lossless or upgrades.lossy(original) or manual or automatic) or ('pre-share' in copies and not lossless):
        raise Unavailable('The current audio quality no longer supports the staged destinations.')

    # A completed operation may have committed before the job saved its
    # retained IDs. Also protect verified copies reused without a new move.
    done = list(rows(FileOperation).filter(job=job, state='done', details__role__in=ROLES).order_by('created_at','pk'))
    retained = set(result.get('retained', []))
    preserved = Q(role__in={o.details['role'] for o in done}) | Q(pk__in=retained)
    for role, record in copies.items():
        preserved |= Q(role=role, asset_id=record['asset'])
    locations = list(rows(Location).filter(track=track, present=True, role__in=ROLES).filter(
        preserved).select_related('asset').order_by('pk')[:3])
    installed = {loc.role:loc for loc in locations}
    if (len(locations) != len(installed)
            or any(not loc.asset_id or str(retention.role_root(config,loc.role)) != loc.root for loc in locations)):
        raise Unavailable('Permanent copies changed or have competing locations. Inspect Audio Locations.')
    current = _current_receipts(rows, done, installed, original, track, copies, config)
    former = retained.difference(str(loc.pk) for loc in locations)
    if former:
        previous = {(o.resource_key,o.details['asset']) for o in done if o != current[o.details['role']]}
        for loc in rows(Location).filter(pk__in=former, track=track, present=False, role__in=current):
            if (loc.path_key,str(loc.asset_id)) in previous:
                former.discard(str(loc.pk))
        if former:
            raise Unavailable('A retained copy cannot be tied to the current installation. Inspect Audio Locations.')

    journals = {}
    for role, record in copies.items():
        output = assets[record['asset']]
        expected = {'job':str(pk), 'track':str(track.pk), 'role':role, 'source_asset':str(original.pk),
                    'sha256':output.sha256, 'root':str(retention.role_root(config,role))}
        entry = result['metadata_role_results'][role]
        if (any(record.get(k) != v for k,v in expected.items())
                or ('placement' in record and record['placement'] != {k:v for k,v in placement.items() if k!='track'})
                or ('screening_revision' in record and record['screening_revision'] != metadata.screening_revision(original))
                or entry.get('status') != 'verified_tag_only_copy' or not record.get('tag_signature')
                or record['tag_signature'] != entry.get('signature') or original.pk == output.pk
                or not metadata.same_screening(original, output)
                or not rows(MetadataCopy).filter(source=original, output=output, track=track,
                                                tag_signature=record['tag_signature']).exists()):
            raise Unavailable('The stage, placement, audio eligibility or tag-only proof changed. Keep the copy.')
        if role not in installed:
            journals[role] = rows(MaintenanceEvent).get(
                pk=record['journal'], kind='metadata_stage', state__in=('recorded','cleaned'), details=record)
            # Partial retention can already have released an identical
            # sibling stage after proving the installed copy in the other role.
            if journals[role].state == 'cleaned' and not any(loc.asset_id == output.pk for loc in locations):
                raise Unavailable('A released stage lacks a matching installed copy. Inspect Audio Locations.')
    if not journals:
        raise Unavailable('All stages already have permanent copies. Use Audio Locations for managed updates.')
    revision = digest([job.pk,job.state,job.step,job.updated_at,job.attempts,job.location_id,
        job.generation,job.signature,result,placement,track.title,track.edition.title,track.edition.date,
        config, [metadata_policy.for_output(role) for role in ROLES],
        [(key, metadata.screening_revision(asset)) for key,asset in assets.items()],
        [(o.pk,o.resource_key,o.expected_sha256,o.details,o.destination,o.updated_at) for o in done],
        [(role, op.pk) for role, op in sorted(current.items())],
        [(loc.pk,reviews.source_record(loc),loc.asset.sha256) for loc in locations],
        [(role,j.state,j.updated_at) for role,j in sorted(journals.items())]])
    return SimpleNamespace(job=job, track=track, original=original, installed=installed,
                           journals=journals, revision=revision)


def observe_files(plan, config, selected):
    """Only the original asset can replace a role's planning input."""
    files = {}
    def observe(path, expected, location=None):
        audit = reviews._SourceAudit(config)
        if not audit.verify(path, expected):
            raise ValueError('Digest mismatch')
        if location and not observation_matches(path.lstat(),location.signature,location.portable_signature):
            raise ValueError('File changed')
        files[path] = audit.stamp

    def source(path, expected, loc):
        if (not isinstance(loc, Location) or not loc.present or loc.asset_id != plan.original.pk
                or expected != plan.original.sha256 or loc.role not in ('raw','hold',*ROLES)
                or (loc.role != 'hold' and loc.track_id != plan.track.pk)
                or (loc.role == 'raw' and excluded_path(loc.relative_path,
                            exclusion_patterns(config['DISCOVERY_EXCLUDE_GLOBS'])))):
            return None
        observe(path, expected, loc)
        return loc

    original = processing.source_for(plan.job, config, require_digest=True, observe=source)
    connection.close()
    for role in selected:
        journal = plan.journals[role]
        if journal.state == 'recorded':
            from .cleanup import metadata_entry, confirm_metadata
            path = metadata.stage_path(config, journal.details)
            with retention.open_directory(path.parent) as parent:
                info = metadata_entry(parent, path, journal.details)
                if info is None:
                    raise ValueError('Original stage missing')
                observe(path, journal.details['sha256'])
                confirm_metadata(parent, path, journal.details, info)
    for loc in plan.installed.values():
        observe(checked_path(loc,config), loc.asset.sha256, loc)
    return original, files


def supersede(plan, selected, actor):
    job = plan.job
    result = dict(job.result)
    copies = dict(result['metadata_copies'])
    entries = dict(result['metadata_role_results'])
    evidence = Evidence.objects.create(job=job, kind='metadata_stage_superseded', payload={
        'actor':actor, 'attempt':job.attempts, 'placement':processing.placement(plan.track),
        'roles':{role:{'copy':copies[role], 'report':entries[role]} for role in selected},
        'previous_error':result.get('metadata_error'), 'cleanup_eligible':result.get('cleanup_eligible')})
    for role in selected:
        journal = plan.journals[role]
        if journal.state == 'recorded':
            journal.state = 'abandoned'
        journal.details = {**journal.details, 'superseded_evidence':evidence.pk}
        journal.save(update_fields=['state','details','updated_at'])
        del copies[role], entries[role]
    result.update(metadata_copies=copies, metadata_role_results=entries, cleanup_eligible=False)
    if copies:
        result['metadata_copy'] = next(iter(copies.values()))
    else:
        result.pop('metadata_copy', None)
    result['metadata_status'] = 'Fresh metadata plan requested'
    remaining_errors = [entry['error'] for entry in entries.values() if entry.get('error')]
    if remaining_errors:
        result['metadata_error'] = ' '.join(dict.fromkeys(remaining_errors))
    else:
        result.pop('metadata_error', None)
    job.result = result
    job.save(update_fields=['result','updated_at'])
    if not queue.current_jobs().filter(pk=job.pk).exists():
        raise Unavailable('Restore the original source before setting aside its last stage.')
    Event.objects.create(job=job, kind='metadata_stage_superseded',
        message='Set aside staged metadata for ' + ', '.join(selected) + '. Files kept for verified cleanup.',
        data={'actor':actor,'evidence':evidence.pk,'roles':selected})


@login_required
@never_cache
@require_http_methods(['GET','POST'])
def review(request, pk):
    if not request.user.is_staff:
        return HttpResponseForbidden()
    back = reverse('job',args=[pk])
    salt = f'raw.stage.{pk}.{request.user.pk}.{request.session.session_key}'
    try:
        if restore_dispatch.blocked():
            raise Unavailable('Finish database recovery and inventory before reviewing stages.')
        config = effective()
        plan = selection(pk, config)
        if request.method == 'GET':
            return render(request,'native/stage_reset.html',{'section':'queue','plan':plan,'back':back,
                'ticket':signing.dumps(plan.revision,salt=salt)})
        selected = request.POST.getlist('role')
        tickets = request.POST.getlist('ticket')
        if (not selected or len(selected)!=len(set(selected)) or set(selected).difference(plan.journals)
                or len(tickets)!=1 or signing.loads(tickets[0],salt=salt,max_age=900)!=plan.revision):
            raise Unavailable('Reopen the stage review and select the uninstalled copies to set aside.')
        with retention.resource_lock('native-edition:'+str(plan.track.edition_id)), \
                retention.resource_lock('native-track:'+str(plan.track.pk)):
            original, files = observe_files(plan, config, selected)
            with transaction.atomic():
                control = Control.objects.select_for_update().get(pk=1)
                if control.review_sweeping or not reviews.staff_current(request.user,config):
                    raise Unavailable('Access, settings or recovery status changed. Check the job again.')
                current = selection(pk, config, lock=True)
                source = Location.objects.select_for_update().get(pk=original.pk)
                if (current.revision != signing.loads(tickets[0],salt=salt,max_age=900)
                        or reviews.source_record(source) != reviews.source_record(original)
                        or (source.role=='hold' and not Review.objects.select_for_update().filter(
                            job=current.job,held_location=source,state__in=('approved','preparing','retrying')).exists())):
                    raise Unavailable('The job or source changed. Check the current copies before continuing.')
                for path, stamp in files.items():
                    with retention.open_directory(path.parent) as parent:
                        info = retention.entry_info(parent,path.name)
                        if not info or not stat.S_ISREG(info.st_mode) or reviews.file_stamp(info)!=stamp:
                            raise Unavailable('A verified file changed. Check the original and staged copies.')
                supersede(current, selected, request.user.pk)
    except Unavailable as exc:
        return problem(request, str(exc), back=back)
    except (signing.BadSignature, ObjectDoesNotExist, OSError, ValueError, TypeError, AttributeError,
            KeyError, RuntimeError, ValidationError):
        return problem(request,'The stage review expired or a recorded copy could not be verified. '
                       'Check the source, file operations and stage history. No stage was set aside.',back=back)
    from .views import job_action_redirect
    return job_action_redirect(request,pk,'Staged copies set aside',
        'Use Retry job to prepare fresh metadata. The original, existing installations and old staged files were kept.')
