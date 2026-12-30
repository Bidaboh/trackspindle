"""Human approvals may annotate future review alternatives. Never select a winner."""
from dataclasses import dataclass

from django.contrib.auth.decorators import login_required
from django.core import signing
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Count, Max, Min, Q
from django.http import HttpResponse, HttpResponseForbidden
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods

from . import identification_policy, matching, pcm
from .album_context import digest, mbid
from .metadata_fields import safe_display
from .models import ApprovedAssociation, Control, Event, Evidence, ReviewDecision, Track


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


def continuous_slot(tracks,number):
    """All discs and positions must be contiguous, including after the requested slot."""
    # Track has a unique (edition, disc, position) constraint. Count and the
    # two endpoints therefore suffice, without loading the entire edition.
    discs=tracks.values('disc').annotate(first=Min('position'),last=Max('position'),
                                         size=Count('pk')).order_by('disc')
    slot=None
    for expected,disc in enumerate(discs.iterator(),1):
        if disc['disc']!=expected or disc['first']!=1 or disc['last']!=disc['size']:
            return None
        if 0<number<=disc['size']:
            slot=expected,number
        number-=disc['size']
    return slot


def related_placement(binding,data,*,lock=False):
    # A confirmed album alias scopes discovery to one edition. The approved
    # song itself is never copied onto other files in that album.
    from .catalog_agreement import mapped
    from .catalog_search import single
    release,_,track=binding.target.partition('/')
    pk=mbid(track) if release=='local' else mapped('track',track)
    if not pk:
        return None
    anchors=Track.objects.select_related('edition').filter(pk=pk,edition__album__merged_into__isnull=True)
    if lock:
        anchors=anchors.select_for_update(of=('self','edition'))
    anchor=anchors.first()
    if not anchor or (release!='local' and mapped('edition',release)!=str(anchor.edition_id)):
        return None
    tags=data['tags']
    position=matching.number_key(single(tags,'tracknumber'))
    disc=matching.number_key(single(tags,'discnumber'))
    if not position.isdecimal() or len(position)>5 or not int(position):
        return None
    tracks=Track.objects.filter(edition_id=anchor.edition_id)
    if binding.scope=='continuous':
        # Even a gap-free draft can still grow or have a disc added.
        if anchor.edition.local_state not in ('','confirmed'):
            return None
        slot=continuous_slot(tracks,int(position))
        if not slot:
            return None
        disc,position=slot
    else:
        if len(tags.get('discnumber') or [])>1 or (disc and (not disc.isdecimal() or len(disc)>4 or not int(disc))):
            return None
        if not disc and tracks.exclude(disc=1).exists():
            return None
    return placements(tracks,lock).filter(disc=int(disc or 1),position=int(position)).first()


def placements(tracks,lock):
    tracks=tracks.select_related('edition','recording__artist')
    return tracks.select_for_update(of=('self','edition','recording')) if lock else tracks


@dataclass(frozen=True)
class Suggestion:
    proof: dict
    placement: str
    extra: dict | None
    certificates: dict


def proof(rule):
    return dict(decision=rule.pk,revision=rule.revision,scope=rule.scope,
                lookup=rule.lookup,target=rule.target)


def matching_scopes(data,config):
    keys=scopes(data)
    if not config['IDENTIFY_FILENAME_HINTS']:
        keys.pop('folder',None)
        keys.pop('continuous',None)
    return keys


def select_rule(existing,data,config,*,discover=True,lock=False):
    """Resolve the same target for discovery, the write fence and automatic retries."""
    keys=matching_scopes(data,config)
    if not keys:
        return None,''
    query=Q()
    for scope,lookup in keys.items():
        query |= Q(scope=scope,lookup=lookup)
    applicable=ApprovedAssociation.objects.filter(query)
    album_scopes=('edition_alias','continuous')
    hits={}
    if discover and config['IDENTIFY_CATALOG']:
        rules=list(applicable.filter(scope__in=album_scopes).order_by('-pk')[:9])
        if len(rules)>8:
            return None,'Several album rules apply. Compare the original decisions.'
        for rule in rules:
            row=related_placement(rule,data,lock=lock)
            if row:
                hits.setdefault('local/'+str(row.pk),(rule,row))
    direct=applicable.exclude(scope__in=album_scopes)
    # An existing candidate needs no discovery method. Disabled methods may
    # never introduce a new candidate or consume the automatic retry.
    permitted=Q(target__in=existing)
    if discover and config['IDENTIFY_CATALOG']:
        permitted |= Q(target__startswith='local/')
    if discover and config['IDENTIFY_MUSICBRAINZ'] in ('standard','suggest'):
        permitted |= ~Q(target__startswith='local/')
    direct=direct.filter(permitted)
    direct_targets=list(direct.values_list('target',flat=True).distinct()[:2])
    if len(direct_targets)>1:
        return None,'Different approved associations apply. No suggestion was preferred.'
    for key in direct_targets:
        rule=direct.filter(target=key).order_by('-pk').first()
        if not rule:
            continue
        row=None
        if key not in existing and key.startswith('local/'):
            tracks=Track.objects.filter(edition__album__merged_into__isnull=True)
            row=placements(tracks,lock).filter(pk=mbid(key.partition('/')[2]) or None).first()
            if not row:
                continue
        hits[key]=(rule,row)
    if len(hits)>1:
        return None,'Different approved associations apply. No suggestion was preferred.'
    if not hits:
        return None,''
    name,(rule,row)=next(iter(hits.items()))
    return (name,rule,row),''


def prepare(options,data,config,*,discover=True):
    """Resolve any extra evidence outside the transaction. Never alter the original options."""
    from . import identity, local_identity
    existing={target(option) for option in options}
    match,notice=select_rule(existing,data,config,discover=discover)
    if not match:
        return None,notice
    name,rule,row=match
    extra=None
    certificates={}
    if name not in existing:
        if row:
            extra=local_identity.candidate(row,data,'approved_association')
            identification_policy.assess_local([extra],data,config)
        else:
            release=name.partition('/')[0]
            try:
                detail=identity.release_detail(config,release,cache_only=True)
                if detail:
                    choices,_,_=identity.candidates(config,data,extra_release=release,validated_release=detail)
                    extra=next((c for c in choices if target(c)==name),None)
                    if extra:
                        certificates=identity.release_certificates(config,{release:extra['manifest_key']})
                        if not certificates:
                            return None,''
            except (ValueError,OSError,identity.release_pages.DiscoveryError):
                return None,''
        if not extra or target(extra)!=name:
            return None,''
    return Suggestion(proof(rule),name,extra,certificates),''


def current(suggestion,data,config,*,existing=(),discover=True):
    """Under Control, keep the matched decision locked until the write commits."""
    from . import identity, local_identity
    if not suggestion:
        return False
    stamp=suggestion.proof
    rule=ApprovedAssociation.objects.select_for_update().filter(pk=stamp['decision']).first()
    if not rule or proof(rule)!=stamp:
        return False
    if discover and config['IDENTIFY_CATALOG']:
        # Serialize mapping and tracklist comparisons with catalog registration.
        identity.lock_key('native-catalog-identity')
    match,_=select_rule(existing,data,config,discover=discover,lock=True)
    if not match:
        return False
    name,selected,row=match
    if name!=suggestion.placement or proof(selected)!=stamp:
        return False
    extra=suggestion.extra
    if not extra:
        return name in existing
    if not discover or name in existing or target(extra)!=name:
        return False
    if row:
        fresh=local_identity.candidate(row,data,'approved_association')
        return local_identity.current_approval(extra,fresh,data)
    try:
        identity.require_current_releases(config,{extra['release_id']:extra['manifest_key']},
                                          suggestion.certificates)
        return True
    except identity.SelectedPlacementError:
        return False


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
        from .reviews import staff_current
        from .configuration import effective
        config=effective()
        try:
            state = signing.loads(request.POST.get('ticket',''),salt=salt(request),max_age=900)
        except signing.BadSignature:
            return HttpResponse('Confirmation expired. Open this decision again.',status=409)
        if state['decision']!=pk or request.POST.get('confirm')!='yes':
            return HttpResponse('Confirm the selected change.',status=400)
        with transaction.atomic():
            Control.objects.select_for_update().get(pk=1)
            if not staff_current(request.user,config):
                return HttpResponse('Staff access, settings or restore status changed. Reopen this approval.',status=409)
            decision = get_object_or_404(ReviewDecision.objects.select_for_update(),pk=pk)
            binding = ApprovedAssociation.objects.select_for_update().filter(pk=pk).first()
            fresh = describe(request,decision,binding)
            scope = request.POST.get('scope')
            if fresh['state']!=state or scope not in dict(fresh['choices']):
                return HttpResponse('Decision changed. Reopen this approval.',status=409)
            try:
                signing.loads(request.POST.get('ticket',''),salt=salt(request),max_age=900)
            except signing.BadSignature:
                return HttpResponse('Confirmation expired. Open this decision again.',status=409)
            saved,_=ApprovedAssociation.objects.update_or_create(decision=decision, defaults=dict(
                scope=scope, lookup=state['keys'].get(scope,''), target=state['target'],
                revision=state['revision']+1))
            if scope!='revoked':
                from .identity_progress import signal
                key=state['keys'][scope]
                signal([key],'Approved suggestion',scoped=[key],fact=proof(saved))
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
