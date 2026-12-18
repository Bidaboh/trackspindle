"""Presentation of recorded placement evidence. Never used to select a winner."""
from urllib.parse import urlsplit
from . import identity, matching, metadata_fields, tag_adapter

FIELDS = {
    'title':'Title', 'artist':'Track artist', 'album':'Album', 'albumartist':'Album artist',
    'date':'Release date', 'releasecountry':'Country', 'discnumber':'Disc', 'tracknumber':'Track',
}
METHODS = {'exact_bytes':'Identical file bytes', 'exact_pcm':'Identical decoded audio',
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
            if key in tag_adapter.NORMALIZED_FIELDS and isinstance(values,list) and values
            and all(metadata_fields.safe_display(v) for v in values)}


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
        elif len(set(values)) != 1 or matching.compare_tag(key, values[0], proposed) is not True:
            status = 'Different'
            conflicts.append(label)
        else:
            status = 'Matches'
        visible=values if all(metadata_fields.safe_display(v) for v in values) else ['Withheld']
        fields.append((label, visible, candidate.visible_text.get(key), status))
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
    candidate.agreements = sum(s == 'Matches' for _,_,_,s in fields)
    candidate.identifier_matches = identifiers
    candidate.origin = METHODS.get(evidence.get('method'),
        'Local catalog' if evidence.get('local_track_id') else 'MusicBrainz')
