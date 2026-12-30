"""One paced PostgreSQL read for edition and placement coverage."""
import hashlib
import json

from django.db import connection
from django.db.models import Case, Value, When


# A previous daily observation remains valid for the criteria in effect when
# recorded. Include the criteria in the scope without persisting root paths.
SOURCE_CRITERIA = 'publication-sources-v2'


def scope(config):
    # Identify the configured roots without copying paths into statistics.
    roots = [config['PRE_SHARE_DIRECTORY_PATH'], config['JELLYFIN_MUSIC_LIBRARY_DIRECTORY_PATH']]
    return hashlib.sha256(json.dumps([SOURCE_CRITERIA, *roots]).encode()).hexdigest()


# Match the stored album eligibility projection used by Albums. Collapse
# versions before joining tracks, then group by edition within the same
# statement snapshot. Rank is only a reporting category, never a source pick.
COVERAGE = """
WITH copies(track_id, category) AS (
    {eligible}
    UNION ALL
    SELECT track_id, 1 FROM native_location
    WHERE present AND track_id IS NOT NULL AND asset_id IS NOT NULL
      AND role = 'jellyfin' AND root = %s
), best AS (
    SELECT track_id, max(category) AS category FROM copies GROUP BY track_id
), editions AS (
    SELECT e.id, e.album_artist_id, e.local_state = 'draft' AS draft, count(t.id) AS expected,
           count(*) FILTER (WHERE b.category = 3) AS genuine,
           count(*) FILTER (WHERE b.category = 2) AS inconclusive,
           count(*) FILTER (WHERE b.category = 1) AS playback_only
    FROM native_edition e
    LEFT JOIN native_track t ON t.edition_id = e.id AND e.local_state <> 'draft'
    LEFT JOIN best b ON b.track_id = t.id
    GROUP BY e.id
), totals AS (
    SELECT *, genuine + inconclusive AS retained FROM editions
), leaders AS (
    SELECT album_artist_id, count(*) AS completed FROM totals
    WHERE expected > 0 AND retained = expected AND album_artist_id IS NOT NULL
    GROUP BY album_artist_id ORDER BY completed DESC, album_artist_id LIMIT 10
)
SELECT count(*) FILTER (WHERE draft) AS drafts,
       count(*) FILTER (WHERE NOT draft AND expected = 0) AS empty,
       count(*) FILTER (WHERE expected > 0 AND retained = expected) AS complete,
       count(*) FILTER (WHERE retained > 0 AND retained < expected) AS partial,
       count(*) FILTER (WHERE expected > 0 AND retained = 0) AS none_retained,
       count(*) FILTER (WHERE retained > 0 AND expected - retained BETWEEN 1 AND 2) AS nearly,
       coalesce(sum(genuine), 0) AS genuine,
       coalesce(sum(inconclusive), 0) AS inconclusive,
       coalesce(sum(playback_only), 0) AS playback_only,
       coalesce(sum(expected - retained - playback_only), 0) AS missing,
       (SELECT coalesce(json_agg(json_build_array(album_artist_id, completed)
          ORDER BY completed DESC, album_artist_id), '[]')::text FROM leaders) AS leaders
FROM totals
"""


def collect(config):
    from .publication import eligible_sources

    # Compile the same ORM predicate as Albums. Only the compiled SQL enters
    # the CTE text. Keep roots, JSON operands and other values parameterized.
    sources = eligible_sources(config).filter(track_id__isnull=False).order_by().annotate(
        category=Case(When(asset__quality__lossless__verified_genuine=True, then=Value(3)),
                      default=Value(2))
    ).values_list('track_id', 'category')
    eligible, params = sources.query.sql_with_params()
    with connection.cursor() as cursor:
        cursor.execute(COVERAGE.format(eligible=eligible), [*params, config['JELLYFIN_MUSIC_LIBRARY_DIRECTORY_PATH']])
        values = cursor.fetchone()
        counts = {column[0]: int(value) for column, value in zip(cursor.description, values[:-1])}
        counts['leaders'] = json.loads(values[-1])
    return {'coverage': {**counts, 'scope': scope(config)}}
