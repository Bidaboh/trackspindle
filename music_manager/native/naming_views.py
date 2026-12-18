"""Staff-reviewed configuration, with exact proposed paths and a stale revision fence."""
import hashlib
import json
import os
from types import SimpleNamespace
from django.contrib.auth.decorators import login_required
from django.core import signing
from django.core.exceptions import ValidationError
from django.http import Http404, HttpResponseForbidden
from django.shortcuts import render, redirect
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods
from . import naming, configuration
from .catalog_views import maintenance
from .models import Setting, Event

LABELS={'jellyfin':'Jellyfin','pre-share':'Pre-share','share':'Share'}

def state(role):
    key=naming.KEYS[role]
    config=configuration.effective()
    saved=Setting.objects.filter(pk=key).first()
    revision=hashlib.sha256(json.dumps([config[key],saved.updated_at.isoformat() if saved else None,
        config[configuration.ROLES[role]]],sort_keys=True).encode()).hexdigest()
    return config[key],revision,'Saved override' if saved else 'Environment' if key in os.environ else 'Default'

def examples(role,rule):
    rows=[]
    for label,artist,album,date,disc,track,title,track_credit,local,multi in (
        ('Single disc','Example Artist','First Album','2026',1,1,'Opening','Example Artist',False,False),
        ('Compilation · multiple discs','Various Artists','Collection','2002',2,3,'Night Drive','Guest Artist',False,True),
        ('Missing year','Example Artist','Undated recording','',1,2,'Second Track','',False,False),
        ('Local draft · distinct UUID','Local Artist','Expanded edition','',2,15,'Bonus Track','',True,True),
    ):
        edition=SimpleNamespace(album_artist_credit=artist,title=album,date=date,pk='11111111-2222-4333-8444-555555555555',local_state='draft' if local else '')
        t=SimpleNamespace(edition=edition,disc=disc,position=track,title=title,manual_fields=[],provenance={'track_artist_credit':track_credit},
                          recording=SimpleNamespace(manual_fields=[],artist=None))
        try:
            ext='.flac'
            if rule['preset']=='custom':
                path=naming.relative(t,ext,rule)
            elif local:
                path=f'{artist}/{album} [Local {edition.pk}]/{disc}-{track:02d} - {title}{ext}'
            elif not date:
                raise ValueError('Release year required by Legacy layout')
            elif role=='share':
                path=f'{artist}/({date}) {album}/{disc}-{track:02d} - {title}{ext}'
            else:
                number=f'{disc}-{track:02d}' if multi else f'{track:02d}'
                path=f'{artist}/{album} ({date})/{number} - {title}{ext}'
            if role=='share':path='flac-24bit/'+path
            rows.append({'label':label,'path':path})
        except ValueError as exc:
            rows.append({'label':label,'error':str(exc)})
    return rows

@login_required
@never_cache
@require_http_methods(['GET','POST'])
def settings(request, role):
    if role not in naming.KEYS:raise Http404
    current,revision,origin=state(role)
    proposed=current
    error=''
    ticket=''
    clearing=False
    salt=f'native.naming.{request.user.pk}.{request.session.session_key}'
    if request.method=='POST':
        if not request.user.is_staff:return HttpResponseForbidden()
        action=request.POST.get('action')
        try:
            if action in ('preview','preview_clear'):
                clearing=action=='preview_clear'
                if request.POST.get('expected')!=revision:
                    raise ValueError('Naming settings changed. Reload and review the current policy.')
                proposed=naming.validate(os.environ.get(naming.KEYS[role],naming.LEGACY) if clearing else {
                    'preset':request.POST.get('preset'),'folder':request.POST.get('folder',''),'filename':request.POST.get('filename','')})
                ticket=signing.dumps([role,revision,proposed,clearing],salt=salt)
            elif action=='save':
                target,expected,proposed,clearing=signing.loads(request.POST.get('ticket',''),salt=salt,max_age=900)
                if target!=role:raise ValueError('Review this role before saving')
                proposed=naming.validate(proposed)
                with maintenance():
                    old,now,_=state(role)
                    if now!=expected:raise ValueError('Naming settings changed. Review again.')
                    if clearing:
                        if naming.validate(os.environ.get(naming.KEYS[role],naming.LEGACY))!=proposed:
                            raise ValueError('Environment changed. Review again.')
                        Setting.objects.filter(pk=naming.KEYS[role]).delete()
                    else:
                        Setting.objects.update_or_create(pk=naming.KEYS[role],defaults={'value':proposed})
                    Event.objects.create(kind='naming_setting',message='Output naming changed without moving existing files',
                        data={'role':role,'old':old,'new':proposed,'actor':request.user.pk,'cleared':clearing})
                return redirect('naming-settings',role=role)
            else:raise ValueError('Choose preview or save the reviewed layout')
        except (ValueError,ValidationError,signing.BadSignature,TypeError) as exc:
            error=str(exc) if not isinstance(exc, signing.BadSignature) else 'Confirmation expired or invalid. Preview again.'
            ticket=''
    return render(request,'native/naming.html',{'section':'settings','role':role,'label':LABELS[role],
        'roles':LABELS.items(),'current':current,'origin':origin,'expected':revision,'rule':proposed,
        'example_rows':examples(role,proposed),'ticket':ticket,'clearing':clearing,'error':error,
        'custom_folder':proposed['folder'] or naming.DEFAULT_CUSTOM['folder'],
        'custom_filename':proposed['filename'] or naming.DEFAULT_CUSTOM['filename']})
