"""Explicit catalog-only enrichment of already accepted exact MusicBrainz identities.
No audio access, tag writes, publication dirtiness, or identity re-selection.
Network lookups occur outside transactions; facts and job completion are
committed together after rechecking accepted mappings and placement.
"""
from . import worker_runtime
from collections import Counter
import hashlib
import json
from urllib.error import HTTPError
from django.db import transaction
from django.db.models import Exists, OuterRef, Q
from .structured_tags import INVOLVEMENT_ROLES
from . import identity, matching, metadata_facts as facts, metadata_fields as fields, providers, queue
from .models import Artist, Work, Medium, MetadataLink, Track, ExternalIdentity, Job, Control, Event, MaintenanceEvent, Location, Recording

REQUEST_KIND = 'album_enrichment_request'
ACTIVE = ('queued','running')
INCLUDES = {
    'release': 'artist-credits+labels+recordings+release-groups+media+isrcs+artist-rels+url-rels',
    'release-group': 'artist-credits+genres+url-rels',
    'recording': 'aliases+artist-credits+isrcs+artist-rels+work-rels+place-rels+url-rels+genres',
    'work': 'aliases+artist-rels+work-rels+url-rels',
    'artist': 'aliases+url-rels+genres',
}
BASIC = {
    'release': 'artist-credits+labels+recordings+release-groups+media+isrcs',
    'release-group': 'artist-credits',
    'recording': 'artist-credits+isrcs',
    'work': 'aliases',
    'artist': 'aliases',
}


def unique_id(kind, entity):
    ids=list(ExternalIdentity.objects.filter(provider='musicbrainz',kind=kind,entity_id=entity)
             .values_list('external_id',flat=True).distinct()[:2])
    if len(ids)!=1:
        raise ValueError('Missing or competing accepted MusicBrainz '+kind+' mapping')
    value=identity.valid_id(ids[0])
    owners=list(ExternalIdentity.objects.filter(provider='musicbrainz',kind=kind,external_id=value,
                entity_id__isnull=False).values_list('entity_id',flat=True).distinct()[:2])
    if owners!=[entity]:
        raise ValueError('Ambiguous accepted MusicBrainz '+kind+' mapping')
    return value


def accepted(track):
    return {'release':unique_id('edition',track.edition_id),
            'release-group':unique_id('album',track.edition.album_id),
            'recording':unique_id('recording',track.recording_id),
            'track':unique_id('track',track.pk)}


# Only fixed labels and response shapes enter job history. These are
# observations before fact validation, rights checks and manual selection.
GROUPS={
    'release':('artist-credit','label-info','media','relations'),
    'release-group':('artist-credit','secondary-types','genres','relations'),
    'recording':('artist-credit','aliases','isrcs','genres','relations'),
    'artist':('aliases','genres','relations','isnis','ipis'),
    'work':('aliases','relations','languages','iswcs'),
}
LABELS={'artist-rels':'Artist relationships','place-rels':'Place relationships',
        'work-rels':'Work relationships','url-rels':'URL relationships','artist-credit':'Artist credits','label-info':'Labels','media':'Media',
        'secondary-types':'Secondary types','genres':'Genres','relations':'Relationships',
        'aliases':'Aliases','isrcs':'ISRCs','isnis':'ISNIs','ipis':'IPIs',
        'languages':'Languages','iswcs':'ISWCs'}
OPTIONAL={'artist-credit':'artist-credits','label-info':'labels','aliases':'aliases',
          'isrcs':'isrcs','genres':'genres','media':'media'}


def response_groups(kind,includes,body):
    requested=set(includes.split('+'))
    groups={}
    for field in GROUPS[kind]:
        wanted=(any(k.endswith('-rels') for k in requested) if field=='relations'
                else field not in OPTIONAL or OPTIONAL[field] in requested)
        rows=body.get(field)
        if field not in body:
            state='missing' if wanted else 'skipped'
        elif not isinstance(rows,list):
            state='invalid'
        elif not rows:
            state='empty'
        elif field in ('isrcs','isnis','ipis','iswcs','languages','secondary-types'):
            state='present' if all(isinstance(r,str) and r.strip() for r in rows) else 'invalid'
        else:
            state='present' if all(isinstance(r,dict) and r for r in rows) else 'invalid'
            if field=='relations' and state=='present' and any(
                    not isinstance(r.get('target-type'),str) or not r['target-type'] for r in rows):
                state='invalid'
        groups[field]=state
    # MusicBrainz places different relationship families in one list.
    # A returned URL alone says nothing about work or artist credits.
    for target in ('artist','place','url','work'):
        if target+'-rels' not in INCLUDES[kind].split('+'):continue
        key=target+'-rels'
        if key not in requested:
            groups[key]='skipped'
        elif groups.get('relations')!='present':
            groups[key]=groups.get('relations','missing')
        else:
            related=[r for r in body['relations'] if r.get('target-type')==target]
            if not related:groups[key]='empty'
            elif all(isinstance(r.get(target),dict) and r[target] and isinstance(r.get('type'),str)
                     and r['type'].strip() for r in related):groups[key]='present'
            else:groups[key]='invalid'
    return groups


def coverage_summary(sources):
    totals={}
    for response in sources:
        for field,state in response.get('groups',{}).items():
            key=(response['entity'],LABELS[field])
            totals.setdefault(key,Counter())[state]+=1
    return [{'entity':kind,'field':label,**{k:counts[k] for k in
            ('present','empty','missing','skipped','invalid')}}
            for (kind,label),counts in sorted(totals.items())]


def variants_for(kind):
    # Keep older successful request keys usable. Reduce optional fields
    # only following a rejected include set, never on an empty answer.
    full=INCLUDES[kind]
    yield full,'full'
    if kind=='recording':
        yield full.removeprefix('aliases+'),'without aliases'
    if kind=='work':
        yield full.replace('+work-rels',''),'without work relationships'
    if 'genres' in full.split('+'):
        reduced='+'.join(field for field in full.split('+') if field!='genres')
        yield reduced,'without genres'
        if kind=='recording':
            yield reduced.removeprefix('aliases+'),'without aliases and genres'
    yield BASIC[kind],'basic'


def lookup(config, kind, mid, notices, required=False, *, sources):
    variants=list(variants_for(kind))
    for index,(includes,coverage) in enumerate(variants):
        try:
            body=providers.get(config,kind+'/'+mid,{'inc':includes},sources=sources)
            if not isinstance(body,dict) or body.get('id')!=mid:
                raise ValueError('MusicBrainz '+kind+' lookup did not return the requested identity')
            groups=response_groups(kind,includes,body)
            sources[-1].update(coverage=coverage,groups=groups)
            if index:
                notices.add(kind.capitalize()+' used reduced coverage after HTTP 400 ('+coverage+').')
            if 'invalid' in groups.values():
                notices.add(kind.capitalize()+' returned unexpected field structures. See response details.')
            return body
        except HTTPError as exc:
            if exc.code==400 and index+1<len(variants):continue
            if exc.code in (400,404) and not required:
                sources.append({'entity':kind,'via':'missing','origin':'','coverage':'HTTP '+str(exc.code)})
                notices.add(kind+' lookup unavailable')
                return None
            raise


def manifest(release, track, ids):
    if facts.mapping(release.get('release-group')).get('id')!=ids['release-group']:
        raise ValueError('Accepted release group changed; review identity before enrichment')
    placements=[]
    for medium in facts.sequence(release.get('media')):
        if not isinstance(medium,dict) or medium.get('position')!=track.disc:continue
        for entry in facts.sequence(medium.get('tracks')):
            if isinstance(entry,dict) and entry.get('position')==track.position:
                placements.append((medium,entry))
    if len(placements)!=1:
        raise ValueError('Accepted disc/track placement missing or ambiguous')
    medium,entry=placements[0]
    if entry.get('id')!=ids['track'] or facts.mapping(entry.get('recording')).get('id')!=ids['recording']:
        raise ValueError('Accepted track or recording identity changed; review before enrichment')
    return medium,entry


def safe_id(value):
    try:return identity.valid_id(value)
    except (ValueError,TypeError,AttributeError):return None


def relations(data):
    return [r for r in facts.sequence(facts.mapping(data).get('relations')) if isinstance(r,dict)]


def collect(config, track, ids, job):
    notices=set();sources=[]
    queue.checkpoint(job,'enrich_release',15,job.result)
    release=lookup(config,'release',ids['release'],notices,required=True,sources=sources)
    medium,entry=manifest(release,track,ids)
    group=lookup(config,'release-group',ids['release-group'],notices,sources=sources)
    queue.checkpoint(job,'enrich_recording',35,job.result)
    recording=lookup(config,'recording',ids['recording'],notices,sources=sources)
    works={}
    for relation in relations(recording):
        if relation.get('target-type')=='work' and relation.get('type')=='performance':
            mid=safe_id(facts.mapping(relation.get('work')).get('id'))
            if mid and mid not in works:works[mid]=lookup(config,'work',mid,notices,sources=sources)
    queue.checkpoint(job,'enrich_contributors',65,job.result)
    artists={}
    for origin,body in (('release',release),('track',entry),('recording',recording),('release-group',group)):
        for item in facts.credit_values(facts.mapping(body).get('artist-credit')):
            mid=safe_id(item.get('artist_id'))
            if mid and mid not in artists:
                artists[mid]=(origin,lookup(config,'artist',mid,notices,sources=sources))
    return release,group,medium,entry,recording,works,artists,notices,sources


def source_counts(sources):
    counts=Counter(s['via'] for s in sources)
    return {k:counts[k] for k in ('primary','backup','cache') if counts[k]}


def lookup_summary(sources):
    # Count response classes, never retain request URLs, queries or bodies.
    groups=Counter((s['entity'],s['via'],s['origin'],s['coverage']) for s in sources)
    return [{'entity':kind,'via':via,'origin':origin,'coverage':coverage,'count':count}
            for (kind,via,origin,coverage),count in sorted(groups.items())]


def values(data,key):
    return facts.texts(facts.sequence(facts.mapping(data).get(key)))


def names(data,key):
    return facts.texts([facts.mapping(v).get('name') for v in facts.sequence(facts.mapping(data).get(key))])


def save(subject,key,vals,mid,rights='allowed',precision='',*,select=True):
    return facts.optional(subject,key,vals,mid,precision,rights=rights,select=select)


def genres(subject,data,mid,*,select=True):
    # Genre assignments are user tags (supplementary CC BY-NC-SA data),
    # not the CC0 genre vocabulary itself. Store withheld from export.
    rows=[v for v in facts.sequence(facts.mapping(data).get('genres'))
          if isinstance(v,dict) and type(v.get('count')) is int and v['count']>0]
    rows.sort(key=lambda x:(-x['count'],str(x.get('name',''))))
    save(subject,'genre',facts.texts([v.get('name') for v in rows]),mid,rights='withheld',select=select)


def official_links(subject,data,mid,*,select=True):
    urls=[]
    for r in relations(data):
        if r.get('target-type')!='url' or r.get('type') not in ('official homepage','official site'):continue
        value=facts.mapping(r.get('url')).get('resource')
        try:urls.append(fields.safe_text(value,url=True))
        except ValueError:continue
    save(subject,'website',urls,mid,select=select)


def entity(kind,data,parent,parent_id,relationship,notices,*,lookup_response=False):
    """Only exact public IDs resolve internal targets, never name matching.
    Caller holds native-catalog-identity transaction lock.
    """
    mid=safe_id(data.get('id'))
    try:name=fields.safe_text(data.get('name') if kind=='artist' else data.get('title'))
    except ValueError:return None
    if not mid:return None
    model=Artist if kind=='artist' else Work
    existing=list(ExternalIdentity.objects.filter(provider='musicbrainz',kind=kind,external_id=mid,
                  entity_id__isnull=False).order_by('entity_id','pk').distinct('entity_id')
                  .values_list('entity_id','evidence__source')[:2])
    if len(existing)>1:
        notices.add(kind.capitalize()+' mapping has multiple catalog owners. No target chosen.')
        return None
    if existing:
        pk,source=existing[0]
        current=model.objects.filter(pk=pk).first()
        if not current or (kind=='artist' and current.merged_into_id):
            notices.add(kind.capitalize()+' mapping has no current catalog owner.')
            return None
        # Older enrichment used the same label as release registration.
        # Never rewrite the original claim based on a later observation.
        if source=='validated release manifest' and (
                kind=='work' or facts.mapping(current.provenance).get('source')!=source):
            notices.add(kind.capitalize()+' mapping has an uncertain historical source.')
        return current
    defaults={'name':name,'normalized_name':matching.normalize(name)[:512]} if kind=='artist' else {'title':name}
    evidence={'source':'musicbrainz enrichment','parent_scope':facts.scope_of(parent),
              'parent_entity':str(parent.pk),'parent_external':parent_id,
              'relationship':relationship,'target_lookup':lookup_response}
    return identity.mapped(kind,mid,model,defaults,evidence=evidence)


def clean_text(value):
    try:return fields.safe_text(value)
    except ValueError:return ''


def link(subject,mid,target,target_data,role,details):
    if target is None:return
    scope=facts.scope_of(subject)
    target_kind='artist' if isinstance(target,Artist) else 'work'
    external=safe_id(target_data.get('id'))
    if not external:return
    key=[scope,str(subject.pk),mid,target_kind,str(target.pk),external,role,details]
    digest=hashlib.sha256(json.dumps(key,sort_keys=True,ensure_ascii=False).encode()).hexdigest()
    MetadataLink.objects.get_or_create(digest=digest,defaults={
        scope:subject,'target_'+target_kind:target,'role':role,
        'source_entity':mid,'target_external':external,'details':details})


def credit_links(subject,data,mid,notices):
    credit=facts.credit_values(data)
    if not credit:return
    try:credit=fields.normalize('artist_credit',facts.scope_of(subject),credit)
    except (ValueError,TypeError,KeyError):return
    for i,item in enumerate(credit):
        target_data={'id':item['artist_id'],'name':item['name']}
        link(subject,mid,entity('artist',target_data,subject,mid,'artist credit',notices),target_data,'artist credit',
             {'position':i,'credited_as':item['name'],'joinphrase':item['joinphrase']})


ROLE_FIELDS = {
    'composer':'composer','writer':'writer','lyricist':'lyricist','arranger':'arranger',
    'conductor':'conductor','producer':'producer','engineer':'engineer','mix':'mixer',
    'remixer':'remixer','instrument':'performer','vocal':'performer','performer':'performer',
    'recording engineer':'engineer','mixing engineer':'mixer','mastering':'engineer',
}
WORK_FIELDS={'composer':'workcomposer','writer':'workwriter','lyricist':'worklyricist','arranger':'workarranger'}
# These explicit work-to-work relationships preserve complex work context.
# They never add a recording performance or establish a movement number.
WORK_RELATIONS={'parts','medley','included works'}


def relationship_details(relation):
    d={}
    for k in ('direction','begin','end','target-credit','source-credit'):
        v=clean_text(relation.get(k))
        if v:d[k]=v
    if type(relation.get('ended')) is bool:d['ended']=relation['ended']
    order=relation.get('ordering-key')
    if type(order) is int and order>0:
        d['ordering_key']=order  # Provider relationship order, NOT movement number.
    attrs=[clean_text(v) for v in facts.sequence(relation.get('attributes'))]
    if any(attrs):d['attributes']=[v for v in attrs if v]
    credits=facts.mapping(relation.get('attribute-credits'))
    d['attribute_credits']={k:v for key,val in credits.items()
                            if (k:=clean_text(key)) and (v:=clean_text(val))}
    # Keep the provider IDs of named instruments alongside the credited text.
    ids={name:external for k,v in facts.mapping(relation.get('attribute-ids')).items()
         if (name:=clean_text(k)) in attrs and name and (external:=safe_id(v))}
    if ids:d['attribute_ids']=ids
    tid=safe_id(relation.get('type-id'))
    if tid:d['type_id']=tid
    return d


def relation_facts(subject,data,mid,notices):
    collected={}
    for relation in relations(data):
        kind=relation.get('target-type')
        role=clean_text(relation.get('type'))
        if not role or len(role)>128:continue
        target_data=facts.mapping(relation.get(kind)) if kind in ('artist','work','place') else {}
        if kind in ('artist','work'):
            if kind=='work':
                if isinstance(subject,Recording) and role=='performance':pass
                elif isinstance(subject,Work) and role in WORK_RELATIONS:pass
                else:continue
            target=entity(kind,target_data,subject,mid,role,notices)
            if target is None or (isinstance(subject,Work) and kind=='work' and target.pk==subject.pk):continue
            details=relationship_details(relation)
            link(subject,mid,target,target_data,role,details)
            if kind=='work':
                if isinstance(subject,Recording):
                    collected.setdefault('work',[]).append(target.title)
                    collected.setdefault('musicbrainz_workid',[]).append(target_data['id'])
                # For Work subjects record only the explicit edge. Do not
                # recurse, copy a parent's facts, or treat its parts as
                # recordings, movements or an ordered complete tracklist.
            else:
                field=(WORK_FIELDS if isinstance(subject,Work) else ROLE_FIELDS).get(role)
                credit=clean_text(relation.get('target-credit')) or clean_text(target_data.get('name'))
                if field and credit:collected.setdefault(field,[]).append(credit)
                # Keep the more specific relationship alongside the broad
                # engineer/producer projection; no arbitrary role guessing.
                if not isinstance(subject,Work) and credit and role in INVOLVEMENT_ROLES:
                    collected.setdefault('contributor_credit',[]).append({'name':credit,'role':role})
                if not isinstance(subject,Work) and role in ('instrument','vocal'):
                    # A qualifier belongs to this relationship, never to
                    # another performer or to a standalone instrument list.
                    attributes=details.get('attributes',[])
                    modifiers={'additional','guest','solo','minor'}
                    qualifiers=[a for a in attributes if a.casefold() in modifiers]
                    parts=[details['attribute_credits'].get(a,a) for a in attributes
                           if a.casefold() not in modifiers]
                    if not parts and role=='vocal':parts=['vocals']
                    dest='instrument' if role=='instrument' else 'vocals'
                    if parts:collected.setdefault(dest,[]).extend(parts)
                    if credit:
                        for part in parts:
                            label=part+(' ('+', '.join(qualifiers)+')' if qualifiers else '')
                            collected.setdefault('performer_credit',[]).append({'name':credit,'role':label})
        elif kind=='place' and isinstance(subject,Recording) and role in ('recorded at','recording'):
            place=clean_text(target_data.get('name'))
            # Do not describe an unknown location or live venue as a studio.
            place_type=(clean_text(target_data.get('type')) or '').casefold()
            field={'studio':'studio','venue':'venue'}.get(place_type,'recordingplace')
            if place:collected.setdefault(field,[]).append(place)
    for key,vals in collected.items():save(subject,key,vals,mid)


def date_fact(subject,key,value,mid):
    if isinstance(value,str) and value:
        save(subject,key,[value],mid,precision={4:'year',7:'month',10:'day'}.get(len(value),''))


def persist(track,ids,collected):
    release,group,medium,entry,recording,works,artists,notices,sources=collected
    edition=track.edition
    rec=track.recording
    facts.capture_release(release,track,medium,entry,rights='allowed')
    med,_=Medium.objects.get_or_create(edition=edition,position=track.disc)
    med_source=safe_id(medium.get('id')) or ids['release']
    save(med,'mediumtitle',facts.texts([medium.get('title')]),med_source)
    save(med,'media',facts.texts([medium.get('format')]),med_source)
    count=medium.get('track-count')
    if type(count) is int:save(med,'mediumtrackcount',[count],med_source)
    credit_links(edition,release.get('artist-credit'),ids['release'],notices)
    credit_links(track,entry.get('artist-credit'),ids['track'],notices)
    relation_facts(edition,release,ids['release'],notices)
    official_links(edition,release,ids['release'])
    if group:
        date_fact(edition.album,'originaldate',group.get('first-release-date'),ids['release-group'])
        if 'Compilation' in values(group,'secondary-types'):
            save(edition,'compilation',[True],ids['release-group'])
        genres(edition.album,group,ids['release-group'])
        official_links(edition.album,group,ids['release-group'])
    if recording:
        mid=ids['recording']
        save(rec,'artist_credit',facts.credit_values(recording.get('artist-credit')),mid)
        save(rec,'isrc',values(recording,'isrcs'),mid)
        aliases=[name for row in facts.sequence(recording.get('aliases'))
                 if isinstance(row,dict) and row.get('type')!='Search hint'
                 and (name:=clean_text(row.get('name'))) and name!=recording.get('title')]
        save(rec,'alternatetitle',aliases,mid,rights='unreviewed')
        credit_links(rec,recording.get('artist-credit'),mid,notices)
        relation_facts(rec,recording,mid,notices)
        genres(rec,recording,mid)
        official_links(rec,recording,mid)
        # First release is not recording date.
        date_fact(rec,'originaldate',recording.get('first-release-date'),mid)
    for mid,data in works.items():
        if not data:continue
        work=entity('work',data,rec,ids['recording'],'performance',notices,lookup_response=True)
        if not work:continue
        save(work,'worktitle',facts.texts([data.get('title')]),mid)
        save(work,'workalias',[name for row in facts.sequence(data.get('aliases'))
             if isinstance(row,dict) and row.get('type')!='Search hint'
             and (name:=clean_text(row.get('name'))) and name!=data.get('title')],mid,rights='unreviewed')
        save(work,'worklanguage',values(data,'languages'),mid,rights='unreviewed')
        save(work,'worktype',facts.texts([data.get('type')]),mid,rights='unreviewed')
        save(work,'workiswc',values(data,'iswcs'),mid)
        relation_facts(work,data,mid,notices)
        official_links(work,data,mid)
    parents={'release':edition,'track':track,'recording':rec,'release-group':edition.album}
    for mid,(origin,data) in artists.items():
        if not data:continue
        artist=entity('artist',data,parents[origin],ids[origin],'artist credit',notices,lookup_response=True)
        if not artist:continue
        # A merge can give one canonical artist several MusicBrainz IDs
        # even when each ID resolves to only one catalog owner.
        try:
            select=unique_id('artist',artist.pk)==mid
        except ValueError:
            select=False
        if not select:
            notices.add('Competing artist identities. Artist facts retained as alternatives without changing selection.')
        persist_artist(artist,mid,data,select=select)
    return {'notices':sorted(notices),'sources':source_counts(sources),'lookups':lookup_summary(sources),'response_groups':coverage_summary(sources),
            'work_responses':sum(bool(v) for v in works.values()),
            'artist_responses':sum(bool(v) for _,v in artists.values()),'works_looked_up':len(works),'artists_looked_up':len(artists)}


def persist_artist(artist,mid,data,*,select):
    save(artist,'artistsort',facts.texts([data.get('sort-name')]),mid,select=select)
    save(artist,'artistalias',names(data,'aliases'),mid,select=select)
    save(artist,'isni',values(data,'isnis'),mid,select=select)
    save(artist,'ipi',values(data,'ipis'),mid,select=select)
    genres(artist,data,mid,select=select)
    official_links(artist,data,mid,select=select)


@transaction.atomic
def enqueue_artist(artist_id,actor):
    Control.objects.select_for_update().get(pk=1)
    if MaintenanceEvent.objects.filter(kind='restore',state__in=ACTIVE).exists():raise ValueError('Restore queued or running')
    artist=Artist.objects.get(pk=artist_id,merged_into__isnull=True)
    unique_id('artist',artist.pk)
    existing=Job.objects.filter(kind='enrich_artist',enrichment_artist=artist,state__in=ACTIVE).first()
    if existing:return existing
    job=Job.objects.create(kind='enrich_artist',enrichment_artist=artist,blocking_adoption=False,
        step='artist_enrichment_queued',result={'artist_id':str(artist.pk)})
    Event.objects.create(job=job,kind='artist_enrichment_requested',message='Exact artist catalog enrichment requested',data={'actor':actor})
    return job


@worker_runtime.decorate('Enrich artist metadata')
def process_artist(job,config):
    artist=Artist.objects.get(pk=job.enrichment_artist_id,merged_into__isnull=True)
    mid=unique_id('artist',artist.pk)
    notices=set();sources=[]
    queue.checkpoint(job,'enrich_artist',25,job.result)
    data=lookup(config,'artist',mid,notices,required=True,sources=sources)
    queue.checkpoint(job,'save_artist_facts',90,job.result)
    with transaction.atomic():
        row=queue.owned(job)
        identity.lock_key('native-catalog-identity')
        current=Artist.objects.get(pk=artist.pk,merged_into__isnull=True)
        if unique_id('artist',current.pk)!=mid:raise ValueError('Accepted artist identity changed')
        if (facts.mapping(current.provenance).get('source')!='validated release manifest'
                and ExternalIdentity.objects.filter(provider='musicbrainz',kind='artist',
                    entity_id=current.pk,external_id=mid,evidence__source='validated release manifest').exists()):
            notices.add('Artist mapping has an uncertain historical source.')
        persist_artist(current,mid,data,select=True)
        row.result={**row.result,'enrichment':{'notices':sorted(notices),'sources':source_counts(sources),'lookups':lookup_summary(sources),'response_groups':coverage_summary(sources),'artists_looked_up':1,'artist_responses':1}}
        row.progress=100;row.step='artist_catalog_enriched'
        queue.finish_locked(row,'succeeded')


@transaction.atomic
def enqueue(track,actor):
    Control.objects.select_for_update().get(pk=1)
    if MaintenanceEvent.objects.filter(kind='restore',state__in=ACTIVE).exists():
        raise ValueError('Restore queued or running')
    existing=Job.objects.filter(kind='enrich',enrichment_track=track,state__in=ACTIVE).first()
    if existing:return existing
    job=Job.objects.create(kind='enrich',edition_id=track.edition_id,enrichment_track=track,
        blocking_adoption=False,step='enrichment_queued',result={'track_id':str(track.pk)})
    Event.objects.create(job=job,kind='enrichment_requested',message='Catalog metadata enrichment requested',
                         data={'actor':actor})
    return job


@worker_runtime.decorate('Enrich track metadata')
def process(job,config):
    track=Track.objects.select_related('edition__album','recording').get(pk=job.enrichment_track_id)
    if track.edition_id!=job.edition_id:raise ValueError('Track edition changed; request fresh enrichment')
    ids=accepted(track)
    collected=collect(config,track,ids,job)
    queue.checkpoint(job,'save_enriched_facts',90,job.result)
    with transaction.atomic():
        row=queue.owned(job)
        identity.lock_key('native-catalog-identity')
        current=Track.objects.select_related('edition__album','recording').get(pk=track.pk)
        if current.edition_id!=job.edition_id or (current.disc,current.position,current.recording_id)!=(track.disc,track.position,track.recording_id) or accepted(current)!=ids:
            raise ValueError('Accepted identity changed during enrichment; request again')
        summary=persist(current,ids,collected)
        row.result={**row.result,'enrichment':summary}
        row.progress=100;row.step='catalog_enriched'
        queue.finish_locked(row,'succeeded')


def eligible_tracks(edition_id,config,created_at=None):
    present=Location.objects.filter(track_id=OuterRef('pk'),present=True,managed=True,asset__isnull=False).filter(
        Q(role='pre-share',root=config['PRE_SHARE_DIRECTORY_PATH'])|
        Q(role='jellyfin',root=config['JELLYFIN_MUSIC_LIBRARY_DIRECTORY_PATH']))
    if created_at:present=present.filter(updated_at__lte=created_at)
    return Track.objects.filter(edition_id=edition_id).filter(Exists(present))


def expand_requests(config):
    # Bounded persistent expansion; cursor and child queue writes are atomic.
    with transaction.atomic():
        Control.objects.select_for_update().get(pk=1)
        if MaintenanceEvent.objects.filter(kind='restore',state__in=ACTIVE).exists():return
        request=MaintenanceEvent.objects.select_for_update().filter(kind=REQUEST_KIND,state__in=ACTIVE).order_by('pk').first()
        if not request:return
        data=request.details
        tracks=eligible_tracks(data['edition'],config,request.created_at)
        if data.get('cursor'):tracks=tracks.filter(pk__gt=data['cursor'])
        batch=list(tracks.order_by('pk')[:50])
        if not batch:
            request.state='succeeded'
            request.details={**data,'phase':'queue expansion complete'}
            request.save(update_fields=['state','details','updated_at'])
            return
        for track in batch:
            child=enqueue(track,data['actor'])
            Event.objects.create(job=child,kind='album_enrichment_member',message='Album enrichment request member',
                                 data={'request':request.pk})
        request.state='running'
        request.details={**data,'cursor':str(batch[-1].pk),'queued':data['queued']+len(batch)}
        request.save(update_fields=['state','details','updated_at'])
