"""Staff catalog-only decisions on supplementary typed metadata evidence."""
import json
import uuid
from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.http import Http404,HttpResponseForbidden
from django.db.models import Q, Count
from .configuration import effective
from django.shortcuts import get_object_or_404,render,redirect
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods
from . import credits, metadata_fields as fields, metadata_facts as facts, structured_tags
from .catalog_views import maintenance, maintenance_blockers
from .models import Control, Event,MetadataFact,MetadataLink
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
    try:
        values=fields.normalize(fact.field,scope,fact.values)
        return fields.display_values(fact.field,values,credit_members=True),True
    except (ValueError,TypeError,KeyError,OverflowError):
        if fact.field=='isrc':
            return ['Invalid ISRC evidence withheld. Review the recording codes before choosing a replacement.'],False
        if fact.field=='originalyear':
            return ['Invalid original year withheld. Choose a recorded calendar year from 1 to 9999.'],False
        return ['Invalid or potentially private value withheld'],False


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
    page=numbered(MetadataLink.objects.filter(query).select_related(
        'recording','work','target_work').only('id','role','source_entity','target_external','details','created_at',
        'recording_id','recording__title','work_id','work__title','target_work_id','target_work__title'),
        request,('pk',),param='work_cursor')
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


CATEGORIES = {
    'core': 'Identity', 'extended': 'Titles and release information',
    'industry': 'Identifiers and industry', 'credits': 'Artists and credits',
    'works': 'Works and movements', 'genres': 'Genres, styles and moods',
    'lyrics_notes': 'Lyrics and notes', 'analysis': 'Audio analysis', 'links': 'External links',
}
ACTIONS = {'edit': 'Save manual value', 'select': 'Select and protect',
           'withhold': 'Keep catalog-only', 'unlock': 'Use without protection'}
SOURCES = {'musicbrainz': 'MusicBrainz', 'local_analysis': 'Local audio analysis',
           'manual': 'Manual', 'inherited': 'Inherited'}


def people(post):
    names, roles = post.getlist('person'), post.getlist('role')
    if len(names) != len(roles):
        raise ValueError('Incomplete credit')
    return [{'name': name, 'role': role} for name, role in zip(names, roles)
            if name.strip() or role.strip()]


def label_for(scope, subject):
    if scope == 'medium':
        return f'Disc {subject.position}'
    return fields.safe_display(getattr(subject, 'name', None) or getattr(subject, 'title', None)) or str(subject.pk)


def check_output_permission(subject, field, scope, values):
    """Compare complete typed members, independent of list order and neighbors."""
    def key(value):
        # Keep timed segments, role pairs and native lyric tracks intact.
        # Never equate two different records by a shared display string.
        return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(',', ':'))

    requested = {key(v) for v in values}
    restricted, allowed = set(), set()
    provider = facts.provider_rights(subject, field)
    for rights, observed in provider.iterator(chunk_size=100):
        if not isinstance(observed, list):
            continue
        for member in observed:
            try:
                normalized = fields.normalize(field, scope, [member])[0]
            except (ValueError, TypeError, KeyError, OverflowError, IndexError):
                # A malformed historical entry can never grant permission.
                continue
            token = key(normalized)
            if token in requested:
                (allowed if rights == 'allowed' else restricted).add(token)
    if restricted - allowed:
        raise ValueError('At least one value has restricted or unreviewed provider rights. '
                         'Keep the set catalog-only or remove the restricted values.')


def proposal(request, scope, subject):
    """Build the same typed, rights-checked decision for preview and locked save."""
    if getattr(subject, 'merged_into_id', None):
        raise ValueError('Use the canonical identity to make a decision.')
    field, action = request.POST.get('field', ''), request.POST.get('action', '')
    spec = fields.FIELDS.get(field)
    if not spec or scope not in spec.scopes or not decidable(spec):
        raise ValueError('Core identity and measurements have separate controls.')
    if action not in ACTIONS:
        raise ValueError('Choose a metadata action.')
    query = MetadataFact.objects.filter(**{scope: subject, 'field': field})
    current = query.filter(selected=True).first()
    if str(current.pk if current else '') != request.POST.get('expected', ''):
        raise ValueError('The selected evidence changed. Reload the field and compare again.')
    if action != 'edit':
        try:
            key = int(request.POST.get('fact', ''))
            if not 0 < key < 2**63:
                raise ValueError()
            origin = query.get(pk=key)
            values = fields.normalize(field, scope, origin.values)
        except (MetadataFact.DoesNotExist, ValueError, TypeError, KeyError, OverflowError):
            raise ValueError('Choose valid evidence from this field.') from None
        if action == 'unlock' and origin.manual:
            raise ValueError('Select nonmanual evidence to release protection.')
        rights = 'withheld' if action == 'withhold' else origin.rights
        return current, origin, values, rights
    if not editable(spec):raise ValueError('This field can only be selected from existing evidence.')
    try:
        if field in structured_tags.TEXT_KEYS and request.POST.get('lyric_mode')=='tracks':
            parsed=lyric_input(field,request.POST)
        elif spec.kind=='performer_credit' and request.POST.get('credit_mode')=='people':
            parsed=people(request.POST)
        elif request.POST.get('multi')=='1' and spec.multiple and spec.kind=='text':
            parsed=[v for v in request.POST.getlist('entry') if v.strip()]
        else:parsed=parse_values(spec,request.POST.get('values',''))
        values=fields.normalize(field,scope,parsed)
    except (ValueError,TypeError,KeyError,OverflowError,RecursionError):
        if spec.kind=="performer_credit":raise ValueError("Enter a name and role together for each credit.") from None
        if field in ('timed_lyrics','syncedlyrics'):
            raise ValueError('Use distinct language and description pairs and ordered, nonnegative times. Inline word timing requires one line timestamp per line.') from None
        if field=='lyrics_detail':
            raise ValueError('Enter nonempty text and distinct language and description pairs.') from None
        raise ValueError('Enter valid, safe values for the selected field') from None
    if field in structured_tags.TEXT_KEYS and not structured_tags.frame_unique(values):
        raise ValueError('Use a distinct language and description for each lyric track.')
    rights='allowed' if request.POST.get('authorized')=='1' else 'withheld'
    if rights == 'allowed':
        check_output_permission(subject, field, scope, values)
    return current, None, values, rights


def summary(fact, scope):
    if fact is None:
        return 'No selection'
    return '\n'.join(safe_display(fact, scope)[0]) + '\n' + ' · '.join([
        SOURCES.get(fact.source, 'Unknown source'),
        'Protected' if fact.manual else 'No manual lock', 'Redistribution ' + fact.rights])


def confirmation(request, scope, pk):
    subject = get_subject(scope, pk)
    current, origin, values, rights = proposal(request, scope, subject)
    field, action = request.POST['field'], request.POST['action']
    choices = [('Field', fields.FIELDS[field].label), ('Decision', ACTIONS[action]),
               ('Current', summary(current, scope)),
               ('Origin', f'{SOURCES.get(origin.source, "Evidence")} · #{origin.pk}' if origin else 'Manual entry'),
               ('Proposed', '\n'.join(fields.display_values(field, values, credit_members=True))),
               ('Protection', 'No manual lock' if action == 'unlock' else 'Protected'),
               ('Redistribution', rights.capitalize())]
    return f'{scope.capitalize()} · {label_for(scope, subject)} · {subject.pk}', choices


def describe(fact, scope):
    if not fact:
        return None
    values, valid = safe_display(fact, scope)
    return {'fact': fact, 'values': values, 'valid': valid,
            'source': SOURCES.get(fact.source, 'Unknown source'),
            'external': fields.safe_display(fact.source_entity)}


def numbered(qs, request, order, param):
    size = int(request.GET.get('size')) if request.GET.get('size') in ('25','50','100','200') else 25
    total = qs.count()
    page = keyset_page(qs, request, order, size=size, param=param, numbered=True)
    page.total_pages = max(1, (total + size - 1) // size)
    page.nearby = [(n, url) for n, url in page.nearby if n <= page.total_pages]
    page.size = size
    return page


def decisions(request, scope, subject, field, query):
    history = Q(kind='manual_metadata_fact', data__scope=scope, data__subject=str(subject.pk))
    if scope in ('artist','album') and query.filter(manual=True).exists():
        # Older transfers have no scope. Match their immutable destination
        # fact as well as the subject UUID, even after another merge.
        from django.db.models import Func, JSONField
        destination = query.filter(manual=True).annotate(
            fact_number=Func('pk',function='to_jsonb',output_field=JSONField())).values('fact_number')
        history |= (Q(kind='manual_metadata_merge', data__target_subject=str(subject.pk),
                      data__selected_fact__in=destination)
                    & (Q(data__scope=scope) | Q(data__scope__isnull=True)))
    qs = Event.objects.filter(history, data__field=field)
    page = numbered(qs, request, ('-pk',), 'decision_cursor')
    keys = ('previous_fact', 'origin_fact', 'selected_fact')
    ids = {event.data.get(key) for event in page for key in keys
           if type(event.data.get(key)) is int and 0 < event.data[key] < 2**63}
    found = {row.pk: summary(row, scope) for row in query.filter(pk__in=ids)}
    source_ids = {event.data.get('origin_fact') for event in page
                  if event.kind=='manual_metadata_merge' and type(event.data.get('origin_fact')) is int
                  and event.data['origin_fact'] in ids}
    sources = {row.pk: row for row in MetadataFact.objects.filter(
        pk__in=source_ids, field=field, manual=True, **{scope+'__isnull':False})}
    rows = []
    for event in page:
        data = event.data
        def item(key):
            value = data.get(key)
            if type(value) is int:
                return f'#{value} · ' + found.get(value, 'Unavailable')
            return 'None recorded'
        actor = data.get('actor')
        action = ACTIONS.get(str(data.get('action')), 'Recorded decision')
        origin = item('origin_fact')
        source = None
        if event.kind=='manual_metadata_merge':
            action = 'Protected selection copied by merge'
            source_id = data.get('origin_fact')
            original = sources.get(source_id) if type(source_id) is int else None
            origin = 'Original evidence unavailable'
            if original and str(getattr(original, scope+'_id')) == data.get('source_subject'):
                source = data['source_subject']
                origin = f'#{original.pk} · ' + summary(original, scope)
        rows.append({'date': event.created_at, 'actor': actor if type(actor) is int else None,
                     'action': action, 'source_subject': source, 'origin_id': data.get('origin_fact'),
                     'before': item('previous_fact'), 'after': item('selected_fact'),
                     'origin': origin})
    return page, rows


def navigation(query, specs, historical):
    # Compare ordered JSON values separately from provenance or permission changes.
    counts = {r['field']: r for r in query.values('field').annotate(
        entries=Count('pk'), variants=Count('values', distinct=True))}
    selected = {r.field: r for r in query.filter(selected=True).only('field','rights','manual')}
    groups = {key: [] for key in CATEGORIES}
    for name, spec in sorted(specs.items(), key=lambda pair: pair[1].label):
        current = selected.get(name)
        group = 'works' if name.startswith(('work','movement')) or name in ('showmovement','musicbrainz_workid') else spec.category
        flags = []
        if counts.get(name, {}).get('variants', 0) > 1:
            flags.append('Different values')
        if current and current.manual:
            flags.append('Protected')
        if current and current.rights != 'allowed':
            flags.append(current.rights.capitalize())
        if not current:
            flags.append('Missing')
        if historical or not decidable(spec):
            flags.append('Read-only')
        groups[group].append({'key': name, 'label': spec.label, 'flags': flags,
                              'count': counts.get(name, {}).get('entries', 0)})
    return [(CATEGORIES[k], rows) for k, rows in groups.items() if rows]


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
            with maintenance(request.user.pk):
                locked=facts.SUBJECTS[scope].objects.select_for_update().get(pk=subject.pk)
                if getattr(locked,'merged_into_id',None):raise ValueError('Catalog entity was merged; reopen the canonical identity')
                current, origin, values, rights = proposal(request, scope, locked)
                if action == 'unlock':
                    if current and current.pk != origin.pk:
                        current.selected = False
                        current.save(update_fields=['selected'])
                    origin.selected = True
                    origin.save(update_fields=['selected'])
                    result = origin
                else:
                    result = facts.record(locked, field, values, source='manual', manual=True,
                                          rights=rights, precision=origin.precision if origin else '',
                                          confidence=origin.confidence if origin else None)
                Event.objects.create(kind='manual_metadata_fact',message='Staff supplementary metadata decision',
                    data={'scope':scope,'subject':str(locked.pk),'field':field,'action':action,'actor':request.user.pk,
                          'previous_fact':current.pk if current else None,'origin_fact':origin.pk if origin else None,
                          'selected_fact':result.pk,'rights':result.rights})
            request.session['fact_saved'] = [scope, str(subject.pk), field]
            return redirect(request.path+'?field='+field)
        except (ValueError,ValidationError,OverflowError) as exc:error=str(exc)
    qs=MetadataFact.objects.filter(**{scope:subject})
    groups = navigation(qs, specs, historical)
    if chosen not in specs:
        chosen = next((r['key'] for _, group in groups for r in group if 'Different values' in r['flags']), None)
        chosen = chosen or next((r['key'] for _, group in groups for r in group if r['count']), None)
        chosen = chosen or next(r['key'] for _, group in groups for r in group)
    spec = specs[chosen]
    query = qs.filter(field=chosen)
    selected = query.filter(selected=True).first()
    page = numbered(query, request, ('-pk',), 'cursor')
    rows = [describe(row, scope) for row in page]
    key = request.GET.get('compare', '')
    candidate = None
    if key.isascii() and key.isdigit() and len(key) <= 19 and 0 < int(key) < 2**63:
        candidate = query.filter(pk=int(key)).first()
    if not candidate and not key:
        # Show a comparison, never silently commit a choice.
        candidate = query.filter(selected=False).exclude(values=selected.values).order_by('-pk').first() if selected else None
        candidate = candidate or query.filter(selected=False).order_by('-pk').first() or selected
    decision_page, timeline = decisions(request, scope, subject, chosen, query)
    control = Control.objects.filter(pk=1).first()
    blockers = maintenance_blockers(control) if control else ['Processing status unavailable. Reload before saving.']
    saved = request.session.get('fact_saved') == [scope, str(subject.pk), chosen]
    if saved:
        request.session.pop('fact_saved', None)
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
    allowed = not historical and decidable(spec)
    return render(request, 'native/facts.html', {
        'subject': subject, 'label': label_for(scope,subject), 'scope': scope,
        'codes': codes, 'comparison': comparison, 'related': related, 'page': page, 'rows': rows,
        'work_context': scope in ('track','recording','work'), 'work_page': work_page,
        'work_rows': work_rows, 'groups': groups, 'field': chosen, 'spec': spec,
        'editable': allowed and editable(spec), 'decidable': allowed,
        'raw': raw, 'lyric': lyric, 'roles': sorted(structured_tags.INVOLVEMENT_ROLES),
        'historical': historical, 'selected': selected, 'current_row': describe(selected, scope),
        'candidate': describe(candidate, scope), 'invalid_candidate': bool(key and not candidate),
        'error': error, 'section': 'metadata_requests', 'blockers': blockers,
        'timeline': timeline, 'decision_page': decision_page, 'saved': saved,
        'sizes': (25,50,100,200), 'writes': effective()['MEDIA_WRITE_ENABLED'],
        'scoped': not historical and scope in ('artist','edition','track'),
        'entry_rows': selected.values if raw else [],
        'multitext': spec.multiple and spec.kind == 'text' and spec.label not in ('Lyrics','Synchronized lyrics','Music notes'),
    }, status=400 if error else 200)
