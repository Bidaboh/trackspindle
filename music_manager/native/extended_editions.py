"""Optional staff proposal. A provider roster always stays separate."""
from django.db.models import F
from . import album_context, matching
from .configuration import effective
from .metadata_fields import safe_display
from .models import Edition, Review, Track


def proposal(base, *, lock=False):
    from .edition_workspace import totals
    if not base or base.local_state:
        return []
    album=matching.discovery_text(base.title)
    credit=matching.discovery_text(base.album_artist_credit)
    if not album or not credit:
        return []
    config=effective()
    scope=('raw',config['RAW_FILES_DIRECTORY_PATH'])
    key=album_context.digest(scope,album,credit)
    # Use the indexed album scope and current pending identity work only.
    cases=Review.objects.filter(state='pending',job__state='review',job__step='identity_review',
        job__location__role='raw',job__location__root=scope[1],
        job__location__present=True,
        job__generation=F('job__location__generation'),job__signature=F('job__location__signature'),
        job__albumobservation__album=key).exclude(job__result__has_key='manual_return').order_by('pk')
    if lock:
        cases=cases.select_for_update(of=('self','job','job__albumobservation'))
    rows=list(cases.select_related('job__albumobservation').only('pk','job_id','job__id',
        'job__albumobservation__evidence').annotate(current_audio=F('job__location__asset__sha256'))[:65])
    if not 2<=len(rows)<=64:
        return []
    if Edition.objects.filter(album_id=base.album_id,provenance__extended_from=str(base.pk)).exists():
        return []
    summary=totals(base)
    start=summary['total']
    if not summary['ready'] or len(summary['discs'])!=1 or summary['audio']!=start:
        return []
    entries={}
    audio=set()
    titles=set()
    totals_seen=set()
    for case in rows:
        obs=case.job.albumobservation.evidence
        if not isinstance(obs,dict):
            return []
        number=obs.get('tag_position','')
        if not isinstance(number,str) or not number.isascii() or not number.isdigit() or len(number)>5:
            continue
        position=int(number)
        if position<=start:
            continue
        title=safe_display(obs.get('tag_title'))
        artist=safe_display(obs.get('tag_artist'))
        if (not case.current_audio or obs.get('file')!=case.current_audio or position>65535 or position in entries or obs.get('tag_disc') not in ('','1')
                or obs.get('disc_total') not in ('','1') or obs.get('tag_conflict') or obs.get('conflicting_totals')
                or obs.get('tag_album')!=album or matching.discovery_text(obs.get('tag_albumartist'))!=credit
                or not title or not artist or len(title)>512 or len(artist)>512 or not obs.get('audio')
                or obs['audio'] in audio or matching.discovery_text(title) in titles):
            return []
        if obs.get('tag_total'):
            totals_seen.add(obs['tag_total'])
        audio.add(obs['audio'])
        titles.add(matching.discovery_text(title))
        entries[position]=dict(position=position,title=title,artist=artist,review=str(case.pk))
    if len(entries)<2 or sorted(entries)!=list(range(start+1,start+1+len(entries))):
        return []
    if totals_seen and totals_seen!={str(max(entries))}:
        return []
    if any(matching.discovery_text(title) in titles for title in
           Track.objects.filter(edition=base).values_list('title',flat=True).iterator()):
        return []
    return [entries[i] for i in sorted(entries)]


def append(draft, extra, audit):
    from .local_editions import placement
    for row in extra:
        data=dict(title=row['title'],artist=row['artist'],position=row['position'],disc=1,
                  performer='',recording=None,recording_title=row['title'])
        placement(draft,data,{**audit,'proposed_from_review':row['review']},save=True)


def for_review(review,tags):
    """Only advertise one unambiguous provider source."""
    album,artist=tags.get('album'),tags.get('albumartist')
    if not album or not artist or len(album)!=1 or len(artist)!=1:
        return
    editions=list(Edition.objects.filter(local_state='',title__iexact=album[0],
        album_artist_credit__iexact=artist[0],album__merged_into=None).order_by('pk')[:3])
    if len(editions)!=1:
        return
    base=editions[0]
    extra=proposal(base)
    if any(row['review']==str(review.pk) for row in extra):
        return dict(source=base.pk,count=len(extra))
