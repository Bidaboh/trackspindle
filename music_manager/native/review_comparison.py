"""Presentation of recorded placement evidence. Never used to select a winner."""
from urllib.parse import urlsplit

from django.db.models import Case, Count, F, Q, When, Window
from django.db.models.functions import RowNumber

from . import identity, matching, metadata_fields, tag_adapter

FIELDS = {
    'title':'Title', 'artist':'Track artist', 'album':'Album', 'albumartist':'Album artist',
    'date':'Release date', 'releasecountry':'Country', 'discnumber':'Disc', 'tracknumber':'Track',
}
METHODS = {'approved_association':'Saved suggestion','catalog_lookup':'Established catalog tracklist','catalog_consensus':'Catalog consensus', 'exact_bytes':'Identical file bytes', 'exact_pcm':'Identical decoded audio',
           'acoustic':'Acoustic similarity', 'manual_catalog':'Manual catalog search', 'manual_local':'Approved manual placement'}


def release_uuid(value):
    if not value:
        return None
    if '://' in value:
        url = urlsplit(value)
        parts = url.path.strip('/').split('/')
        if (url.scheme not in ('http','https') or url.netloc.lower() not in ('musicbrainz.org','www.musicbrainz.org')
                or len(parts) != 2 or parts[0] != 'release'):
            raise ValueError('Use a MusicBrainz release link, not a recording or release group.')
        value = parts[1]
    try:
        return identity.valid_id(value)
    except ValueError:
        raise ValueError('Enter a release UUID or a musicbrainz.org/release/ link.') from None


def visible_tags(analysis):
    tags=analysis.get('tags') or {}
    if not isinstance(tags,dict):return {}
    return {key:values for key,values in tags.items()
            if (key in tag_adapter.NORMALIZED_FIELDS or key in {
                'movement','work','work_id','conductor','composer','originalyear','compilation',
                'edition_version','language','alternatealbum','discsubtitle','acoustid_id','media'}) and isinstance(values,list) and values
            and all(metadata_fields.safe_display(v) for v in values)}


def rejected_releases(payload):
    if not isinstance(payload,dict) or not isinstance(payload.get('rejected_releases'),list):
        return []
    return [{'release_id':row['release_id'],'reason':row['reason']}
            for row in payload['rejected_releases']
            if isinstance(row,dict) and identity.valid_external_id(row.get('release_id'))
            and isinstance(row.get('reason'),str) and row['reason'] in identity.REJECTION_REASONS]


def local_summary(payload):
    if not isinstance(payload,dict):return {}
    hints=payload.get('filename') or {}
    labels={'title_hint':'Title','artist_hint':'Artist','album_hint':'Album',
            'albumartist_hint':'Album artist','year_hint':'Year','disc_hint':'Disc','track_hint':'Track'}
    result={label:len(payload[key]) for key,label in (
        ('pcm_matches','Decoded audio matches'),('acoustic_matches','Acoustic matches'),
        ('catalog_matches','Catalog candidates')) if isinstance(payload.get(key),list)}
    if isinstance(hints,dict):
        for key,label in labels.items():
            value=metadata_fields.safe_display(hints.get(key))
            if value:result[label+' hint']=value
    return result


def explain(candidate, analysis, scores):
    evidence = candidate.evidence
    mid=evidence.get('recording_id') or evidence.get('evidence_recording_id')
    candidate.acoustic_score=scores.get(mid)
    tags = analysis.get('tags') or {}
    text = evidence.get('text') or {}
    candidate.visible_text={key:metadata_fields.safe_display(value) or 'Withheld'
                            for key,value in text.items() if key in FIELDS and value}
    fields = []
    conflicts = []
    for key, label in FIELDS.items():
        values = tags.get(key) or []
        proposed = text.get(key)
        if not values or not proposed:
            status = 'Missing evidence'
        elif key == 'album' and evidence.get('type_alias') and len(set(values)) == 1:
            status = 'Matches release type'
        elif len(set(values)) != 1 or matching.compare_tag(key, values[0], proposed) is not True:
            status = 'Different'
            conflicts.append(label)
        else:
            status = 'Matches'
        visible=values if all(metadata_fields.safe_display(v) for v in values) else ['Withheld']
        fields.append((label, visible, candidate.visible_text.get(key), status))
    if evidence.get('totals_conflict'):
        conflicts.append('Disc or track total')
    if evidence.get('recording_conflict'):
        conflicts.append('AcoustID recording')
    if evidence.get('assignment_tied'):
        conflicts.append('Equally supported assignments')
    if evidence.get('title_relation')=='version difference':
        conflicts.append('Version descriptions')
    for field,status in evidence.get('identifiers',{}).items():
        if status=='different':
            conflicts.append(field.capitalize())
    if evidence.get('id_conflict'):
        conflicts.append('MusicBrainz identifiers')
    if evidence.get('conflicting_tags'):
        conflicts.append('Multiple tag values or invalid identifiers')
    delta = evidence.get('duration_delta_ms')
    technical = analysis.get('technical') or {}
    duration = technical.get('duration_ms') or float(technical.get('duration') or 0)*1000
    # Legacy provider rows subtracted zero when the provider lacked a duration.
    if not duration or ('matched_fields' not in evidence and not evidence.get('local_track_id') and delta == duration):
        delta = None
    if delta is not None and delta > 2000:
        conflicts.append('Duration differs by more than two seconds')
    identifiers = [label for key,label in (('edition_match','release'),('recording_match','recording'),
                   ('placement_match','release track')) if evidence.get(key)]
    if not identifiers and evidence.get('explicit_ids'):
        identifiers.append('recording or release track')
    candidate.comparison = fields
    candidate.conflicts = conflicts
    candidate.delta = delta
    candidate.agreements = sum(s in ('Matches','Matches release type') for _,_,_,s in fields)
    if evidence.get('association'):
        identifiers.append('saved suggestion')
    if evidence.get('same_cover'):
        identifiers.append('same cover bytes (supplementary)')
    candidate.identifier_matches = identifiers
    candidate.origin = METHODS.get(evidence.get('method'),
        'Local catalog' if evidence.get('local_track_id') else 'MusicBrainz')


# Never infer a placement from title, recording alone or a mapped edition.
RANKING = (F('score').desc(nulls_last=True), 'pk')
LOCAL_KEYS = ('edition_uuid', 'local_track_id', 'recording_uuid')
PROVIDER_KEYS = ('release_id', 'track_id', 'recording_id')
POSITIONS = ('disc', 'position')
UUID_PATTERN = r'^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$'


def grouped_candidates(choices):
    """Keep one actual ranked row per complete placement before paging."""

    def complete(keys):
        return Q(**{'evidence__' + key + '__regex': UUID_PATTERN for key in keys})

    local = Q(evidence__has_key='local_track_id')
    complete_id = (local & complete(LOCAL_KEYS)) | (~local & complete(PROVIDER_KEYS))
    positioned = Q(evidence__disc__regex=r'^[1-9][0-9]*$', evidence__position__regex=r'^[1-9][0-9]*$')
    # Incomplete historical evidence stays separate. JSON keys preserve the
    # distinction between providers and local IDs, even for mapped albums.
    partition = [Case(When(complete_id & positioned, then=None), default=F('pk'))]
    partition.extend(F('evidence__' + key) for key in LOCAL_KEYS + PROVIDER_KEYS + POSITIONS)
    return choices.annotate(
        placement_rank=Window(RowNumber(), partition_by=partition, order_by=RANKING),
        suggestion_count=Window(Count('pk'), partition_by=partition),
    ).filter(placement_rank=1)


def candidate_id(value):
    if value and value.isascii() and value.isdigit() and len(value) <= 19 and 0 < int(value) < 2**63:
        return int(value)
    return None


def browse(choices, params):
    """Apply filters inside the active lookup. Expand evidence only within this review."""
    source = params.get('source')
    if source in ('local', 'mb'):
        choices = choices.filter(evidence__has_key='local_track_id') if source == 'local' else choices.exclude(
            evidence__has_key='local_track_id')
    for key in POSITIONS:
        number = params.get(key, '')
        if number:
            if not number.isascii() or not number.isdigit() or len(number) > 9 or not int(number):
                return choices.none()
            choices = choices.filter(**{'evidence__' + key: int(number)})
    year = params.get('year', '')
    if year:
        if len(year) != 4 or not year.isascii() or not year.isdigit():
            return choices.none()
        choices = choices.filter(evidence__text__date__startswith=year)
    country = params.get('country', '').strip()
    if country:
        if len(country) > 3 or not country.isascii() or not country.isalpha():
            return choices.none()
        choices = choices.filter(evidence__text__releasecountry__iexact=country)
    if params.get('records'):
        anchor = choices.filter(pk=candidate_id(params['records'])).first()
        if not anchor:
            return choices.none()
        evidence = anchor.evidence
        keys = LOCAL_KEYS if 'local_track_id' in evidence else PROVIDER_KEYS
        if not all(identity.valid_external_id(evidence.get(key)) for key in keys):
            return choices.filter(pk=anchor.pk)
        for key in LOCAL_KEYS + PROVIDER_KEYS + POSITIONS:
            if key in evidence:
                choices = choices.filter(**{'evidence__' + key: evidence[key]})
            else:
                choices = choices.exclude(evidence__has_key=key)
        return choices
    return grouped_candidates(choices)


def pair_fields(left, right):
    """Compare only display-safe values. Missing and withheld data cannot agree."""
    def fields(candidate):
        evidence = candidate.evidence
        local = bool(evidence.get('local_track_id'))
        yield 'Source', candidate.origin
        manual = evidence.get('manual_lookup')
        yield 'Manual lookup', None if manual is None else ('Yes' if manual else 'No')
        for key, label in FIELDS.items():
            if key not in ('discnumber', 'tracknumber'):
                yield label, candidate.visible_text.get(key)
        yield 'Disc', evidence.get('disc')
        yield 'Track', evidence.get('position')
        yield 'MusicBrainz release', evidence.get('release_id')
        yield 'MusicBrainz track', evidence.get('track_id')
        yield 'Local edition', evidence.get('edition_uuid')
        yield 'Local track', evidence.get('local_track_id')
        yield 'MusicBrainz recording', evidence.get('evidence_recording_id' if local else 'recording_id')
        yield 'Local recording', evidence.get('recording_uuid')
        yield 'Duration gap (ms)', candidate.delta
        yield 'Rank score', candidate.score
        yield 'Matching IDs', ', '.join(candidate.identifier_matches)
        yield 'Conflicts with file', ', '.join(candidate.conflicts)
        yield 'Filename differences', ', '.join(str(field) for field in evidence.get('filename_conflicts') or [])
        yield 'AcoustID score', candidate.acoustic_score
        yield 'Acoustic similarity', evidence.get('similarity')

    for (label, a), (_, b) in zip(fields(left), fields(right)):
        missing = (None, '', 'Withheld')
        if a == '':
            a = None
        if b == '':
            b = None
        if a is None and b is None:
            continue
        yield label, a, b, a not in missing and b not in missing and a != b
