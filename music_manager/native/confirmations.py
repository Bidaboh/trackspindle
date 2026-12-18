"""Two-step, session-bound action approval; never authorize from a typed phrase."""
import hashlib
import json
from django.core import signing
from django.http import HttpResponseForbidden, HttpResponseBadRequest
from django.shortcuts import render
from django.urls import reverse
from django.utils.cache import add_never_cache_headers

ACTIONS = {
    'cancel-operation': ('CANCEL', 'Cancel file intent', 'Release only an unused or safely rolled-back intent. Installed or conflicting bytes remain protected.'),
    'cancel-job': ('CANCEL JOB', 'Cancel job', 'Cancel an inactive job, preserving media, staged bytes and history.'),
    'defer-adoption': ('DEFER', 'Defer adoption', 'Leave this existing file untouched and unresolved so processing can continue.'),
    'update-metadata': ('UPDATE', 'Queue metadata update', 'Apply catalog metadata only to eligible manager-installed copies. Previous bytes remain available for recovery.'),
    'update-album-metadata': ('UPDATE ALBUM', 'Queue album metadata update', 'Apply catalog metadata to eligible managed album audio; adopted files stay read-only.'),
    'catalog-merge': ('MERGE', 'Merge identities', 'Consolidate into the chosen canonical identity, retaining placements, history and media paths.'),
    'account-access': ('CHANGE ACCESS', 'Change account access', 'Change whether the selected account can sign in.'),
    'metadata-request-new': ('START REQUEST', 'Queue metadata request', 'Dispatch the selected scope and mode through the persistent queue.'),
    'metadata-request-scope': ('START REQUEST', 'Queue metadata request', 'Dispatch the selected scope and mode through the persistent queue.'),
    'metadata-request-stop': ('STOP REQUEST', 'Stop dispatch', 'Stop further child dispatch. Already queued or running jobs remain.'),
    'clean-hold': ('REMOVE', 'Release resolved review hold', 'Release only a verified redundant hold; unsafe bytes remain protected.'),
    'clean-recovery': ('REMOVE', 'Release recovery copy', 'Remove only a verified redundant managed copy after the existing safety checks.'),
}

def action_for(request):
    name = request.resolver_match.url_name
    if name not in ACTIONS and name not in ('backup-restore', 'publish-album', 'metadata-facts', 'artwork-review'):
        return None
    action = request.POST.get('action')
    if name == 'backup-restore' and action != 'review':
        return ('RESTORE', 'Replace database', 'Replace the current database with the reviewed signed backup after the safety backup and validation. Processing stays paused.')
    if name == 'publish-album' and request.POST.get('relocate') == '1':
        return ('RELOCATE', 'Queue share relocation', 'Move only verified managed share albums to approved new destinations; keep recovery copies. Pre-share, Jellyfin and adopted media do not move.')
    if name == 'metadata-facts' and action != 'credits_preview':
        return ('SAVE METADATA', 'Save catalog decision', 'Change the selected catalog evidence or manual value. Existing redistribution rights and stale-selection checks remain.')
    if name == 'artwork-review' and action in ('close', 'recover'):
        return ('CLOSE', 'Close cover attempt', 'Close the attempt without claiming or removing files.') if action == 'close' else ('RECOVER', 'Finish cover installation', 'Recover only verified staged artwork; an unknown or conflicting cover is protected.')
    return ACTIONS.get(name)

def payload(request):
    return [(key, values) for key, values in sorted(request.POST.lists())
            if key not in ('csrfmiddlewaretoken', '_approval', 'confirm')]

def signature(request, action, fields):
    digest = hashlib.sha256(json.dumps(fields, ensure_ascii=False, separators=(',', ':')).encode()).hexdigest()
    return [str(request.user.pk), request.session.session_key, request.get_full_path(), action, digest]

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
            return HttpResponseBadRequest('This confirmation does not accept uploaded files.')
        code, title, effect = action
        fields = payload(request)
        state = signature(request, code, fields)
        token = request.POST.get('_approval')
        if token:
            try:
                approved = signing.loads(token, salt='native.action.approval', max_age=900)
            except signing.BadSignature:
                return HttpResponseBadRequest('Confirmation expired or invalid. Review the action again.')
            if approved != state:
                return HttpResponseBadRequest('The confirmation does not match this action. Review again.')
            request.confirmed_action = code
            return None
        # Only expose explicit non-secret choices; full original payload is bound by the signature.
        visible = [(key.replace('_', ' ').title(), ', '.join(values)) for key, values in fields
                   if key in ('action', 'target', 'field', 'fact', 'mode', 'scope', 'restart', 'refresh_share', 'restart_failed', 'authorized')]
        response = render(request, 'native/action_confirm.html', {
            'title': title, 'effect': effect, 'fields': fields, 'choices': visible,
            'destination': request.get_full_path(), 'subject': request.path,
            'ticket': signing.dumps(state, salt='native.action.approval'),
            'cancel_url': reverse({'backup-restore':'database','account-access':'accounts',
                                 'cancel-operation':'system','clean-hold':'system','clean-recovery':'system'}.get(request.resolver_match.url_name, 'dashboard'))
        })
        add_never_cache_headers(response)
        return response
