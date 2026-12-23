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


def totals_conflict(tags, medium, release):
    for key,actual in (('tracktotal',len(medium['tracks'])),('disctotal',len(release['media']))):
        if any(matching.number_key(v)!=str(actual) for v in tags.get(key,[]) if v):
            return True
    return False
