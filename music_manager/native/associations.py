"""Human approvals may annotate future review alternatives. Never select a winner."""
from django.contrib.auth.decorators import login_required
from django.core import signing
from django.core.paginator import Paginator
from django.db import transaction
from django.http import HttpResponse, HttpResponseForbidden
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods

from . import identification_policy, matching, pcm
from .album_context import digest
from .metadata_fields import safe_display
from .models import ApprovedAssociation, Control, Event, Evidence, MaintenanceEvent, ReviewDecision


def target(candidate):
    if candidate.get('local_track_id'):
        return 'local/'+str(candidate['local_track_id'])
    if candidate.get('release_id') and candidate.get('track_id'):
        return str(candidate['release_id'])+'/'+str(candidate['track_id'])
    return ''


def scopes(data):
    keys = {}
    if data.get('sha256'):
        keys['bytes'] = digest('bytes',data['sha256'])
    audio = pcm.key(data.get('canonical_pcm'))
    tags = data.get('tags',{})
    names = [tags.get(k) or [] for k in ('album','albumartist')]
    if audio and all(len(v)==1 and matching.normalize(v[0]) for v in names):
        keys['album'] = digest('album',audio,*(matching.normalize(v[0]) for v in names))
    for scope,fields in [('credit',('artist','album','title')),
                         ('placement',('albumartist','album','discnumber','tracknumber','title')),
                         ('recording',('musicbrainz_recordingid','album','tracknumber'))]:
        values=[tags.get(k) or [] for k in fields]
        if all(len(v)==1 and matching.discovery_text(v[0]) for v in values):
            keys[scope]=digest(scope,*(matching.discovery_text(v[0]) for v in values))
    folder=data.get('original_folder')
    if all(len(v)==1 and matching.discovery_text(v[0]) for v in names):
        keys['edition_alias']=digest('edition-alias',*(matching.discovery_text(v[0]) for v in names))
        if folder:
            keys['continuous']=digest('continuous',folder,keys['edition_alias'])
    if folder and keys.get('credit'):
        keys['folder']=digest('folder',folder,keys['credit'])
    return keys


def related_placement(binding,data):
    # A confirmed album alias scopes discovery to one edition. The approved
    # song itself is never copied onto other files in that album.
    from .models import Track
    from .catalog_agreement import mapped
    from .catalog_search import single
    release,_,track=binding.target.partition('/')
    pk=track if release=='local' else mapped('track',track)
    if not pk:
        return None
    anchor=Track.objects.filter(pk=pk,edition__album__merged_into__isnull=True).first()
    if not anchor:
        return None
    tags=data['tags']
    position=matching.number_key(single(tags,'tracknumber'))
    disc=matching.number_key(single(tags,'discnumber'))
    if not position.isdecimal() or len(position)>5 or not int(position):
        return None
    tracks=Track.objects.filter(edition_id=anchor.edition_id).select_related('edition','recording__artist')
    if binding.scope=='continuous':
        return tracks.order_by('disc','position')[int(position)-1:int(position)].first()
    if disc and (not disc.isdecimal() or len(disc)>4):
        return None
    if not disc and tracks.exclude(disc=1).exists():
        return None
    return tracks.filter(disc=int(disc or 1),position=int(position)).first()


def annotate(options, data, config=None):
    # Look up only after deciding to send this case to review.
    keys = scopes(data)
    if config and not config.get('IDENTIFY_FILENAME_HINTS',True):
        keys.pop('folder',None)
        keys.pop('continuous',None)
    hits = {}
    applicable = ApprovedAssociation.objects.filter(lookup__in=list(keys.values()))
    scoped=applicable.filter(scope__in=['edition_alias','continuous'])
    direct=applicable.exclude(scope__in=['edition_alias','continuous'])
    derived={}
    if config and config.get('IDENTIFY_CATALOG',True):
        from . import local_identity
        rules=list(scoped.order_by('-pk')[:9])
        if len(rules)>8:
            return 'Several album rules apply. Compare the original decisions.'
        for binding in rules:
            row=related_placement(binding,data)
            if row:
                name='local/'+str(row.pk)
                hits[name]=(binding.pk,binding.scope)
                derived[name]=local_identity.candidate(row,data,'approved_association')
    for key in direct.values_list('target',flat=True).distinct()[:2]:
        match=direct.filter(target=key).order_by('-pk').values_list('pk','scope').first()
        if match:
            hits[key]=match
    if len(hits)>1:
        return 'Different approved associations apply. No suggestion was preferred.'
    if derived:
        key,extra=next(iter(derived.items()))
        if not any(target(option)==key for option in options) and scoped.filter(pk=hits[key][0]).exists():
            identification_policy.assess_local([extra], data, config)
            options.append(extra)
    if config and hits and not derived and not any(target(option) in hits for option in options):
        from . import identity, local_identity
        from .models import Track
        key = next(iter(hits))
        release, _, track = key.partition('/')
        extra = None
        if release=='local':
            row = Track.objects.select_related('edition','recording__artist').filter(pk=track).first()
            if row:
                extra = local_identity.candidate(row,data,'approved_association')
        elif config.get('IDENTIFY_MUSICBRAINZ','standard') in ('standard','suggest'):
            try:
                detail = identity.release_detail(config,release,cache_only=True)
                if detail:
                    choices,_,_ = identity.candidates(config,data,extra_release=release,validated_release=detail)
                    extra = next((c for c in choices if target(c)==key),None)
            except (ValueError,OSError,identity.release_pages.DiscoveryError):
                pass
        if extra and applicable.filter(pk=hits[key][0],target=key).exists():
            if extra.get('local_track_id'):
                identification_policy.assess_local([extra], data, config)
            options.append(extra)
    for option in options:
        if hit := hits.get(target(option)):
            option['association'] = {'decision':hit[0], 'scope':hit[1]}
    return ''


def eligible(decision):
    review = decision.review
    if review.state!='resolved' or review.job.state!='succeeded' or not decision.actor_id:
        return {}
    candidate = decision.decision.get('candidate') or {}
    if decision.decision.get('action')!='approve' or not target(candidate):
        return {}
    selected = Evidence.objects.filter(job=review.job,kind='identity').order_by('-pk').values_list(
        'payload__selected',flat=True).first()
    if target(selected or {})!=target(candidate):
        return {}
    return scopes(review.job.result.get('analysis') or {})


def salt(request):
    return f'approved-association.v1.{request.user.pk}.{request.session.session_key}'


def describe(request, decision, association):
    available = eligible(decision)
    candidate = decision.decision.get('candidate') or {}
    labels = candidate.get('text',{})
    current = association.scope if association else ''
    options = [('bytes','Identical file'), ('album','Identical decoded audio, album and album artist')]
    options.extend([('edition_alias','Same source album and album artist · suggest the corresponding disc and track on this edition'),
                    ('continuous','Same source album, album artist and original folder · use continuous numbering across discs'),
                    ('credit','Same source artist, album and title'),
                    ('placement','Same album credit, album, disc, track and title'),
                    ('recording','Same recording identifier, album and track'),
                    ('folder','Same original folder, artist, album and title')])
    choices = [(key,label) for key,label in options if key in available and key!=current]
    if current and current!='revoked':
        choices.append(('revoked','Revoke suggestion'))
    state = dict(decision=decision.pk, revision=association.revision if association else 0,
                 target=target(candidate), keys=available)
    return dict(state=state, ticket=signing.dumps(state,salt=salt(request)), choices=choices,
                decision=decision, current=dict(options,revoked='Revoked').get(current,'Unlinked'),
                title=safe_display(labels.get('title')) or 'Track', album=safe_display(labels.get('album')),
                artist=safe_display(labels.get('artist')), disc=candidate.get('disc'), position=candidate.get('position'))


@login_required
@never_cache
@require_http_methods(['GET','POST'])
def manage(request, pk=None):
    if not request.user.is_staff:
        return HttpResponseForbidden()
    if request.method=='POST':
        try:
            state = signing.loads(request.POST.get('ticket',''),salt=salt(request),max_age=900)
        except signing.BadSignature:
            return HttpResponse('Confirmation expired. Open this decision again.',status=409)
        if state['decision']!=pk or request.POST.get('confirm')!='yes':
            return HttpResponse('Confirm the selected change.',status=400)
        with transaction.atomic():
            Control.objects.select_for_update().get(pk=1)
            if MaintenanceEvent.objects.filter(kind='restore',state__in=('queued','running')).exists():
                return HttpResponse('Restore in progress.',status=409)
            decision = get_object_or_404(ReviewDecision.objects.select_for_update(),pk=pk)
            binding = ApprovedAssociation.objects.select_for_update().filter(pk=pk).first()
            fresh = describe(request,decision,binding)
            scope = request.POST.get('scope')
            if fresh['state']!=state or scope not in dict(fresh['choices']):
                return HttpResponse('Decision changed. Reopen this approval.',status=409)
            ApprovedAssociation.objects.update_or_create(decision=decision, defaults=dict(
                scope=scope, lookup=state['keys'].get(scope,''), target=state['target'],
                revision=state['revision']+1))
            if scope!='revoked':
                from .identity_progress import signal
                signal([state['keys'][scope]],'Approved suggestion')
            Event.objects.create(job=decision.review.job,kind='approved_association',
                message='Approved suggestion scope changed',data=dict(actor=request.user.pk,
                decision=pk, previous=fresh['current'], scope=scope, revision=state['revision']+1))
        return redirect('association-edit',pk=pk)
    context = {'section':'settings'}
    if pk is not None:
        decision=get_object_or_404(ReviewDecision.objects.select_related('review__job'),pk=pk)
        context['item']=describe(request,decision,ApprovedAssociation.objects.filter(pk=pk).first())
        context['usage']=Event.objects.filter(kind='association_used',data__decision=pk).count()
        context['history']=Paginator(Event.objects.filter(job_id=decision.review.job_id,
            kind='approved_association',data__decision=pk).order_by('-pk'),25).get_page(request.GET.get('page'))
    else:
        page=Paginator(ApprovedAssociation.objects.select_related('decision__review').order_by('-pk'),
                       25).get_page(request.GET.get('page'))
        for binding in page:
            binding.title=safe_display((binding.decision.decision.get('candidate') or {}).get('text',{}).get('title'))
        context['page']=page
    context['paging']=context.get('history',context.get('page'))
    return render(request,'native/associations.html',context)
