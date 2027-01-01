"""Two-step, session-bound action approval; never authorize from a typed phrase."""
import hashlib
import json
from django.core import signing
from django.http import HttpResponseForbidden
from django.template.response import TemplateResponse
from django.shortcuts import render
from django.urls import reverse
from django.utils.cache import add_never_cache_headers

ACTIONS = {
    'acknowledge-destination': ('ACKNOWLEDGE', 'Acknowledge destination',
        'Record a staff review for this attempt and path. Remove this entry from unresolved history without marking it verified.'),
    'cancel-operation': ('CANCEL', 'Cancel file intent', 'Release only an unused or safely rolled-back intent. Installed or conflicting bytes remain protected.'),
    'cancel-job': ('CANCEL JOB', 'Cancel job', 'Cancel this inactive job so it will no longer run.'),
    'defer-adoption': ('DEFER', 'Defer adoption', 'Leave this existing file untouched and unresolved so processing can continue.'),
    'update-metadata': ('UPDATE', 'Queue metadata update', 'Apply catalog metadata only to eligible manager-installed copies. Previous bytes remain available for recovery.'),
    'update-album-metadata': ('UPDATE ALBUM', 'Queue album metadata update', 'Apply catalog metadata to eligible managed album audio; adopted files stay read-only.'),
    'catalog-merge': ('MERGE', 'Merge identities', 'Consolidate into the chosen canonical identity, retaining placements, history and media paths.'),
    'account-access': ('CHANGE ACCESS', 'Change account access', 'Change whether the selected account can sign in.'),
    'metadata-request-new': ('START REQUEST', 'Queue metadata request', 'Dispatch the selected scope and mode through the persistent queue.'),
    'metadata-request-scope': ('START REQUEST', 'Queue metadata request', 'Dispatch the selected scope and mode through the persistent queue.'),
    'metadata-request-stop': ('STOP REQUEST', 'Stop dispatch', 'Stop dispatching additional jobs for this request.'),
    'clean-hold': ('REMOVE', 'Release resolved review hold', 'Release only a verified redundant hold; unsafe bytes remain protected.'),
    'clean-recovery': ('REMOVE', 'Release recovery copy', 'Remove only a verified redundant managed copy after the existing safety checks.'),
}

# Presentation only. The action, signed payload and final checks stay independent.
PROTECTIONS = {
    'ACKNOWLEDGE': 'The execution result, files and ownership remain unchanged. No job will be queued.',
    'CANCEL': 'Installed files and conflicting destinations remain protected.',
    'WITHDRAW': 'The conflicting catalog entry stays unchanged. Both album versions are preserved.',
    'ADOPT': 'No media will be written, moved or deleted. Adoption grants no permission to replace files or release recovery copies.',
    'CANCEL JOB': 'Media, staged files and job history stay intact.',
    'DEFER': 'The existing file stays in place. Its identity remains unresolved.',
    'UPDATE': 'Adopted files stay read-only. Previous managed bytes remain available for recovery.',
    'UPDATE ALBUM': 'Adopted files stay read-only.',
    'MERGE': 'Audio paths and recorded history are preserved.',
    'CHANGE ACCESS': 'Existing records and decision history stay in place.',
    'START REQUEST': 'Existing write restrictions and source eligibility checks still apply.',
    'STOP REQUEST': 'Submitted jobs remain in the queue. Completed changes remain in effect.',
    'REMOVE': 'Unsafe or changed files remain protected.',
    'PROFILE': 'Existing publications stay in place. Processing pause settings still apply.',
    'RESTORE': 'Audio and artwork stay on disk. Processing stays paused after replacement.',
    'COPY PROFILE': 'The previous directory stays read-only. Existing files will not be moved or claimed.',
    'RELOCATE': 'Pre-share, Jellyfin and adopted media stay in place.',
    'SAVE METADATA': 'Existing media files stay unchanged by this catalog decision.',
    'CLOSE': 'Files stay in place.',
    'RECOVER': 'Unknown or conflicting covers remain protected.',
}


def action_for(request):
    name = request.resolver_match.url_name
    if name == 'change-profile':
        # Always require confirmation, even for malformed or direct POSTs.
        return ('PROFILE', 'Change publication profile', '')
    if name not in ACTIONS and name not in ('backup-restore', 'publish-album', 'metadata-facts', 'artwork-review'):
        return None
    action = request.POST.get('action')
    if name == 'cancel-operation' and action == 'adopt':
        return ('ADOPT', 'Adopt verified tracks as read-only',
                'Register the verified tracks in place and close this file operation. The job stays blocked. '
                'A separate staff retry is needed to evaluate whether the existing album satisfies this profile.')
    if name == 'cancel-operation' and action == 'withdraw':
        return ('WITHDRAW', 'Roll back unregistered album',
                'Move the verified album back to its recorded staging folder and cancel this installation. '
                'Restore the verified previous album if one was archived. The new version will no longer be visible in share.')
    if name == 'backup-restore' and action != 'review':
        return ('RESTORE', 'Replace database', 'Replace the current database with the reviewed signed backup after the safety backup and validation. Processing stays paused.')
    if name == 'publish-album' and 'external_copy_ticket' in request.POST:
        return ('COPY PROFILE', 'Queue independent share copy',
                'Create a new managed copy of this profile from eligible permanent sources. '
                'The worker will recheck the new path and stop if it is occupied or uncertain.')
    if name == 'publish-album' and request.POST.get('relocate') == '1':
        return ('RELOCATE', 'Queue share relocation', 'Move only verified managed share albums to approved new destinations; keep recovery copies. Pre-share, Jellyfin and adopted media do not move.')
    if name == 'metadata-facts' and action != 'credits_preview':
        return ('SAVE METADATA', 'Save catalog decision', 'Change the selected catalog evidence or manual value. Existing redistribution rights and stale-selection checks remain.')
    if name == 'artwork-review' and action in ('close', 'recover'):
        return ('CLOSE', 'Close cover attempt', 'Close the cover attempt without claiming the file.') if action == 'close' else ('RECOVER', 'Finish cover installation', 'Recover only verified staged artwork; an unknown or conflicting cover is protected.')
    return ACTIONS.get(name)

def payload(request):
    return [(key, values) for key, values in sorted(request.POST.lists())
            if key not in ('csrfmiddlewaretoken', '_approval', 'confirm')]

def signature(request, action, fields):
    digest = hashlib.sha256(json.dumps(fields, ensure_ascii=False, separators=(',', ':')).encode()).hexdigest()
    return [str(request.user.pk), request.session.session_key, request.get_full_path(), action, digest]

def status_url(request):
    """A safe GET destination, independent of submitted action fields."""
    route = request.resolver_match.url_name
    kwargs = request.resolver_match.kwargs
    if route == 'acknowledge-destination':
        return reverse('job', args=[kwargs['pk']]) + '#job-results'
    if route in ('cancel-job', 'defer-adoption'):
        from .queue_browse import detail_return_url
        return detail_return_url(kwargs['pk'], request.POST.get('queue_return') or request.POST.get('detail_return', ''))
    if route in ('publish-album', 'update-album-metadata', 'artwork-review'):
        return reverse('album', args=[kwargs['pk']])
    if route == 'metadata-request-stop':
        return reverse('metadata-request', args=[kwargs['pk']])
    if route == 'catalog-merge':
        return reverse('artists' if kwargs['kind'] == 'artist' else 'album-groups')
    if route == 'metadata-facts':
        return reverse(route, kwargs=kwargs)
    if route in ('clean-hold', 'clean-recovery', 'cancel-operation'):
        return reverse('system') + ('?tab=recovery' if route == 'cancel-operation' else '?tab=cleanup')
    return reverse({'backup-restore': 'database', 'change-profile': 'profiles',
                    'account-access': 'accounts', 'update-metadata': 'catalog',
                    'metadata-request-new': 'metadata-requests',
                    'metadata-request-scope': 'metadata-requests'}.get(route, 'dashboard'))


def problem(request, reason, *, status=409, back=None, uncertain=False):
    # Defer template work until the view has left its transaction.
    response = TemplateResponse(request, 'native/confirmation_problem.html', {
        'reason': reason, 'back': back or status_url(request), 'uncertain': uncertain,
    }, status=status)
    add_never_cache_headers(response)
    return response


class ConfirmationMiddleware:
    """Runs after CSRF and authentication; the original view owns every mutation gate."""
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        return self.get_response(request)

    def process_view(self, request, view, args, kwargs):
        if request.method != 'POST':
            return None
        action = action_for(request)
        if action is None:
            return None
        if not request.user.is_authenticated or not request.user.is_staff:
            return HttpResponseForbidden()
        if request.FILES:
            return problem(request, 'This confirmation does not accept uploaded files.', status=400)
        code, title, effect = action
        if code == 'PROFILE':
            from .album_views import profile_label
            from .conversion import PROFILES
            name = kwargs['name']
            if (name not in PROFILES or request.POST.getlist('enabled') not in (['true'], ['false'])
                    or len(request.POST.getlist('revision')) != 1 or not request.POST.get('revision')):
                return problem(request, 'Reload Publication profiles and choose a valid action.', status=400)
            if request.POST['enabled'] == 'true':
                title = 'Enable ' + profile_label(name)
                effect = ('This marks editions throughout your library for re-evaluation. Only complete, '
                          'eligible editions can publish. Existing scheduling and pause settings still apply.')
            else:
                title = 'Disable ' + profile_label(name)
                effect = ('Future automatic publication will skip this profile. Existing albums and history '
                          'stay in place. This does not cancel work already underway.')
        fields = payload(request)
        if code == 'CHANGE ACCESS' and [key for key, values in fields] != ['action', 'revision']:
            return problem(request, 'Reload Accounts and review the sign-in change again.', status=400)
        state = signature(request, code, fields)
        token = request.POST.get('_approval')
        if token:
            try:
                approved = signing.loads(token, salt='native.action.approval', max_age=900)
            except signing.SignatureExpired:
                return problem(request, 'This confirmation expired. Check the current record and review the action again.', status=400)
            except signing.BadSignature:
                return problem(request, 'Confirmation expired or invalid. Review the action again.', status=400)
            if code == 'UPDATE':
                if not isinstance(approved, list) or len(approved) != len(state) + 1:
                    return problem(request, 'Reopen the catalog and review the current selection.')
                request.confirmed_revision = approved.pop()
            if approved != state:
                return problem(request, 'The confirmation does not match this action. Review again.', status=400)
            request.confirmed_action = code
            return None
        # Only expose explicit non-secret choices; full original payload is bound by the signature.
        visible = [(key.replace('_', ' ').title(), ', '.join(values)) for key, values in fields
                   if key in ('action', 'target', 'field', 'fact', 'mode', 'scope', 'restart', 'refresh_share', 'restart_failed', 'authorized')]
        cancel_url = reverse({'backup-restore':'database','account-access':'accounts',
                                 'cancel-operation':'system','clean-hold':'system','clean-recovery':'system'}.get(request.resolver_match.url_name, 'dashboard'))
        display_subject = request.path
        route = request.resolver_match.url_name
        if route in ('cancel-job', 'defer-adoption'):
            display_subject = f"Job {kwargs['pk']}"
        elif route in ('publish-album', 'update-album-metadata', 'artwork-review'):
            display_subject = f"Edition {kwargs['pk']}"
            cancel_url = reverse('album', args=[kwargs['pk']])
        elif route == 'update-metadata':
            from . import metadata_update
            from .models import Location
            try:
                revision, details = metadata_update.preview(kwargs['pk'], request.POST.get('observation'))
            except (Location.DoesNotExist, ValueError):
                return problem(request, 'The selection changed or is unavailable. Reopen Audio Catalog after inventory finishes.')
            state.append(revision)
            visible.extend(details)
            display_subject = f"File location {kwargs['pk']}"
            cancel_url = reverse('file-detail', args=[kwargs['pk']])
        elif route == 'metadata-request-stop':
            display_subject = f"Metadata request {kwargs['pk']}"
        elif route == 'cancel-operation':
            from .operation_recovery import reviewed_operation
            try:
                op = reviewed_operation(request, kwargs['pk'])
            except ValueError as exc:
                return problem(request, str(exc))
            display_subject = op.destination
            visible = [('File operation', str(op.pk)), ('State', op.state),
                       ('Job', f'{op.job_id} · {op.job.kind} · {op.job.state}'),
                       ('Expected SHA-256', op.expected_sha256)]
            if op.details.get('old_directory'):
                visible.append(('Previous directory', op.details['old_directory']))
            cancel_url = reverse('system') + '?tab=recovery'
        elif route in ('clean-hold', 'clean-recovery'):
            display_subject = 'Recovery item ' + str(kwargs.get('pk') or kwargs.get('identifier'))
            cancel_url = reverse('system') + '?tab=cleanup#recovery-cleanup'
        if code == 'SAVE METADATA' and request.resolver_match.url_name == 'metadata-facts':
            from .fact_views import confirmation
            cancel_url = request.get_full_path()
            try:
                display_subject, visible = confirmation(request, **kwargs)
            except ValueError as error:
                response = render(request, 'native/action_confirm.html', {
                    'title': 'Review your entry', 'entry_error': str(error), 'cancel_url': cancel_url,
                })
                add_never_cache_headers(response)
                return response
            effect = ('This changes one catalog field. Existing files stay unchanged. '
                      'Output still requires applicable rights, format support and a separate Apply request for existing copies.')
        if code == 'CHANGE ACCESS':
            from . import accounts
            account = accounts.access_rows().filter(pk=kwargs['pk']).first()
            error = accounts.check_change(request, request.user, account)
            if error is not None:
                return error
            display_subject = account.username
            title = ('Disable' if account.is_active else 'Enable') + ' sign-in for ' + account.username
            effect = ('This account will be unable to sign in.' if account.is_active else
                      'This account will be able to sign in again.') + ' Its records and decision history stay in place.'
            visible = [('Role', accounts.ROLES[accounts.role(account)][0]),
                       ('Sign-in access', 'Enabled → Disabled' if account.is_active else 'Disabled → Enabled')]
            cancel_url = accounts.accounts_url(request.GET)
        if code == 'RESTORE':
            display_subject = 'Backup ' + kwargs['identifier']
            visible = [('After restart', 'Sign in with restored credentials. Check inventory in Database and conflicts in System.')]
            effect = ('Replace accounts, passwords, settings, catalog, jobs and history with the reviewed backup. '
                      'Changes since that backup may be lost. A safety backup and validation precede replacement.')
        if code == 'ACKNOWLEDGE':
            from .models import Job
            from .views import review_destination
            from .logfiles import diagnostic
            from django.shortcuts import get_object_or_404
            job = get_object_or_404(Job, pk=kwargs['pk'], kind='publish')
            try:
                history, index = review_destination(request, job)
            except ValueError as exc:
                return problem(request, str(exc))
            entry = history[index]
            display_subject = f'Job {job.pk}'
            visible = [('Attempt', entry.get('attempt') or 'Unknown'), ('Profile', entry['profile']),
                       ('Destination', entry.get('path') or 'Unknown · original path was not recorded'),
                       ('Outcome', entry['outcome']), ('Reason', diagnostic(entry.get('message')) or 'No message recorded')]
            cancel_url = status_url(request)
        if code == 'COPY PROFILE':
            from .album_views import reviewed_copy
            try:
                preview = reviewed_copy(request, kwargs['pk'])
            except signing.BadSignature:
                return problem(request, 'This copy preview expired or is invalid. Review one profile again.')
            profile, change = next(iter(preview.items()))
            visible = [('Profile', profile), ('Leave untouched', change['old']), ('Create in', change['new'])]
            cancel_url += '?tab=publication#album-publication'
        if code == 'RELOCATE':
            # Show only paths from the signed preview. The view still recomputes
            # the complete manifest and naming policy under its own locks.
            try:
                preview = signing.loads(request.POST.get('relocation_ticket', ''),
                    salt=f"native.share-layout.{request.user.pk}.{request.session.session_key}.{kwargs['pk']}",
                    max_age=900)
            except signing.BadSignature:
                response = render(request, 'native/action_confirm.html', {
                    'title': 'Review share directories again',
                    'entry_error': 'The directory preview expired or is invalid. Reopen the album to check the current paths.',
                    'cancel_url': cancel_url, 'return_label': 'Return to album',
                }, status=409)
                add_never_cache_headers(response)
                return response
            visible = [(profile, f"{change['old']} → {change['new']}") for profile, change in preview.items()]
            effect = ('Queue relocation of verified managed share albums. Existing albums are retained as recovery copies. '
                      'Occupied or unverified destinations are refused.')
        if code == 'PROFILE':
            display_subject = profile_label(name)
            visible = []
            cancel_url = reverse('profiles')
        elif request.resolver_match.url_name in ('cancel-job','defer-adoption') and 'queue_return' in request.POST:
            from django.http import QueryDict
            from .queue_browse import filters, url_params
            query=QueryDict(request.POST.get('queue_return','').lstrip('?'))
            cancel_url=reverse('queue')+'?'+url_params(filters(query),query)
        elif request.resolver_match.url_name in ('cancel-job','defer-adoption'):
            from .queue_browse import detail_return_url
            cancel_url=detail_return_url(kwargs['pk'],request.POST.get('detail_return',''))
        elif request.resolver_match.url_name == 'catalog-merge' and kwargs.get('kind') == 'artist':
            from uuid import UUID
            from urllib.parse import urlencode
            from .artist_browse import directory_return
            from .models import Artist
            try:
                target_id = UUID(request.POST.get('target', ''))
            except ValueError:
                return problem(request, 'Invalid destination artist identifier.', status=400)
            if target_id == kwargs['pk']:
                return problem(request, 'Source and destination must differ.', status=400)
            rows = Artist.objects.filter(pk__in=(kwargs['pk'], target_id), merged_into__isnull=True).only('id', 'name').in_bulk()
            if len(rows) != 2:
                return problem(request, 'One of the canonical artists is no longer available. Select again.', status=400)
            source, target = rows[kwargs['pk']], rows[target_id]
            display_subject = f'{source.name} → {target.name}'
            title = 'Confirm artist identity merge'
            visible = [('Source (consolidated)', source.name or 'Unnamed artist'), ('Source internal ID', str(source.pk)),
                       ('Destination (retained)', target.name or 'Unnamed artist'), ('Destination internal ID', str(target.pk))]
            effect = ('Reassign source aliases, artist references and provider mappings to the destination, preserving '
                      'old identity history and established edition display credits. Affected editions become publication-dirty. '
                      'No audio files or tags are moved or edited. Processing must be paused and drained and pending '
                      'file operations, blocking maintenance and active metadata requests must be resolved; conflicting '
                      'manual values prevent the merge.')
            cancel_url = reverse('artist-merge', args=[source.pk]) + '?' + urlencode({
                'target': target.pk, 'back': directory_return(request.POST.get('back', ''))})
        elif request.resolver_match.url_name == 'catalog-merge' and kwargs.get('kind') == 'album':
            from uuid import UUID
            from .album_browse import safe_return, url
            from .models import Album
            try:
                target_id = UUID(request.POST.get('target', ''))
            except ValueError:
                return problem(request, 'Invalid destination album group identifier.', status=400)
            if target_id == kwargs['pk']:
                return problem(request, 'Source and destination must differ.', status=400)
            rows = Album.objects.filter(pk__in=(kwargs['pk'], target_id), merged_into__isnull=True).select_related('artist').in_bulk()
            if len(rows) != 2:
                return problem(request, 'One of the canonical groups is no longer available. Select again.', status=400)
            source, target = rows[kwargs['pk']], rows[target_id]
            display_subject = f'{source.title} → {target.title}'
            title = 'Confirm album group merge'
            visible = [('Source (consolidated)', source.title or 'Untitled group'),
                       ('Source artist', source.artist.name if source.artist else 'Unknown artist'),
                       ('Source group ID', str(source.pk)),
                       ('Destination (retained)', target.title or 'Untitled group'),
                       ('Destination artist', target.artist.name if target.artist else 'Unknown artist'),
                       ('Destination group ID', str(target.pk))]
            effect = ('Reassign source editions and group provider mappings to the destination. Editions, track placements, '
                      'audio paths and publication/review history remain distinct; affected editions become publication-dirty. '
                      'No files move or tags change. Processing must be paused and drained; resolve pending file operations, '
                      'blocking maintenance and active metadata requests. Conflicting manual values prevent the merge.')
            cancel_url = url('album-group-merge', [source.pk], target=target.pk,
                             group_back=safe_return(request.POST.get('group_back', ''), groups=True))
        elif request.resolver_match.url_name in ('metadata-request-new', 'metadata-request-scope'):
            from urllib.parse import urlencode
            from django.core.exceptions import ObjectDoesNotExist
            from . import metadata_requests
            from .metadata_request_views import MODES, SCOPES
            scope = kwargs.get('scope', 'library')
            mode = request.POST.get('mode', '')
            applies = mode in ('apply', 'enrich_apply')
            share = applies and request.POST.get('refresh_share') == '1'
            restart = applies and request.POST.get('restart_failed') == '1'
            try:
                subject = metadata_requests.subject(scope, kwargs.get('pk'))
                target = subject.name if scope == 'artist' else subject.title if subject else 'All current managed permanent tracks'
            except (ValueError, ObjectDoesNotExist):
                target = 'Selected subject unavailable; the request will be checked again'
            display_subject = target
            visible = [('Scope', SCOPES.get(scope, 'Unknown scope')),
                       ('Action', MODES.get(mode, 'Unknown action'))]
            if applies:
                effect = ('Apply metadata only to eligible manager-installed copies. Raw and adopted files stay untouched. '
                          'Current settings are used when jobs execute.')
                if mode == 'enrich_apply':
                    effect = 'Enrich each track first, then apply only after successful enrichment. ' + effect
                visible += [('Existing share refresh', 'Requested (may refresh the entire recorded album)' if share else 'Not requested'),
                            ('Restart failed groups', 'Requested where safe' if restart else 'Not requested')]
            elif mode == 'enrich':
                effect = 'Retrieve supplementary facts for accepted identities. No audio or artwork files are written.'
            cancel_url = request.path + '?' + urlencode({'mode': mode if mode in MODES else 'enrich',
                         'refresh_share': int(share), 'restart_failed': int(restart)})
        elif request.resolver_match.url_name == 'metadata-request-stop':
            from urllib.parse import urlencode
            from .metadata_request_views import history_return
            cancel_url = reverse('metadata-request', args=[kwargs['pk']])
            back = request.POST.get('back', '')
            if back:
                cancel_url += '?' + urlencode({'back': history_return(back)})
        if code == 'MERGE':
            from .catalog_views import merge_revision
            if kwargs.get('kind') not in ('artist','album'):
                return problem(request, 'Choose a valid identity type.')
            revision, counts = merge_revision(kwargs['kind'], source, target)
            if revision != request.POST.get('merge_revision'):
                return problem(request, 'The merge scope changed. Reopen the comparison and review both identities.')
            visible.extend(counts)
        response = render(request, 'native/action_confirm.html', {
            'title': title, 'effect': effect, 'fields': fields, 'choices': visible,
            'status_url': status_url(request), 'protection': PROTECTIONS.get(code), 'restore_review': code == 'RESTORE',
            'prior_preview': code in ('RESTORE', 'RELOCATE', 'COPY PROFILE', 'ACKNOWLEDGE', 'ADOPT'),
            'danger': code in ('WITHDRAW', 'REMOVE', 'RESTORE', 'MERGE', 'CHANGE ACCESS'),
            'full_review': code in ('MERGE', 'RESTORE', 'RELOCATE', 'COPY PROFILE', 'START REQUEST'),
            'action_label': 'Merge identities' if code == 'MERGE' else title,
            'destination': request.get_full_path(), 'subject': display_subject,
            'ticket': signing.dumps(state, salt='native.action.approval'),
            'cancel_url': cancel_url
        })
        add_never_cache_headers(response)
        return response
