"""Local accounts. Initial administrator is provisioned from the trusted CLI.

No unauthenticated account enrollment, no password logging, no user deletion.
"""
from django.contrib.auth import get_user_model
from django.contrib.auth.decorators import login_required
from django.contrib.auth.forms import UserCreationForm
from django.contrib.auth.views import LoginView,PasswordChangeView
from django.db import transaction,IntegrityError
from django.http import HttpResponse, HttpResponseForbidden
from django.shortcuts import render,redirect,get_object_or_404
from django.urls import reverse_lazy
from django.views.decorators.http import require_POST
from .models import Control,Event,MaintenanceEvent
from .pagination import page as keyset_page

class SignIn(LoginView):
    template_name='registration/login.html'
    def get_context_data(self,**kwargs):
        context=super().get_context_data(**kwargs)
        context['setup_required']=not get_user_model().objects.filter(is_active=True,is_staff=True).exists()
        return context

class ChangePassword(PasswordChangeView):
    template_name='registration/password_change.html'
    success_url=reverse_lazy('accounts')
    def form_valid(self,form):
        with transaction.atomic():
            Control.objects.select_for_update().get(pk=1)
            if maintenance_pending():return HttpResponse('Restore queued or running',status=409)
            if not get_user_model().objects.filter(pk=self.request.user.pk,is_active=True).exists():return HttpResponseForbidden()
            response=super().form_valid(form)
            Event.objects.create(kind='password_changed',message='Account password changed',data={'actor':self.request.user.pk})
            return response

def maintenance_pending():
    return MaintenanceEvent.objects.filter(kind='restore',state__in=['queued','running']).exists()

@login_required
def index(request):
    users=get_user_model().objects.none()
    form=None
    if request.user.is_staff:
        users=get_user_model().objects.all().order_by('username','pk')
        form=UserCreationForm(request.POST or None)
        if request.method=='POST' and form.is_valid():
            with transaction.atomic():
                Control.objects.select_for_update().get(pk=1)
                if maintenance_pending():return HttpResponse('Restore queued or running',status=409)
                actor=get_user_model().objects.get(pk=request.user.pk)
                if not actor.is_active or not actor.is_staff:return HttpResponseForbidden()
                if request.POST.get('staff')=='1' and not actor.is_superuser:
                    return HttpResponseForbidden('Only a superuser can create another administrator')
                try:
                    with transaction.atomic():
                        account=form.save(commit=False)
                        account.is_staff=request.POST.get('staff')=='1'
                        account.save()
                        Event.objects.create(kind='account_created',message='Local account created',data={'actor':request.user.pk,'user':account.pk,'staff':account.is_staff})
                except IntegrityError:
                    form.add_error('username','Username already exists')
                else:
                    return redirect('accounts')
    elif request.method=='POST':
        return HttpResponseForbidden()
    return render(request,'native/accounts.html',{'page':keyset_page(users,request,('username','pk')),'form':form,'section':'accounts'})

@login_required
@require_POST
def toggle(request,pk):
    if not request.user.is_staff:return HttpResponseForbidden()
    if getattr(request, 'confirmed_action', None)!='CHANGE ACCESS':return HttpResponse('Confirm the action to confirm',status=400)
    action=request.POST.get('action')
    if action not in ('enable','disable'):return HttpResponse('Unknown account action',status=400)
    with transaction.atomic():
        Control.objects.select_for_update().get(pk=1)
        if maintenance_pending():return HttpResponse('Restore queued or running',status=409)
        actor=get_user_model().objects.get(pk=request.user.pk)
        if not actor.is_active or not actor.is_staff:return HttpResponseForbidden()
        account=get_object_or_404(get_user_model().objects.select_for_update(),pk=pk)
        if account.pk==actor.pk or account.is_superuser or (account.is_staff and not actor.is_superuser):
            return HttpResponseForbidden('Cannot change access for this account; use the trusted administrator CLI for superusers')
        if action=='disable' and account.is_staff and not get_user_model().objects.filter(is_active=True,is_staff=True).exclude(pk=account.pk).exists():
            return HttpResponse('Keep at least one active administrator',status=409)
        account.is_active=action=='enable'
        account.save(update_fields=['is_active'])
        Event.objects.create(kind='account_access',message='Local account access changed',data={'actor':request.user.pk,'user':account.pk,'enabled':account.is_active})
    return redirect('accounts')
