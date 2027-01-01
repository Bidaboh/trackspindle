"""Local accounts. Initial ownership is handled separately in first_setup."""
import hashlib
import json
from copy import copy
from urllib.parse import urlencode

from django.contrib.auth import get_user_model, update_session_auth_hash
from django.contrib.auth.decorators import login_required
from django.contrib.auth.forms import UserCreationForm
from django.contrib.auth.views import LoginView, LogoutView, PasswordChangeView
from django.db import DatabaseError, IntegrityError, transaction
from django.db.models import Count, Q
from django.db.models.expressions import RawSQL
from django.http import HttpResponse, HttpResponseForbidden
from django.shortcuts import redirect, render
from django.urls import reverse, reverse_lazy
from django.utils.decorators import method_decorator
from django.views.decorators.cache import never_cache
from django.views.decorators.debug import sensitive_post_parameters
from django.views.decorators.http import require_POST

from .library_browse import library_page, page_size
from .models import Control, Event, MaintenanceEvent

ROLES = {
    'viewer': ('Viewer', 'Can browse the library, queue and reviews.'),
    'administrator': ('Administrator', 'Can manage processing, backups and viewer accounts.'),
    'superuser': ('Superuser', 'Can also create administrators and manage their sign-in access.'),
}
STALE = 'This account or its access has changed. Refresh Accounts and review the change again.'


class SignIn(LoginView):
    template_name = 'registration/login.html'

    def dispatch(self, request, *args, **kwargs):
        if (request.method == 'GET' and Control.objects.filter(pk=1, setup_phase='owner').exists()
                and not get_user_model().objects.exists()):
            return redirect('first-setup')
        return super().dispatch(request, *args, **kwargs)

    def get_success_url(self):
        if self.request.user.is_superuser:
            if MaintenanceEvent.objects.filter(kind='erase',state='held').exists():
                return reverse('erase')
            if Control.objects.filter(pk=1, setup_phase='basics').exists():
                return reverse('first-setup')
            if (Control.objects.filter(pk=1, setup_phase='hold').exists()
                    and MaintenanceEvent.objects.filter(kind='erase', state='succeeded').exists()):
                return reverse('first-start')
        return super().get_success_url()


class SignOut(LogoutView):
    """Keep Django's CSRF-protected POST and revoke the session when available."""

    def post(self, request, *args, **kwargs):
        try:
            return super().post(request, *args, **kwargs)
        except DatabaseError:
            # A database swap can interrupt session lookup or deletion. Give
            # SessionMiddleware an empty, unbound store so it expires the
            # browser cookie without trying to persist the old session.
            request.session = type(request.session)()
            return redirect('login')


def maintenance_pending():
    return (MaintenanceEvent.objects.filter(kind='restore',state__in=['queued','running']).exists()
            or MaintenanceEvent.objects.filter(kind='erase',state__in=['queued','running','held']).exists())


@method_decorator(never_cache, name='dispatch')
class ChangePassword(PasswordChangeView):
    template_name = 'registration/password_change.html'
    success_url = reverse_lazy('accounts')

    def get_context_data(self, **kwargs):
        return super().get_context_data(section='accounts', restoring=maintenance_pending(), **kwargs)

    def form_valid(self, form):
        # Preserve the authenticated instance on rejection. Django's form
        # prepares the hash now and keeps its password-change hooks for save.
        original = form.user
        form.user = copy(original)
        prepared = form.save(commit=False)
        with transaction.atomic():
            Control.objects.select_for_update().get(pk=1)
            if maintenance_pending():
                return HttpResponse('Restore queued or running', status=409)
            actor = get_user_model().objects.select_for_update().filter(pk=self.request.user.pk, is_active=True).first()
            if not actor:
                return HttpResponseForbidden()
            if (actor.password != original.password or actor.is_staff != original.is_staff
                    or actor.is_superuser != original.is_superuser
                    or actor.username != original.username or actor.email != original.email
                    or actor.first_name != original.first_name or actor.last_name != original.last_name):
                form.add_error(None, 'Account changed during this request. Sign in and try again.')
            else:
                prepared.save(update_fields=['password'])
                Event.objects.create(kind='password_changed', message='Account password changed', data={'actor':actor.pk})
        if form.errors:
            return self.form_invalid(form)
        update_session_auth_hash(self.request, prepared)
        self.request.session['password_notice'] = True
        return redirect(self.get_success_url())


def role(user):
    return 'superuser' if user.is_superuser else 'administrator' if user.is_staff else 'viewer'


def restriction(actor, target):
    if actor.pk == target.pk:
        return 'You cannot change your own sign-in access here.'
    if target.is_superuser:
        return 'Manage superuser access through the trusted server command line.'
    if target.is_staff and not actor.is_superuser:
        return 'Only a superuser can change administrator access.'
    return ''


def directory_query(params):
    role_filter = params.get('role', '')
    access = params.get('access', '')
    return dict(q=params.get('q', '').strip()[:150].replace('\x00', ''),
                role=role_filter if role_filter in ROLES else '',
                access=access if access in ('enabled', 'disabled') else '',
                size=page_size(params) if 'size' in params else 25)


def return_query(params):
    query = directory_query(params)
    cursor = params.get('cursor', '')
    if cursor and len(cursor) <= 4096:
        query['cursor'] = cursor
    return urlencode(query)


def accounts_url(params, *, recount=False):
    query = return_query(params)
    if recount:
        query += '&recount=1'
    return reverse('accounts') + '?' + query + '#directory'


def access_rows():
    # Single-table PostgreSQL query. A row rewrite invalidates earlier reviews,
    # even if access was changed and then changed back. Never expose xmin itself.
    return get_user_model().objects.only(
        'id', 'username', 'is_active', 'is_staff', 'is_superuser'
    ).annotate(row_revision=RawSQL('xmin::text', ()))


def revision(actor, target):
    snapshot = [actor.pk, actor.is_staff, actor.is_superuser, target.pk, target.username,
                target.is_active, target.is_staff, target.is_superuser, target.row_revision]
    return hashlib.sha256(json.dumps(snapshot).encode()).hexdigest()


def directory(request, restoring):
    filters = directory_query(request.GET)
    users = access_rows()
    if filters['q']:
        users = users.filter(username__icontains=filters['q'])
    if filters['role'] == 'superuser':
        users = users.filter(is_superuser=True)
    elif filters['role']:
        users = users.filter(is_superuser=False, is_staff=filters['role'] == 'administrator')
    if filters['access']:
        users = users.filter(is_active=filters['access'] == 'enabled')
    data = library_page(request, users, ('username', 'pk'), filters)
    for account in data['page']:
        account.label, account.capabilities = ROLES[role(account)]
        account.blocked = restriction(request.user, account)
        if not account.blocked and not restoring:
            account.revision = revision(request.user, account)
    summary = get_user_model().objects.aggregate(
        total=Count('pk'), enabled=Count('pk', filter=Q(is_active=True)))
    data.update(filters=filters, summary=summary, directory_query=return_query(request.GET))
    return data


def create_account(request, form, staff):
    account = form.save(commit=False)
    account.is_staff = staff
    with transaction.atomic():
        Control.objects.select_for_update().get(pk=1)
        if maintenance_pending():
            return HttpResponse('Restore queued or running', status=409)
        actor = get_user_model().objects.select_for_update().filter(
            pk=request.user.pk, is_active=True, is_staff=True).first()
        if (not actor or (staff and not actor.is_superuser)
                or actor.password != request.user.password
                or actor.is_superuser != request.user.is_superuser):
            return HttpResponseForbidden()
        if get_user_model().objects.filter(username__iexact=account.username).exists():
            form.add_error('username', 'Username already exists.')
            return None
        try:
            with transaction.atomic():
                account.save(force_insert=True)
                Event.objects.create(kind='account_created', message='Local account created',
                                     data={'actor':actor.pk, 'user':account.pk, 'staff':staff})
        except IntegrityError:
            form.add_error('username', 'Username already exists.')
            return None
    request.session['account_notice'] = f'Created {account.username} as {ROLES[role(account)][0]}.'
    return redirect(reverse('accounts') + '?recount=1#directory')


@login_required
@never_cache
@sensitive_post_parameters('password1', 'password2')
def index(request):
    restoring = maintenance_pending()
    context = dict(section='accounts', restoring=restoring, own_role=ROLES[role(request.user)][0],
                   password_notice=request.session.pop('password_notice', False))
    if request.user.is_staff:
        posting = request.method == 'POST'
        staff = request.POST.get('staff') == '1'
        if posting and staff and not request.user.is_superuser:
            return HttpResponseForbidden()
        form = UserCreationForm(request.POST if posting else None)
        if posting and form.is_valid():
            response = create_account(request, form, staff)
            if response is not None:
                return response
        context.update(directory(request, restoring), form=form, staff_requested=staff,
                       notice=request.session.pop('account_notice', ''), roles=ROLES.values())
    elif request.method == 'POST':
        return HttpResponseForbidden()
    return render(request, 'native/accounts.html', context)


def check_change(request, actor, target):
    if not actor or not actor.is_active or not actor.is_staff:
        return HttpResponseForbidden()
    if target:
        reason = restriction(actor, target)
        if reason:
            return HttpResponseForbidden(reason)
    if (not target or request.POST.getlist('revision') != [revision(actor, target)] or
            request.POST.getlist('action') != ['disable' if target.is_active else 'enable']):
        return render(request, 'native/account_changed.html',
                      {'section':'accounts', 'back':accounts_url(request.GET), 'message':STALE}, status=409)
    return None


@login_required
@never_cache
@require_POST
def toggle(request, pk):
    if not request.user.is_staff:
        return HttpResponseForbidden()
    if getattr(request, 'confirmed_action', None) != 'CHANGE ACCESS':
        return HttpResponse('Confirm the sign-in change first.', status=400)
    with transaction.atomic():
        Control.objects.select_for_update().get(pk=1)
        if maintenance_pending():
            return HttpResponse('Restore queued or running', status=409)
        actor = get_user_model().objects.select_for_update().filter(pk=request.user.pk).first()
        account = access_rows().select_for_update().filter(pk=pk).first()
        error = check_change(request, actor, account)
        if error is not None:
            return error
        enable = request.POST['action'] == 'enable'
        if not enable and account.is_staff and not get_user_model().objects.filter(
                is_active=True, is_staff=True).exclude(pk=account.pk).exists():
            return HttpResponse('Keep at least one active administrator', status=409)
        account.is_active = enable
        account.save(update_fields=['is_active'])
        Event.objects.create(kind='account_access', message='Local account access changed',
                             data={'actor':actor.pk, 'user':account.pk, 'enabled':enable})
    state = 'enabled' if enable else 'disabled'
    request.session['account_notice'] = f'Sign-in {state} for {account.username}.'
    return redirect(accounts_url(request.GET, recount=True))
