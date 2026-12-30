"""Descriptive groups for the background collector. No tag or provider requests."""
from collections import Counter
from datetime import timezone as utc
from uuid import uuid4

from django.db import connection
from django.db.models import Count, Q
from django.db.models.functions import TruncDate

from .metadata_fields import safe_text
from .models import AudioAsset, Edition, MetadataFact, Track


def leaders(qs, key):
    rows = qs.order_by().values(key).annotate(n=Count('*')).order_by('-n', key)[:10]
    return [[str(row[key]), row['n']] for row in rows]


def artists():
    tracks = Track.objects.exclude(edition__local_state='draft').filter(
        recording__artist__isnull=False, recording__artist__merged_into__isnull=True)
    editions = Edition.objects.exclude(local_state='draft').filter(
        album_artist__isnull=False, album_artist__merged_into__isnull=True)
    return {'artist_mix': {'placements': leaders(tracks, 'recording__artist_id'),
                           'editions': leaders(editions, 'album_artist_id')}}


# Use known track positions, not a maximum disc number or physical media guesses.
EDITION_MIX = """
WITH sizes AS (
    SELECT edition_id, count(*) AS n, count(DISTINCT disc) AS discs
    FROM native_track GROUP BY edition_id
), entries AS (
    SELECT CASE WHEN e.date ~ '^[0-9]{4}(-[0-9]{2}(-[0-9]{2})?)?$'
                       AND left(e.date,4) <> '0000' THEN left(e.date,4) ELSE 'Unknown' END AS yr,
           CASE WHEN upper(trim(e.country)) ~ '^[A-Z]{2}$'
                THEN upper(trim(e.country)) ELSE 'Unknown' END AS country,
           CASE WHEN discs IS NULL THEN 'No tracklist' WHEN discs = 1 THEN 'Single disc'
                ELSE 'Multiple discs' END AS layout,
           CASE WHEN n IS NULL THEN 'No tracklist' WHEN n = 1 THEN '1' WHEN n <= 5 THEN '2–5'
                WHEN n <= 10 THEN '6–10' WHEN n <= 15 THEN '11–15' WHEN n <= 20 THEN '16–20'
                WHEN n <= 30 THEN '21–30' ELSE '31+' END AS bucket
    FROM native_edition e LEFT JOIN sizes ON sizes.edition_id = e.id WHERE e.local_state <> 'draft'
)
SELECT yr, country, layout, bucket, count(*) FROM entries
GROUP BY GROUPING SETS ((yr), (country), (layout), (bucket))
"""


def editions():
    groups = {key: {} for key in ('years', 'countries', 'discs', 'sizes')}
    with connection.cursor() as cursor:
        cursor.execute(EDITION_MIX)
        for row in cursor:
            for key, name in zip(groups, row[:-1]):
                if name is not None:
                    groups[key][name] = row[-1]
    decades = Counter()
    for year, count in groups['years'].items():
        decades[year[:3] + '0s' if year.isdigit() else 'Unknown'] += count
    groups['decades'] = dict(decades)
    return {'edition_mix': groups}


# Choose a single selected fact per subject, respecting manual priority.
# A withheld winner suppresses fallback. A multi-valued fact contributes
# at most once per normalized label per placement (type: per edition).
FACTS = """
WITH facts AS (
    SELECT id, track_id, recording_id, edition_id, album_id, artist_id, manual,
           rights, "values" AS labels
    FROM native_metadatafact WHERE selected AND field = %s
), entries AS (
    {entries}
), candidates AS (
    {candidates}
), chosen AS (
    SELECT DISTINCT ON (subject) subject, labels, rights
    FROM candidates ORDER BY subject, manual DESC, priority, id
), buckets AS (
    SELECT row_number() OVER () AS bucket, labels, count(*) AS weight
    FROM chosen WHERE rights <> 'withheld' AND jsonb_typeof(labels) = 'array'
    GROUP BY labels
)
SELECT bucket, weight, item.value #>> '{{}}'
FROM buckets CROSS JOIN LATERAL jsonb_array_elements(labels) AS item(value)
WHERE jsonb_typeof(item.value) = 'string'
"""
GENRES = """
    SELECT t.id AS subject, t.id AS track_id, t.recording_id, t.edition_id, e.album_id,
           r.artist_id
    FROM native_track t JOIN native_edition e ON e.id=t.edition_id
    JOIN native_recording r ON r.id=t.recording_id WHERE e.local_state <> 'draft'
"""
TYPES = """
    SELECT id AS subject, id AS edition_id, album_id FROM native_edition WHERE local_state <> 'draft'
"""


def labels(field, entries, scopes):
    # Only fixed internal column names are interpolated.
    parts = [f'SELECT e.subject, f.labels, f.rights, f.manual, f.id, {i} AS priority '
             f'FROM entries e JOIN facts f ON f.{name}_id=e.{name}_id'
             for i, name in enumerate(scopes)]
    sql = FACTS.format(entries=entries, candidates=' UNION ALL '.join(parts))
    result = {'known': 0, 'rows': []}
    if not MetadataFact.objects.filter(selected=True, field=field).exists():
        return result
    # Keep Python's text acceptance and case folding. Spill distinct values
    # to this connection's temporary schema, including duplicates within a
    # single multi-valued fact. No vocabulary-sized collection in the worker.
    table='mm_labels_'+uuid4().hex
    with connection.cursor() as store:
        store.execute(f'CREATE TEMP TABLE {table} (bucket bigint, weight bigint, label text COLLATE "C") '
                      'ON COMMIT PRESERVE ROWS')
        try:
            with connection.chunked_cursor() as cursor:
                cursor.execute(sql,[field])
                while batch:=cursor.fetchmany(512):
                    accepted=[]
                    for bucket,weight,value in batch:
                        try:
                            name=safe_text(value).casefold()
                        except ValueError:
                            continue
                        if name!='unknown':
                            accepted.append((bucket,weight,name))
                    if accepted:
                        store.execute(f'INSERT INTO pg_temp.{table} SELECT * FROM '
                                      'unnest(%s::bigint[],%s::bigint[],%s::text[])',
                                      [list(column) for column in zip(*accepted)])
            # One vote per normalized label per subject. Count each nonempty
            # bucket's weight just once for the denominator, before LIMIT.
            store.execute(f"""
                WITH unique_labels AS (
                    SELECT DISTINCT bucket,weight,label FROM pg_temp.{table}
                ), votes AS (
                    SELECT label,weight,row_number() OVER (PARTITION BY bucket) AS ordinal
                    FROM unique_labels
                )
                SELECT label,sum(weight) AS total,
                       sum(sum(weight) FILTER (WHERE ordinal=1)) OVER () AS known
                FROM votes GROUP BY label ORDER BY total DESC,label LIMIT 20
            """)
            for name,count,known in store:
                result['known']=int(known)
                result['rows'].append([name,int(count)])
        finally:
            store.execute(f'DROP TABLE pg_temp.{table}')
    return result


def genres():
    return {'genres': labels('genre', GENRES, ('track', 'recording', 'edition', 'album', 'artist'))}


def types():
    return {'release_types': labels('releasetype', TYPES, ('edition', 'album'))}


def registrations():
    # Registration counts describe records still in the catalog. They never
    # supply missing daily observations or pretend to measure historical stock.
    days = {}
    unknown = 0
    editions = Edition.objects.annotate(day=TruncDate('added_at', tzinfo=utc.utc)).values('day').annotate(
        n=Count('*'), inferred=Count('pk', filter=Q(added_at_inferred=True))).order_by()
    for row in editions:
        if row['day'] is None:
            unknown += row['n']
        else:
            days[row['day'].isoformat()] = [row['n'], row['inferred'], 0]
    assets = AudioAsset.objects.annotate(day=TruncDate('created_at', tzinfo=utc.utc)).values('day').annotate(
        n=Count('*')).order_by()
    for row in assets:
        days.setdefault(row['day'].isoformat(), [0, 0, 0])[2] = row['n']
    return {'calendar': {'days': days, 'unknown': unknown}}
