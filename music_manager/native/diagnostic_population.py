"""Source-job denominators and current album coverage for complete staff exports."""
from tempfile import TemporaryFile

from django.db.models import Count, Exists, F, Q, OuterRef, Subquery
from django.db.models.fields.json import KT
from django.db.models.functions import Coalesce

from .models import Artwork, Edition, Event, ExternalIdentity, Track


def population(writer, jobs, started, filters):
    jobs = jobs.filter(created_at__lte=started)
    # Filter completed sources by immutable first decision. A job that failed
    # earlier can only be attributed using its actual recorded checkpoint.
    first = 'identificationoutcome__'
    if filters.get('engine') or filters.get('profile'):
        jobs = jobs.annotate(saved_engine=KT('result__analysis__album_context__engine'),
            saved_profile=Coalesce(KT('result__analysis__album_context__profile'),
                                   KT('result__identification_policy__IDENTIFY_PROFILE')))
        for key, field in [('profile','profile'), ('engine','diagnostic_engine')]:
            if filters.get(key):
                jobs = jobs.filter(Q(**{first+field:filters[key]}) |
                    Q(identificationoutcome__isnull=True, **{'saved_'+key:str(filters[key])}))
    reviews = Q(identificationoutcome__route='Review')
    missing = Q(identificationoutcome__isnull=True)
    from .models import ReviewDecision
    corrections = ReviewDecision.objects.filter(review__job_id=OuterRef('pk'),created_at__lte=started,
        decision__action='approve',decision__has_key='edition_reconciliation')
    returned = Event.objects.filter(job_id=OuterRef('pk'),kind='placement_returned',created_at__lte=started)
    followups = jobs.alias(corrected=Exists(corrections),returned=Exists(returned))
    correction_count = followups.filter(corrected=True).count()
    return_count = followups.filter(returned=True,corrected=False).count()
    originals = followups.filter(corrected=False,returned=False)
    stats = originals.aggregate(total=Count('pk'), automatic=Count('pk',filter=~reviews & ~missing),
        first_review=Count('pk',filter=reviews), without_outcome=Count('pk',filter=missing),
        pending=Count('pk',filter=Q(state='review')), failed=Count('pk',filter=Q(state='failed')),
        blocked=Count('pk',filter=Q(state='blocked')), succeeded=Count('pk',filter=Q(state='succeeded')),
        better_version=Count('pk',filter=Q(state='blocked',step='better_version_exists')))
    total = stats['total']
    stats.update({key+'_percent':round(100*n/total,2) if total else None
                  for key,n in stats.items() if key!='total'})
    stats.update(correction_jobs=correction_count,return_jobs=return_count,
                 all_jobs=total+correction_count+return_count)
    from .provider_report import report
    writer.provider_report=report(writer,originals,started)
    if writer.options['albums']:
        distribution(writer,jobs)
        reconciliation(writer,jobs,started)
    return stats


def distribution(writer, jobs):
    writer.files['edition-distribution'] = writer.stack.enter_context(TemporaryFile())
    from .diagnostic_export import enum, obj, measures, switches, seq
    from collections import Counter
    writer.files['artwork-search']=writer.stack.enter_context(TemporaryFile())
    writer.artwork_counts=Counter()
    latest=Artwork.objects.filter(edition_id=OuterRef('pk')).order_by('-pk')
    initial = jobs.filter(identificationoutcome__initial_track__isnull=False).values('identificationoutcome__initial_track')
    current = jobs.filter(generation=F('location__generation'),signature=F('location__signature'),
                          location__track__isnull=False).values('location__track_id')
    albums = Track.objects.filter(Q(pk__in=initial)|Q(pk__in=current)).values('edition__album_id')
    mapping = ExternalIdentity.objects.filter(provider='musicbrainz',kind='edition',entity_id=OuterRef('pk'))
    retained = Q(track__location__present=True,track__location__managed=True,
                 track__location__asset__isnull=False,track__location__role__in=['pre-share','jellyfin'])
    editions = Edition.objects.filter(album_id__in=albums).annotate(
        installed=Exists(latest),cover_source=Subquery(latest.values('source')[:1]),
        expected=Count('track',distinct=True),retained=Count('track',filter=retained,distinct=True),
        pre_share=Count('track',filter=retained & Q(track__location__role='pre-share'),distinct=True),
        release=Subquery(mapping.order_by('external_id').values('external_id')[:1]),
        last_release=Subquery(mapping.order_by('-external_id').values('external_id')[:1]))
    for row in editions.values('pk','album_id','release','last_release','expected','retained','pre_share',
            'installed','cover_source','artwork_search','artwork_retry_at','local_state').iterator(chunk_size=128):
        trace=obj(row['artwork_search'])
        source=obj(row['cover_source'])
        result=enum(trace.get('outcome'),('found','conflict','rejected','provider_error','no_front'))
        origin=enum(source.get('origin'),('group','sibling','exact','embedded','staff upload'))
        writer.artwork_counts['recorded' if row['installed'] else 'missing']+=1
        writer.artwork_counts['last_'+result]+=1
        writer.put('artwork-search',dict(catalog_edition=writer.token('catalog_edition',row['pk']),
            recorded=row['installed'],installed_origin=origin,local=bool(row['local_state']),
            installed_release=writer.public('edition',source.get('release')),
            outcome=result,group=enum(trace.get('group'),('absent','unusable','selected','mapping_conflict')),
            probes=[dict(release=writer.public('edition',p.get('release')),
                origin=enum(p.get('origin'),('group','sibling')),
                result=enum(p.get('result'),('unavailable','incompatible','selected','no_front','conflict')))
                for p in seq(trace.get('probes'))[:4] if isinstance(p,dict)],
            candidate_origin=enum(trace.get('origin'),('exact','group','sibling','embedded')),
            candidate_release=writer.public('edition',trace.get('release')),
            retry_scheduled=bool(row['artwork_retry_at']),
            **switches(trace,('automatic','conflicting','rejected','embedded_rejected','borrowed','sibling_more','error')),
            **measures(trace,('exact_fronts','sibling_page','compared','incompatible','embedded_votes','embedded_variants'))))
        release = row['release'] if row['release']==row['last_release'] else None
        writer.put('edition-distribution',dict(album=writer.token('catalog_album',row['album_id']),
            catalog_edition=writer.token('catalog_edition',row['pk']),edition=writer.public('edition',release),
            expected=row['expected'],retained=row['retained'],pre_share=row['pre_share']))


def reconciliation(writer, jobs, started):
    from .diagnostic_export import enum, measures, obj
    writer.files['edition-reconciliation'] = writer.stack.enter_context(TemporaryFile())
    events = Event.objects.filter(kind='edition_reconciliation',created_at__lte=started,
                                  job_id__in=jobs.values('pk')).order_by('pk')
    for job,data in events.values_list('job_id','data').iterator():
        data = obj(data)
        writer.put('edition-reconciliation',dict(job=writer.token('job',job),
            outcome=enum(data.get('outcome'),('queued','skipped','review','retained','failed')),
            reason=enum(data.get('reason'),('dominant_sibling','unsettled','ambiguous','protected',
                                            'ineligible','changed','retained','review','failed')),
            source=writer.public('edition',data.get('source')),target=writer.public('edition',data.get('target')),
            correction_job=writer.token('job',data.get('correction_job')),
            **measures(data,('position','disc','source_count','target_count','alternatives'))))
