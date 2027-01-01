"""Staff-requested, read-only snapshot of one outstanding publication."""
import os
import stat
from pathlib import Path

from django.contrib.auth.decorators import login_required
from django.db import connections
from django.db.models import Q
from django.http import HttpResponseForbidden
from django.shortcuts import get_object_or_404, render
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_POST

from . import conversion, publication, retention
from .configuration import effective
from .logfiles import diagnostic
from .models import FileOperation, MaintenanceEvent, Profile, Publication


def observe(path, manifests):
    """Absence, unreadable paths and empty reservations have different meanings."""
    try:
        before = path.lstat()
    except FileNotFoundError:
        return 'Absent'
    except OSError:
        return 'Cannot inspect path'
    if not stat.S_ISDIR(before.st_mode):
        return 'Unexpected file or symbolic link'
    try:
        if not any(path.iterdir()):
            return 'Empty directory. Ownership unknown.'
        matches = [name for name, manifest in manifests if publication.check_directory(path, manifest)]
        after = path.lstat()
        if not os.path.samestat(before, after) or before.st_mtime_ns != after.st_mtime_ns:
            return 'Directory changed during inspection'
        return 'Matches ' + ' and '.join(matches) if matches else 'Contents differ from the recorded manifest'
    except (ValueError, OSError):
        return 'Could not verify contents'


def inspect_withdrawal(op, config, warnings):
    from . import review_withdrawal
    record = Publication.objects.filter(edition=op.job.edition, profile_id=op.details['profile']).first()
    if record is None:
        raise ValueError
    root, source, archive = review_withdrawal.paths(op.job, op, record, config)
    manifest = op.details['old_manifest']
    if publication.present(source):
        if issue := publication.ownership_issue(record, root, source, manifest, verify_legacy_bytes=False):
            warnings.append(issue)
    elif not op.details.get('archive_evidence'):
        warnings.append('The original album is missing without a recorded move. Preserve the open operation.')
    if publication.present(archive) and publication.present(source):
        warnings.append('Both locations are occupied. Preserve both copies and check the operation history.')
    connections.close_all()
    rows = [(label, path, observe(path, [('published album', manifest)]))
            for label, path in [('Share album', source), ('Recovery copy', archive)]]
    if not FileOperation.objects.filter(pk=op.pk, state=op.state, updated_at=op.updated_at,
            job__state=op.job.state, job__attempts=op.job.attempts).exists():
        warnings.append('The withdrawal changed during inspection. Refresh System and inspect it again.')
    return rows


def inspect_operation(op, config, warnings):
    if op.details.get('kind') == 'review_withdrawal':
        return inspect_withdrawal(op, config, warnings)
    d = op.details
    root = retention.role_root(config, 'share')
    profile, manifest = d['profile'], d['manifest']
    if (profile not in conversion.PROFILES or d['edition'] != str(op.job.edition_id)
            or not manifest or publication.manifest_hash(manifest) != op.expected_sha256):
        raise ValueError
    dest = publication.recorded_directory(root, op.destination, profile)
    old = publication.recorded_directory(root, d.get('old_directory', op.destination), profile)
    stage = Path(d['stage'])
    if (stage.parent != dest.parent or not stage.name.startswith('.mm-publish-' + str(op.job_id) + '-')
            or op.source != str(stage) or stage.resolve(strict=False) != stage):
        raise ValueError
    if op.resource_key != publication.publication_resource_key(root, dest) and not publication.legacy_measurement_key(op, manifest):
        raise ValueError
    previous = d.get('old_manifest')
    targets = [('Prepared album', stage, [('new album', manifest)])]
    final = [('new album', manifest)]
    targets.append(('Destination', dest, final))
    if old != dest and not (previous and d.get('relocation_approved')):
        raise ValueError
    if previous:
        archive = old.parent / ('.mm-previous-' + str(op.pk))
        if d.get('archive') != str(archive) or archive.is_symlink():
            raise ValueError
        if old == dest:
            final.append(('previous album', previous))
        else:
            targets.append(('Previous location', old, [('previous album', previous)]))
        targets.append(('Archive', archive, [('previous album', previous)]))

    if not Profile.objects.filter(pk=profile, enabled=True).exists():
        warnings.append('This profile is disabled or unavailable.')
    if op.job.edition.local_state == 'draft':
        warnings.append('The tracklist is unconfirmed.')
    tracks, selected, missing, conflicts, _ = publication.source_map(op.job.edition, config, preview=True)
    expected = {item['track']: item['source_asset'] for item in manifest if item.get('track')}
    current = {str(key): str(loc.asset_id) for key, loc in selected.items()}
    if missing or conflicts or not tracks or current != expected:
        warnings.append('Current placements or selected eligible sources are missing, conflicting or changed.')
    if publication.publication_path_intents(root, dest, old).exclude(pk=op.pk).exists():
        warnings.append('Another unresolved operation references a publication path.')
    if any(not publication.catalog_destination_free(root, path, op.job.edition) for path in {dest, old}):
        warnings.append('An album directory has a competing or unresolved catalog location.')
    try:
        publication.check_registration(root, dest, manifest)
    except publication.RegistrationConflict:
        warnings.append('A share path is recorded for another track. Preserve that history and resolve the naming conflict before republishing.')
        op.mapping_conflict=True
    except ValueError:
        warnings.append('At least one destination cannot be registered against the recorded track mapping.')
    from .naming import require_discoverable
    try:
        for item in manifest:
            if item.get('track'):
                require_discoverable(str((dest/item['name']).relative_to(root)),config)
    except ValueError:
        warnings.append('A destination is unsafe or excluded by discovery. Resolve that conflict before a first move.')
    if not MaintenanceEvent.objects.filter(kind='publication_stage', state='recorded',
            details__job=str(op.job_id), details__stage=str(stage), details__manifest=manifest).exists():
        warnings.append('No matching recorded staging journal was found.')
    journal_ok = True
    try:
        publication.album_journal(op, root, stage, dest, old)
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        journal_ok = False
        warnings.append('The move history or destination ownership is incomplete. Preserve every copy and the open operation.')
    if d.get('install_phase') == 'verified_no_change':
        warnings.append('The existing album was kept in place. This operation did not create an archive.')
    elif not d.get('install_evidence'):
        warnings.append('No installation move recorded. Matching files alone cannot prove ownership.')
    connections.close_all()
    rows = [(label, path, observe(path, choices)) for label, path, choices in targets]
    if not FileOperation.objects.filter(pk=op.pk, state=op.state, updated_at=op.updated_at,
            job__state=op.job.state, job__attempts=op.job.attempts).exists():
        warnings.append('The operation or job changed during inspection. Discard this snapshot and refresh System.')
    elif journal_ok and d.get('install_evidence') and (d.get('withdraw_evidence') or (getattr(op,'mapping_conflict',False)
            and rows[0][2]=='Absent' and rows[1][2]=='Matches new album')):
        op.rollback_revision=op.updated_at.isoformat()
    return rows


@login_required
@never_cache
@require_POST
def inspect(request, pk):
    if not request.user.is_staff:
        return HttpResponseForbidden()
    op = get_object_or_404(FileOperation.objects.select_related('job__edition').filter(
        Q(details__has_key='manifest') | Q(details__kind='review_withdrawal')), pk=pk,
        state__in=['pending', 'conflict'], job__kind='publish', job__edition__isnull=False)
    warnings, rows = [], []
    if op.job.state == 'running':
        warnings.append('This job is still running. Wait for it to finish before inspecting its files.')
    else:
        try:
            config = effective()
            rows = inspect_operation(op, config, warnings)
        except (ValueError, OSError, RuntimeError, KeyError, TypeError, AttributeError):
            warnings.append('The recorded operation, configured paths or catalog could not be verified. Leave all files in place.')
    if getattr(op,'rollback_revision',None):
        from .operation_recovery import intent_revision
        op.intent_revision=intent_revision(op,request.user.pk,withdraw=True)
    elif rows and not warnings and op.details.get('install_phase') == 'install_reserved':
        from . import album_adoption
        from .operation_recovery import intent_revision
        try:
            token = album_adoption.preview(op, config, request.user.pk)
            op.adoption_intent = intent_revision(op, request.user.pk, adopt=True, adoption=token)
            op.adoption = token
        except ValueError as exc:
            warnings.append('Read-only adoption unavailable. ' + (diagnostic(exc) or 'Inspect the operation again.'))
        except (OSError, RuntimeError, KeyError, TypeError, AttributeError):
            warnings.append('The original record or current files could not be verified for read-only adoption.')
    return render(request, 'native/publication_inspection.html', dict(
        section='system', op=op, rows=rows, warnings=warnings, observed_at=timezone.now()))
