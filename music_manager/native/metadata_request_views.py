"""Explicit staff metadata actions and paginated durable outcome history."""
from django.contrib.auth.decorators import login_required
from django.core.exceptions import ObjectDoesNotExist
from django.http import Http404,HttpResponse,HttpResponseForbidden
from django.shortcuts import get_object_or_404,redirect,render
from django.views.decorators.http import require_http_methods,require_POST
from . import metadata_requests
from .configuration import effective
from .models import MetadataRequest,MetadataRequestItem,MetadataRequestTask
from .pagination import page as keyset_page

MODES={'enrich':'Enrich catalog only','apply':'Apply existing catalog metadata','enrich_apply':'Enrich, then apply'}
SCOPES={'track':'Track','edition':'Album edition','artist':'Artist','library':'Managed library'}


@login_required
def index(request):
    if not request.user.is_staff:return HttpResponseForbidden()
    qs=MetadataRequest.objects.select_related('track','edition','artist')
    state=request.GET.get('state','')
    if state in ('queued','running','succeeded','partial','failed','stopped'):qs=qs.filter(state=state)
    return render(request,'native/metadata_requests.html',{'page':keyset_page(qs,request,('-created_at','pk')),
        'state':state,'states':['queued','running','succeeded','partial','failed','stopped'],'section':'metadata_requests'})


@login_required
@require_http_methods(['GET','POST'])
def launch(request,scope='library',pk=None):
    if not request.user.is_staff:return HttpResponseForbidden()
    try:subject=metadata_requests.subject(scope,pk)
    except ObjectDoesNotExist:raise Http404
    except ValueError as exc:return HttpResponse(str(exc),status=400)
    config=effective()
    error=''
    mode=request.POST.get('mode','enrich')
    if request.method=='POST':
        if getattr(request, 'confirmed_action', None)!='START REQUEST':error='Confirm the action to confirm the selected action.'
        else:
            try:
                req=metadata_requests.create(scope,pk,mode,request.POST.get('refresh_share')=='1',
                    request.POST.get('restart_failed')=='1',request.user.pk,effective())
                return redirect('metadata-request',pk=req.pk)
            except (ValueError,ObjectDoesNotExist) as exc:error=str(exc)
    return render(request,'native/metadata_request_new.html',{'subject':subject,'scope':scope,'scope_label':SCOPES[scope],
        'modes':MODES.items(),'mode':mode,'writes':config['MEDIA_WRITE_ENABLED'],'error':error,'section':'metadata_requests'},
        status=400 if error else 200)


@login_required
def detail(request,pk):
    if not request.user.is_staff:return HttpResponseForbidden()
    req=get_object_or_404(MetadataRequest.objects.select_related('track','edition','artist'),pk=pk)
    items=MetadataRequestItem.objects.filter(request=req).select_related('track','edition')
    outcome=request.GET.get('outcome','')
    if outcome in ('pending','succeeded','partial','failed','skipped','stopped'):items=items.filter(outcome=outcome)
    tasks=MetadataRequestTask.objects.filter(item__request=req).select_related('item__track','item__edition','job','anchor')
    return render(request,'native/metadata_request_detail.html',{
        'record':req,'mode_label':MODES[req.mode],'scope_label':SCOPES[req.scope],
        'active':req.state in metadata_requests.ACTIVE,'writes':effective()['MEDIA_WRITE_ENABLED'],
        'page':keyset_page(items,request,('pk',)), 'tasks':keyset_page(tasks,request,('item_id','pk'),param='task_cursor'),
        'outcome':outcome,'outcomes':['pending','succeeded','partial','failed','skipped','stopped'],
        'section':'metadata_requests'})


@login_required
@require_POST
def stop(request,pk):
    if not request.user.is_staff:return HttpResponseForbidden()
    if getattr(request, 'confirmed_action', None)!='STOP REQUEST':return HttpResponse('Confirm the action to stop dispatch',status=400)
    try:metadata_requests.stop(pk,request.user.pk)
    except MetadataRequest.DoesNotExist:return HttpResponse('Request no longer active',status=409)
    return redirect('metadata-request',pk=pk)
