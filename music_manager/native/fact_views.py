"""Staff catalog-only decisions on supplementary typed metadata evidence."""
import json
import uuid
from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.http import Http404,HttpResponseForbidden
from django.db.models import Q
from django.shortcuts import get_object_or_404,render,redirect
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods
from . import credits, metadata_fields as fields, metadata_facts as facts, structured_tags
from .catalog_views import maintenance
from .models import Event,MetadataFact,MetadataLink
from .pagination import page as keyset_page

CONFIRM='SAVE METADATA'
NO_ENTRY_KINDS={'uuid','credit'}
# Core identity, quality, measured values and provider-only ordered IDs
# remain governed by their existing workflows.
def decidable(spec):
    return spec.category not in ('core','analysis')


def editable(spec):
    return decidable(spec) and spec.kind not in NO_ENTRY_KINDS


def get_subject(scope,pk):
    model=facts.SUBJECTS.get(scope)
    if not model:raise Http404
    try:
        key=int(pk) if scope=='medium' else uuid.UUID(str(pk))
        if scope=='medium' and not 0<key<2**63:raise ValueError()
        row=get_object_or_404(model,pk=key)
    except (ValidationError,ValueError,TypeError,OverflowError):raise Http404
    return row


def parse_values(spec,raw):
    if spec.kind in ('lyrics_detail','timed_lyrics','performer_credit'):
        result=json.loads(raw)
        if not isinstance(result,list):raise ValueError('Enter a JSON list of structured values')
        return result
    if spec.label=='Synchronized lyrics':structured_tags.parse_lrc(raw)
    if spec.label in ('Lyrics','Synchronized lyrics','Music notes'):return [raw]
    values=[v.strip() for v in raw.splitlines() if v.strip()]
    if spec.kind=='integer':return [int(v) for v in values]
    if spec.kind=='boolean':
        if len(values)!=1 or values[0].lower() not in ('yes','no','true','false','1','0'):
            raise ValueError('Enter Yes or No')
        return [values[0].lower() in ('yes','true','1')]
    return values


def lyric_input(field,post):
    bodies=post.getlist('lyric_body')
    languages=post.getlist('lyric_language')
    descriptions=post.getlist('lyric_description')
    if not len(bodies)==len(languages)==len(descriptions):
        raise ValueError('Incomplete lyric form')
    records=[]
    for index,(body,language,description) in enumerate(zip(bodies,languages,descriptions)):
        if str(index) in post.getlist('remove_lyric'):continue
        if index==len(bodies)-1 and not body and not description and not language.strip():continue
        body=body.replace('\r\n','\n')
        record=structured_tags.parse_lrc(body) if field=='timed_lyrics' else {'text':body}
        record.update(lang=language.strip() or 'und',description=description)
        records.append(record)
    if not records or not structured_tags.frame_unique(records):
        raise ValueError('Expected distinct lyric tracks')
    return records


def lyric_editor(field,selected,raw):
    if field not in structured_tags.TEXT_KEYS or (selected and not raw):return None
    rows=[]
    try:
        for record in selected.values if selected else []:
            if not record['description'].isprintable():return None
            body=structured_tags.lrc(record) if field=='timed_lyrics' else record['text']
            if '\r' in body or body.startswith('\n'):return None
            rows.append({'lang':record['lang'],'description':record['description'],'body':body})
    except (TypeError,KeyError,ValueError,OverflowError):return None
    # Leave one optional slot. Saving the set exposes another empty slot.
    return rows+[{'lang':'','description':'','body':''}]


def safe_display(fact,scope):
    try:return fields.display_values(fact.field,fields.normalize(fact.field,scope,fact.values)),True
    except (ValueError,TypeError,KeyError,OverflowError):return ['Invalid or potentially private value withheld'],False


def edit_text(fact):
    if not fact:return ''
    spec=fields.FIELDS[fact.field]
    if spec.kind in ('lyrics_detail','timed_lyrics','performer_credit'):
        return json.dumps(fact.values,ensure_ascii=False,indent=2)
    return '\n'.join(str(v) for v in fact.values)


def work_relationships(request,scope,subject):
    if scope in ('track','recording'):
        recording=subject.recording_id if scope=='track' else subject.pk
        query=Q(recording_id=recording,target_work__isnull=False,role='performance')
    elif scope=='work':
        query=(Q(work_id=subject.pk,target_work__isnull=False)
               | Q(target_work_id=subject.pk,work__isnull=False)
               | Q(target_work_id=subject.pk,recording__isnull=False,role='performance'))
    else:return None,[]
    page=keyset_page(MetadataLink.objects.filter(query).select_related(
        'recording','work','target_work').only('id','role','source_entity','target_external','details','created_at',
        'recording_id','recording__title','work_id','work__title','target_work_id','target_work__title'),
        request,('pk',),size=25,param='work_cursor')
    rows=[]
    for edge in page:
        source=edge.work if edge.work_id else edge.recording
        source_kind='work' if edge.work_id else 'recording'
        d=facts.mapping(edge.details)
        attrs=[v for value in facts.sequence(d.get('attributes')) if (v:=fields.safe_display(value))]
        order=d.get('ordering_key')
        rows.append({'source_kind':source_kind,'source_pk':str(source.pk),
            'source_title':fields.safe_display(source.title) or str(source.pk),
            'target_pk':str(edge.target_work_id),
            'target_title':fields.safe_display(edge.target_work.title) or str(edge.target_work_id),
            'role':fields.safe_display(edge.role) or 'Recorded relationship',
            'direction':fields.safe_display(d.get('direction')) or '',
            'attributes':attrs,'order':order if type(order) is int and order>0 else None,
            'source_external':fields.safe_display(edge.source_entity) or '',
            'target_external':fields.safe_display(edge.target_external) or '',
            'created_at':edge.created_at})
    return page,rows


@login_required
@never_cache
@require_http_methods(['GET','POST'])
def detail(request,scope,pk):
    if not request.user.is_staff:return HttpResponseForbidden()
    subject=get_subject(scope,pk)
    historical=bool(getattr(subject,'merged_into_id',None))
    specs={k:v for k,v in fields.FIELDS.items() if scope in v.scopes}
    chosen=request.GET.get('field','')
    error=''
    codes = [] if historical else credits.selected(scope, subject)
    comparison = None
    if request.method == 'POST' and request.POST.get('action') == 'credits_preview':
        code = request.POST.get('isrc')
        if code in codes:
            result = credits.preview(code)
            codes = credits.selected(scope, subject)
            if code in codes:
                comparison = {'code': code, **result}
            else:
                error = 'The selected ISRC changed during lookup. Review the current codes.'
        else:
            error = 'Choose an ISRC from the current selected evidence. Reload if it changed.'
    elif request.method=='POST':
        try:
            if historical:raise ValueError('This historical identity is read-only; use its canonical identity.')
            if getattr(request, 'confirmed_action', None)!=CONFIRM:raise ValueError('Confirm the action to confirm a catalog decision.')
            field=request.POST.get('field','');chosen=field
            spec=specs.get(field)
            if not spec or not decidable(spec):raise ValueError('Core identity and measurements have separate controls.')
            action=request.POST.get('action','')
            with maintenance():
                locked=facts.SUBJECTS[scope].objects.select_for_update().get(pk=subject.pk)
                if getattr(locked,'merged_into_id',None):raise ValueError('Catalog entity was merged; reopen the canonical identity')
                query=MetadataFact.objects.filter(**{scope:locked,'field':field})
                current=query.filter(selected=True).first()
                if str(current.pk if current else '')!=request.POST.get('expected',''):
                    raise ValueError('The selected evidence changed. Reload the page before choosing again.')
                origin=None
                if action in ('select','withhold','unlock'):
                    try:
                        fact_id=int(request.POST.get('fact',''))
                        if not 0<fact_id<2**63:raise ValueError()
                        origin=query.get(pk=fact_id)
                    except (MetadataFact.DoesNotExist,ValueError,TypeError):raise ValueError('Choose evidence from this field')
                    values=fields.normalize(field,scope,origin.values)
                    if action=='unlock':
                        if origin.manual:raise ValueError('Select nonmanual evidence to release the manual lock')
                        if current and current.pk!=origin.pk:query.filter(pk=current.pk).update(selected=False)
                        origin.selected=True;origin.save(update_fields=['selected'])
                        result=origin
                    else:
                        # Preserve original source/rights in the original fact;
                        # record a protected selection, not a new provider claim.
                        result=facts.record(locked,field,values,source='manual',manual=True,
                            rights=origin.rights if action=='select' else 'withheld',
                            precision=origin.precision,confidence=origin.confidence)
                elif action=='edit':
                    if not editable(spec):raise ValueError('This field can only be selected from existing evidence.')
                    try:
                        if field in structured_tags.TEXT_KEYS and request.POST.get('lyric_mode')=='tracks':
                            parsed=lyric_input(field,request.POST)
                        else:parsed=parse_values(spec,request.POST.get('values',''))
                        values=fields.normalize(field,scope,parsed)
                    except (ValueError,TypeError,KeyError,OverflowError):
                        if field in ('timed_lyrics','syncedlyrics'):
                            raise ValueError('Use distinct language and description pairs and ordered, nonnegative times. Inline word timing requires one line timestamp per line.') from None
                        if field=='lyrics_detail':
                            raise ValueError('Enter nonempty text and distinct language and description pairs.') from None
                        raise ValueError('Enter valid, safe values for the selected field') from None
                    if field in structured_tags.TEXT_KEYS and not structured_tags.frame_unique(values):
                        raise ValueError('Use a distinct language and description for each lyric track.')
                    rights='allowed' if request.POST.get('authorized')=='1' else 'withheld'
                    # Retyping an already restricted provider value is not a
                    # way to grant it new redistribution rights.
                    if rights=='allowed' and query.filter(source='musicbrainz',values=values,rights__in=['unreviewed','withheld']).exists() and not query.filter(source='musicbrainz',values=values,rights='allowed').exists():
                        raise ValueError('Existing provider evidence has restricted or unreviewed rights. Select or retain it without output permission.')
                    if rights=='allowed' and field in structured_tags.TEXT_KEYS:
                        # Changing the surrounding set must not upgrade a
                        # restricted track. Compare each complete JSON record.
                        provider=query.filter(source='musicbrainz')
                        for record in values:
                            containing=provider.filter(values__contains=[record])
                            if (containing.filter(rights__in=['unreviewed','withheld']).exists()
                                    and not containing.filter(rights='allowed').exists()):
                                raise ValueError('A lyric track has restricted provider rights. Keep this set catalog-only.')
                    result=facts.record(locked,field,values,source='manual',manual=True,rights=rights)
                else:raise ValueError('Choose a metadata action')
                Event.objects.create(kind='manual_metadata_fact',message='Staff supplementary metadata decision',
                    data={'scope':scope,'subject':str(locked.pk),'field':field,'action':action,'actor':request.user.pk,
                          'previous_fact':current.pk if current else None,'origin_fact':origin.pk if origin else None,
                          'selected_fact':result.pk,'rights':result.rights})
            return redirect(request.path+'?field='+field)
        except (ValueError,ValidationError,OverflowError) as exc:error=str(exc)
    qs=MetadataFact.objects.filter(**{scope:subject})
    if chosen in specs:qs=qs.filter(field=chosen)
    else:chosen=''
    page=keyset_page(qs,request,('field','-pk'),size=50)
    current={r.field:r for r in MetadataFact.objects.filter(**{scope:subject},selected=True,
        field__in=set([v.field for v in page]+([chosen] if chosen else [])))}
    rows=[]
    for fact in page:
        spec=specs.get(fact.field)
        if not spec:continue
        values,valid=safe_display(fact,scope)
        rows.append({'fact':fact,'label':spec.label,'values':values,'valid':valid,
                     'decidable':decidable(spec) and not historical,'expected':current[fact.field].pk if fact.field in current else ''})
    selected=current.get(chosen)
    spec=specs.get(chosen)
    # Never put unsafe pre-existing values into a form.
    raw=edit_text(selected) if selected and safe_display(selected,scope)[1] else ''
    lyric=lyric_editor(chosen,selected,raw)
    related=[]
    def link(label,kind,value):
        if value:related.append((label,kind,str(value)))
    if historical:link('Canonical identity',scope,subject.merged_into_id)
    if scope=='track':
        link('Recording','recording',subject.recording_id);link('Album edition','edition',subject.edition_id)
        disc=facts.Medium.objects.filter(edition_id=subject.edition_id,position=subject.disc).first()
        if disc:link(f'Disc {disc.position}','medium',disc.pk)
    if scope=='edition':
        link('Album group','album',subject.album_id);link('Album artist','artist',subject.album_artist_id)
        for disc in facts.Medium.objects.filter(edition=subject).order_by('position'):
            link(f'Disc {disc.position}','medium',disc.pk)
    if scope=='recording':link('Recording artist','artist',subject.artist_id)
    if scope=='medium':link('Album edition','edition',subject.edition_id)
    work_page,work_rows=work_relationships(request,scope,subject)
    label=getattr(subject,'name',None) or getattr(subject,'title',None) or str(subject.pk)
    if scope=='medium':label=f'Disc {subject.position}'
    return render(request,'native/facts.html',{'subject':subject,'label':label,'scope':scope,
        'codes':codes,'comparison':comparison,'related':related,'page':page,'rows':rows,'work_context':scope in ('track','recording','work'),
        'work_page':work_page,'work_rows':work_rows,'options':sorted(specs.items(),key=lambda i:i[1].label),
        'field':chosen,'spec':spec,'editable':bool(spec and editable(spec) and not historical), 'raw':raw,'lyric':lyric,'roles':sorted(structured_tags.INVOLVEMENT_ROLES),'historical':historical,
        'selected':selected,'error':error,'section':'metadata_requests'},status=400 if error else 200)
