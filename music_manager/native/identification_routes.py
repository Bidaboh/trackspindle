"""Independent acceptance evidence. Rankings and filename hints alone cannot authorize."""
from . import matching


def recording_hits(config, data):
    if not config.get('IDENTIFY_ACOUSTID',True):
        return set()
    return {hit['recording_id'] for hit in data.get('acoustid',{}).get('matches',[])
            if hit['score']>=config.get('IDENTIFY_ACOUSTID_MIN',80)/100}


def corroboration(option):
    evidence=option['identifiers']
    audio=option.get('unique_acoustic') or option['recording_match'] or evidence.get('isrc')=='match'
    disc=any(evidence.get(k)=='match' for k in ('Disc ID','Sector table'))
    release=disc or evidence.get('barcode')=='match' or (
        evidence.get('label')==evidence.get('catalognumber')=='match')
    return bool(audio),bool(release),disc


def compatible(option):
    return (not option.get('conflicting_tags') and not option.get('id_conflict')
            and not option.get('mismatches') and not option.get('code_conflict')
            and not option.get('recording_conflict') and not option.get('outside_tolerance')
            and option.get('duration_delta_ms') is not None
            and option.get('title_relation')!='version difference'
            and not option.get('review_only_tracklist') and not option.get('assignment_tied')
            and bool(option['text']['albumartist']))


def route(option, existing, codes):
    if not compatible(option) or option['context_only'] or codes['invalid']:
        return ''
    # These are positive embedded comparisons only. A missing disc tag is
    # unambiguous on a one-medium release, never on a multi-disc release.
    fields=set(option['matched_fields'])
    placed='tracknumber' in fields and ('discnumber' in fields or option['single_medium'])
    if not placed or not option['joint_assignment']:
        return ''
    audio,release,disc=corroboration(option)
    named={'title','artist','album'} <= fields
    if option['edition_match'] and (named or (audio and 'album' in fields)):
        return 'Release ID and position'
    if disc and (audio or named):
        return 'Disc and position'
    if release and audio and 'album' in fields and fields.intersection(('title','artist')):
        return 'Recording and edition'
    if (named and audio and {'albumartist','date'}<=fields
            and existing['date']==option['text']['date'] and option['text']['date']):
        return 'Recording and metadata'
    return ''


def descriptive_field(option, tags):
    """A review hint, never authorization by itself. Works on prior evidence too."""
    differences = option.get('original_mismatches') or option.get('mismatches') or []
    if len(differences) != 1:
        return ''
    field = differences[0]
    values = tags.get(field) or []
    if (len(values) == 1 and matching.description_difference(
            field, values[0], option.get('text', {}).get(field))):
        return field
    return ''


def descriptive_route(option, tags, summary, codes, config):
    field = descriptive_field(option, tags)
    if (not field or config.get('IDENTIFY_PROFILE') not in ('balanced', 'permissive')
            or not all(option.get(k) for k in ('edition_match', 'recording_match',
                        'placement_match', 'unique_acoustic', 'joint_assignment'))
            or field == 'album' and option.get('title_relation') != 'same'
            or option.get('context_only') or option.get('recording_fallback')
            or option.get('manual_lookup') or codes['invalid'] or codes['multiple']
            or summary.get('context_limited') or summary.get('conflicts') or summary.get('incomplete')
            or option['identifiers'].get('isrc') != 'match'
            or not option['text']['date'] or not compatible(dict(option, mismatches=[]))
            or option['duration_delta_ms'] > 1000 or option.get('album_rank') != 1
            or option.get('assignment_margin',0) <= 0 or matching.version_conflict(tags,option['text']['title'])):
        return ''
    fields = set(option['matched_fields'])
    required = {'title', 'artist', 'album', 'albumartist', 'date', 'tracknumber'} - {field}
    if not required <= fields or not ('discnumber' in fields or option['single_medium']):
        return ''
    if set(option.get('filename_conflicts', ())) - {field}:
        return ''
    return field


def totals_conflict(tags, medium, release):
    for key,actual in (('tracktotal',len(medium['tracks'])),('disctotal',len(release['media']))):
        if any(matching.number_key(v)!=str(actual) for v in tags.get(key,[]) if v):
            return True
    return False
