"""Presentation of recorded placement evidence. Never used to select a winner."""
from collections import Counter
import re
from urllib.parse import urlsplit

from django.db.models import Case, Count, F, Func, Max, Q, When, Window
from django.db.models.functions import RowNumber

from . import identity, matching, metadata_fields, tag_adapter

FIELDS = {
    'title':'Title', 'artist':'Track artist', 'album':'Album', 'albumartist':'Album artist',
    'date':'Release date', 'releasecountry':'Country', 'discnumber':'Disc', 'tracknumber':'Track',
}
METHODS = {'approved_association':'Saved suggestion','catalog_lookup':'Established catalog tracklist','catalog_consensus':'Catalog consensus', 'exact_bytes':'Identical file bytes', 'exact_pcm':'Identical decoded audio',
           'retained_acoustic':'Acoustic match to a retained position',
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
                'edition_version','language','alternatealbum','discsubtitle','acoustid_id','media','barcode'}) and isinstance(values,list) and values
            and all(metadata_fields.safe_display(v) for v in values)}


def field_label(key):
    spec = metadata_fields.FIELDS.get(key)
    if spec:
        return {'lossless_check': 'Lossless check', 'tracktotal': 'Total tracks on disc'}.get(key, spec.label)
    return {'work_id': 'Work ID', 'edition_version': 'Edition version',
            'alternatealbum': 'Alternate album', 'label and number': 'Label and catalog number',
            'movement': 'Movement'}.get(key, key.replace('_', ' '))


def tag_rows(visible):
    for key, values in visible.items():
        yield key, field_label(key), values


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


# Use the highest ranked recorded suggestion for triage only. Actual decisions
# continue to consider every placement, including ties and conflicting claims.
TOPICS = {'version':'Version or arrangement', 'position':'Disc or track position',
          'edition':'Edition or identifiers', 'album':'Album title', 'title':'Track title',
          'timing':'Duration', 'multiple':'Competing placements', 'missing':'No candidates',
          'gaps':'Missing comparison evidence', 'unverified':'Unverified evidence',
          'quality':'Audio quality', 'other':'Other evidence'}


def topic_expression():
    from django.db.models import CharField, OuterRef, Subquery, Value
    from django.db.models.functions import Coalesce
    from .models import ReviewCandidate
    def differs(*keys):
        condition = Q()
        local = Q()
        for key in keys:
            condition |= (Q(evidence__mismatches__contains=[key]) | Q(evidence__conflicts__contains=[key])
                          | Q(evidence__original_mismatches__contains=[key]))
            local |= Q(**{'evidence__local_comparison__'+key:'different'})
        return (condition & ~catalog) | (catalog & local)
    catalog=Q(evidence__has_key='local_track_id')
    # Legacy catalog conflicts also meant missing or inconclusive evidence.
    # Keep these out of disagreement filters unless the distinction was saved.
    def catalog_state(state):
        from django.db.models import BooleanField
        def has_value(field):
            return Q(Func(F('evidence'),Value(f'$."{field}".* ? (@ == "{state}")'),
                          template='jsonb_path_exists(%(expressions)s::jsonpath)',output_field=BooleanField()))
        return has_value('local_comparison') | has_value('identifiers')
    legacy=catalog & ~Q(evidence__has_key='local_comparison')
    legacy_missing=Q()
    for key in FIELDS:
        legacy_missing |= (Q(evidence__conflicts__contains=[key]) &
                           Q(**{'evidence__text__'+key:''}))
    for key,mapping in (('musicbrainz_albumid','catalog_releases'),('musicbrainz_releasetrackid','catalog_tracks')):
        legacy_missing |= (Q(evidence__conflicts__contains=[key]) &
                           Q(**{'evidence__'+mapping:[]}))
    classification = Case(
        When(Q(evidence__title_relation='version difference') | Q(evidence__version_conflict=True),then=Value('version')),
        When(Q(evidence__totals_conflict=True) | differs('discnumber','tracknumber'),then=Value('position')),
        When(Q(evidence__track_isrc_conflict=True) |
             (~catalog & (Q(evidence__id_conflict=True) | Q(evidence__code_conflict=True))) |
             differs('date','releasecountry','albumartist',*MB_FIELDS),then=Value('edition')),
        When(differs('album'),then=Value('album')),
        When(differs('title'),then=Value('title')),
        When(evidence__outside_tolerance=True,then=Value('timing')),
        When(evidence__assignment_tied=True,then=Value('multiple')),
        When(catalog & catalog_state('different'),then=Value('edition')),
        When(catalog & (catalog_state('unverified') | catalog_state('partial') |
             Q(evidence__code_conflict=True)),then=Value('unverified')),
        When((catalog & catalog_state('missing')) | (legacy & legacy_missing),then=Value('gaps')),
        When(legacy &
             (Q(evidence__id_conflict=True) | Q(evidence__conflicts__0__isnull=False)),then=Value('unverified')),
        default=Value('other'),output_field=CharField())
    best = ReviewCandidate.objects.filter(review_id=OuterRef('pk')).order_by(*RANKING)
    return Case(
        When(Q(job__step='quality_review') | Q(reason__startswith='Quality'),then=Value('quality')),
        When(Q(reason__icontains='placements fit') | Q(reason__icontains='competing placements'),then=Value('multiple')),
        default=Coalesce(Subquery(best.annotate(topic=classification).values('topic')[:1]),
                         Value('missing')),output_field=CharField())


MB_FIELDS = {
    'musicbrainz_albumid': 'MusicBrainz release',
    'musicbrainz_recordingid': 'MusicBrainz recording',
    'musicbrainz_releasetrackid': 'MusicBrainz release track',
    'musicbrainz_trackid': 'MusicBrainz track',
}


def local_states(evidence,tags):
    from .local_identity import comparison_states
    saved=evidence.get('local_comparison')
    if isinstance(saved,dict):
        return saved
    return comparison_states(evidence,tags)


def identifier_disagreements(evidence, tags):
    """Use the saved comparison, never today's catalog or internal UUIDs."""
    def ids(values):
        if isinstance(values, str):
            values = [values]
        if not isinstance(values, (list, tuple)):
            return set()
        return {v.casefold() for v in values if isinstance(v, str) and v}

    if evidence.get('local_track_id'):
        states=local_states(evidence,tags)
        return [label for field,label in MB_FIELDS.items() if states.get(field)=='different']
    else:
        releases = ids([evidence.get('release_id')])
        recordings = ids([evidence.get('recording_id')])
        tracks = ids([evidence.get('track_id')])

    # Picard's track ID may identify the recording or the release track.
    # Incomplete historical mappings cannot prove which field disagreed.
    expected = {
        'musicbrainz_albumid': releases,
        'musicbrainz_recordingid': recordings,
        'musicbrainz_releasetrackid': tracks,
        'musicbrainz_trackid': tracks | recordings if tracks and recordings else set(),
    }
    return [label for field, label in MB_FIELDS.items()
            if expected[field] and ids(tags.get(field) or []) - expected[field]]


SHARED_BASIS = {
    'album':'Independent tracks on the same disc and recording durations support the tagged position.',
    'timing':'Recording durations were used for rivals without ISRCs.',
    'slot_mixed':'Separate edition positions distinguish some rivals. Recording durations were used for rivals without ISRCs.',
    'slot_disjoint':'The comparison used distinct edition positions and separate ISRC sets.',
    'disjoint':'The comparison used the tagged position and separate ISRC sets.',
}


def rival_comparison(row):
    if not isinstance(row,dict):
        return 'Comparison unavailable'
    relation=row.get('isrc')
    if relation=='Missing':
        difference=row.get('advantage_ms')
        if type(difference) in (int,float):
            return f'No ISRCs · tagged recording advantage {difference:g} ms'
        return 'No ISRCs · timing comparison unavailable'
    if relation=='Disjoint' and row.get('slot_excluded'):
        return 'Disjoint ISRCs · separate position on the tagged edition'
    return {'Disjoint':'Disjoint ISRCs','Overlapping':'Shared ISRCs','Exact':'Same ISRC set',
            'Invalid':'Invalid ISRC data'}.get(relation,'Comparison unavailable')


def shared_notes(evidence,analysis):
    """Never borrow another candidate's comparison or infer an old resolution."""
    proof=(analysis.get('album_context') or {}).get('acoustic_comparison') or {}
    selected=evidence.get('recording_id')
    same=bool(selected and proof.get('target')==selected and evidence.get('release_id')
              and proof.get('release')==evidence['release_id'] and evidence.get('track_id')
              and proof.get('track')==evidence['track_id'])
    basis=evidence.get('shared_basis') or (proof.get('basis') if same else None)
    yield SHARED_BASIS.get(basis,'The basis for this shared recording decision was not recorded.')
    rows=proof.get('rows') if same else None
    if (not isinstance(rows,dict) or selected not in rows or len(rows)<2 or
            (proof.get('basis') and proof['basis']!=basis)):
        yield 'Individual rival comparisons are unavailable for this placement.'
        return
    for mid,row in rows.items():
        if mid!=selected:
            label=mid if identity.valid_external_id(mid) else 'Unidentified recording'
            yield f'{label} · {rival_comparison(row)}'
    if any(mid not in rows for mid in proof.get('detail_status') or {}):
        yield 'Some rival comparisons are unavailable.'


def identifier_details(candidate, analysis):
    """Render only the source and comparisons saved at decision time."""
    evidence = candidate.evidence
    claims = analysis.get('identifiers') or {}
    multiple = claims.get('multiple') or []
    invalid = evidence.get('invalid_identifiers') or claims.get('invalid') or []
    statuses = evidence.get('identifiers') or {}
    saved = evidence.get('identifier_values') or {}
    local = bool(evidence.get('local_track_id'))
    track_isrc = evidence.get('track_isrc')
    visible = visible_tags(analysis)
    rows = []
    notes = []

    def display(values):
        return [metadata_fields.safe_display(v) or 'Withheld' for v in values if v]

    def add(key, other, result, *, label=None, catalog=False):
        source = visible.get(key, ['Withheld'] if (analysis.get('tags') or {}).get(key) else [])
        rows.append((label or field_label(key), source, display(other), result,
                     'Local catalog' if local or catalog else 'MusicBrainz'))

    for key in ('label', 'catalognumber', 'barcode', 'isrc'):
        status = statuses.get(key)
        if (key not in multiple and key not in invalid and key not in saved
                and not (key == 'isrc' and track_isrc and status)
                and status in (None, 'match') and not (
                    key in ('label', 'catalognumber') and 'pairs' in saved and key in visible)):
            continue
        other = saved.get(key, [])
        if key in ('label', 'catalognumber') and 'pairs' in saved:
            index = 0 if key == 'label' else 1
            other = list(dict.fromkeys(pair[index] for pair in saved['pairs']))
        result = {'partial': 'Only some values match', 'different': 'Different',
                  'missing': 'Missing evidence', 'multiple': 'Multiple values require review',
                  'unverified': 'Requires provider comparison', 'match': 'Matches'}.get(
                      status, 'Comparison unavailable')
        if key == 'isrc' and evidence.get('isrc_set_match'):
            result = 'Exact set match'
        elif key == 'isrc' and status == 'partial':
            result = 'Overlapping sets with extra or missing codes'
        if key == 'isrc' and local and track_isrc:
            if not other:
                result = 'None selected'
            elif not status:
                result = 'No ISRC in file'
            if evidence.get('catalog_isrc_manual'):
                result += ' · protected manual value'
        add(key, other, 'Invalid value present' if key in invalid else result,
            label='Recording ISRC' if key == 'isrc' and track_isrc else None)
    if track_isrc:
        result = {'Missing':'No track override', 'Exact':'Matches', 'Invalid':'Invalid comparison',
                  'Overlapping':'Only some codes match', 'Disjoint':'Different',
                  'No source':'No ISRC in file'}.get(track_isrc.get('relation'), 'Comparison unavailable')
        if track_isrc.get('manual'):
            result += ' · protected manual value'
        add('isrc', track_isrc.get('values', []), result, label='Track ISRC', catalog=True)
        if track_isrc.get('effective'):
            notes.append('The track ISRC takes priority over the recording ISRC for tag output.')
        elif track_isrc.get('superseded'):
            notes.append('The protected recording ISRC takes priority over the track ISRC.')
        elif track_isrc.get('manual'):
            notes.append('The manual track decision prevents ISRC output.')
        elif track_isrc.get('values'):
            notes.append('The track ISRC is restricted to the catalog.')
    for key in ('musicbrainz_artistid', 'musicbrainz_albumartistid', 'musicbrainz_releasegroupid'):
        if statuses.get(key) in ('different', 'missing'):
            add(key, saved.get(key, []), 'Different' if statuses[key] == 'different' else 'Missing evidence')
    if saved.get('pairs'):
        candidate.label_pairs = [display(pair) for pair in saved['pairs']]
    if statuses.get('label and number') == 'different':
        notes.append('The labels and catalog numbers appear separately, but the release does not link all of them.')
    elif statuses.get('label and number') == 'match':
        notes.append('The release links every supplied label and catalog number.')
    if 'barcode' in multiple:
        notes.append('Distinct barcodes require manual review.')
    if not local and evidence.get('shared_resolution'):
        notes.extend(shared_notes(evidence,analysis))
    if 'isrc' in multiple and not local:
        if evidence.get('isrc_set_match'):
            notes.append('Every ISRC matches the same MusicBrainz recording. Order and repeated codes do not matter.')
            if not evidence.get('shared_resolution') and not evidence.get('isrc_corroborated'):
                notes.append('The ISRC set alone cannot settle the acoustic recording comparison.')
        elif statuses.get('isrc') == 'multiple':
            notes.append('This earlier analysis required review of multiple ISRCs even when the lists agreed.')
        else:
            notes.append('The complete ISRC set could not be confirmed on one recording.')
    if local and evidence.get('catalog_isrc'):
        notes.append('Catalog ISRC comparison · ' + evidence['catalog_isrc'] +
                     (' · protected manual values' if evidence.get('catalog_isrc_manual') else ''))
    if local and multiple:
        notes.append('Local catalog fields alone cannot confirm multiple identifiers.')
    elif multiple and not saved:
        notes.append('The original provider values were not saved. Multiple values alone do not prove a mismatch.')
    if local:
        recordings=evidence.get('catalog_recordings') or [evidence.get('evidence_recording_id')]
        tracks=evidence.get('catalog_tracks') or []
        for key,values in (('musicbrainz_albumid',evidence.get('catalog_releases') or []),
                           ('musicbrainz_recordingid',recordings),
                           ('musicbrainz_releasetrackid',tracks),
                           ('musicbrainz_trackid',recordings+tracks)):
            status=candidate.local_states.get(key)
            if status:
                add(key,values,{'different':'Different','missing':'Missing evidence'}.get(status,'Unverified'))
    elif evidence.get('id_conflict'):
        for field, key in (
                ('musicbrainz_albumid', 'release_id'),
                ('musicbrainz_recordingid', 'recording_id'),
                ('musicbrainz_releasetrackid', 'track_id')):
            if field in visible:
                value = evidence.get(key) or []
                add(field, value if isinstance(value, list) else [value], 'Compare IDs')
        if 'musicbrainz_trackid' in visible:
            add('musicbrainz_trackid', [evidence.get('recording_id'),evidence.get('track_id')], 'Compare IDs')
    candidate.identifier_rows = rows
    candidate.identifier_notes = notes


def version_details(candidate, analysis):
    """Describe the saved decision without reclassifying historical evidence."""
    evidence = candidate.evidence
    sources = evidence.get('version_sources')
    legacy = not isinstance(sources, list)
    sources = [] if legacy else sources
    notes = []
    if legacy:
        notes.append('This earlier decision did not record which comparison triggered the warning. '
                     'The available values are shown below.')
    if 'tag' in sources:
        notes.append('The embedded title and placement describe different versions.')
    if 'filename' in sources:
        notes.append('The filename title and placement describe different versions.')
    difference = evidence.get('mix_difference')
    if difference=='extra_credit':
        notes.append({
            'corroborated':'The MusicBrainz remixer relationship explains the extra credit. Verify the version before approval.',
            'different':'The linked remixer does not explain the extra credit.',
            'multiple':'Multiple linked remixers prevent a unique credit match.',
            'delayed':'MusicBrainz deferred the remixer lookup.',
            'unavailable':'Remixer details could not be validated.',
            'missing':'No MusicBrainz remixer relationship was returned.',
        }.get(evidence.get('remixer_evidence'),'One title includes extra words before the same mix name. Confirm the remixer separately.'))
    elif difference=='mix_type':
        notes.append('Mix, remix and dub can refer to different recordings. Check the exact version.')
    elif difference=='mix_name':
        notes.append('The mix names differ. Verify both the remixer and the named version.')
    if evidence.get('remix_relation') in ('expanded credit','expanded initials'):
        notes.append('The remixer tag explains the expanded credit. Check the mix name, both durations and competing recordings.')
    elif evidence.get('remix_relation') == 'remix hyphen':
        notes.append('The same remixer appears with remix and re-mix. Check the credit, fingerprint and both durations.')
    elif evidence.get('remix_relation') == 'remixer word order':
        notes.append('The same embedded remixer appears before or after the remix label. '
                     'Compare the base title and recording evidence.')
    elif evidence.get('remix_credit'):
        notes.append('The same credit appears with different initials or mix terminology. ' +
                     ('The recording IDs, ISRC, fingerprint, timing and placement corroborate the wording.'
                      if evidence.get('remix_exception') else 'The saved comparison still requires review.'))
    elif evidence.get('remix_spelling'):
        if evidence.get('remix_exception'):
            notes.append('Only one letter differs in the mix name. The remixer credit, IDs, fingerprint, timing and tracklist support the same mix.')
        else:
            notes.append('The mix names differ by one letter. The evidence did not clear the version warning. Compare both titles before deciding.')
    elif evidence.get('remix_exception'):
        notes.append('The two remix names agree with the recording and placement IDs, fingerprint, ISRC evidence, timing and tracklist.')
    elif evidence.get('remix_alias'):
        notes.append('These may be alternate names for one remix. The analysis did not clear the version warning.')
    elif 'recording' in sources:
        notes.append('The original comparison flagged different version descriptions on the release track and recording.')
    if 'omission' in sources:
        notes.append('The filename omits the version shown in both the embedded title and placement. '
                     'This remains a filename difference.')
    if evidence.get('version_conflict'):
        notes.append('The embedded version tag conflicts with another version claim.')

    rows = []
    def add(label, value):
        if value:
            rows.append((label, metadata_fields.safe_display(value) or 'Withheld'))

    tags = analysis.get('tags') or {}
    for value in tags.get('title') or []:
        add('Embedded title', value)
    if evidence.get('version_conflict') or legacy:
        for value in tags.get('edition_version') or []:
            add('Embedded version', value)
    if legacy or 'filename' in sources or 'omission' in sources:
        hints = analysis.get('filename') or {}
        hint = hints.get('title_hint')
        add('Parsed filename title', hint)
        if legacy and metadata_fields.safe_display(hint):
            for phrase in hints.get('versions') or []:
                add('Saved filename description', phrase)
    local = bool(evidence.get('local_track_id'))
    add('Catalog track' if local else 'MusicBrainz release track', (evidence.get('text') or {}).get('title'))
    add('Catalog recording' if local else 'MusicBrainz recording', evidence.get('version_recording_title'))
    candidate.version_notes = notes
    candidate.version_rows = rows
    # Only split titles that passed the same privacy filter as the original rows.
    parsed = [(label, matching.mix_parts(value)) for label, value in rows
              if label not in ('Embedded version', 'Saved filename description')]
    if len(parsed) >= 2 and all(parts for _, parts in parsed):
        keys = ('base', 'credit', 'name', 'term')
        changed = {k for k in keys if len({p[k] for _, p in parsed}) > 1}
        candidate.mix_rows = [(label, [(parts[k] or '—', k in changed) for k in keys])
                              for label, parts in parsed]
        candidate.mix_differences = [label for k, label in zip(
            keys, ('base title', 'credit or wording', 'quoted name', 'mix type')) if k in changed]
        if not local:
            candidate.mix_hint = matching.remix_relation(
                candidate.visible_text.get('artist', ''), candidate.visible_text.get('title'),
                metadata_fields.safe_display(evidence.get('version_recording_title')) or '',
                tags.get('remixer'))


def explain(candidate, analysis, scores, *, details=True):
    evidence = candidate.evidence
    mid=evidence.get('recording_id') or evidence.get('evidence_recording_id')
    candidate.acoustic_score=scores.get(mid)
    tags = analysis.get('tags') or {}
    text = evidence.get('text') or {}
    credit = evidence.get('credit_comparison') or {}
    if details and credit:
        candidate.artist_source = credit.get('source_names') or visible_tags(analysis).get('artist', [])
        candidate.credit_status = credit.get('status')
    candidate.visible_text={key:metadata_fields.safe_display(value) or 'Withheld'
                            for key,value in text.items() if key in FIELDS and value}
    fields = []
    conflicts = []
    local=bool(evidence.get('local_track_id'))
    candidate.local_states=local_states(evidence,tags) if local else {}
    unresolved=[]
    missing=[]
    for key, label in FIELDS.items():
        values = tags.get(key) or []
        proposed = text.get(key)
        if not values or not proposed:
            status = 'Missing evidence'
        elif local and key in candidate.local_states:
            status = {'different':'Different','missing':'Missing evidence'}.get(candidate.local_states[key],'Unverified')
        elif key == 'artist' and credit.get('status') == 'equivalent':
            status = 'Equivalent credit'
        elif key == 'artist' and credit.get('status') == 'contradictory':
            status = 'Different'
        elif key == 'album' and evidence.get('type_alias') and len(set(values)) == 1:
            status = 'Matches release type'
        elif len(set(values)) != 1 or (key == 'artist' and credit.get('status') in ('partial','ambiguous')):
            status = 'Unverified'
        else:
            result=matching.compare_tag(key,values[0],proposed)
            status='Matches' if result is True else 'Different' if result is False else 'Unverified'
        if status=='Different':
            conflicts.append(label)
        visible=values if all(metadata_fields.safe_display(v) for v in values) else ['Withheld']
        fields.append((label, visible, candidate.visible_text.get(key), status))
    if evidence.get('totals_conflict'):
        conflicts.append('Disc or track total')
    if evidence.get('total_scope'):
        for key,label,count in (('tracktotal','Tracks on disc','track_count'),('disctotal','Discs','disc_count')):
            values = tags.get(key) or []
            proposed = evidence.get(count)
            if not values or not proposed:
                continue
            status = 'Matches' if all(matching.number_key(v)==str(proposed) for v in values) else 'Different'
            if key=='tracktotal' and evidence.get('total_scope')=='whole_release':
                status = 'Album total confirmed' if evidence.get('whole_release_total') else 'Album total only'
            fields.append((label,[metadata_fields.safe_display(v) or 'Withheld' for v in values],str(proposed),status))
    if evidence.get('recording_conflict'):
        conflicts.append('AcoustID recording')
    if evidence.get('track_isrc_conflict'):
        conflicts.append('Track ISRC')
    if evidence.get('assignment_tied'):
        conflicts.append('Equally supported assignments')
    if evidence.get('title_relation')=='version difference':
        conflicts.append('Version descriptions')
    for field,status in evidence.get('identifiers',{}).items():
        if status=='different':
            conflicts.append('Recording ISRC' if field == 'isrc' and evidence.get('track_isrc') else field_label(field))
        elif status in ('partial', 'multiple', 'unverified'):
            unresolved.append(field_label(field))
        elif status=='missing':
            missing.append(field_label(field))
    if local:
        for key,label in MB_FIELDS.items():
            status=candidate.local_states.get(key)
            if status=='missing':
                missing.append(label)
            elif status=='unverified':
                unresolved.append(label)
            elif status=='different':
                conflicts.append(label)
            elif key in (evidence.get('conflicts') or []) or key in (evidence.get('mismatches') or []):
                unresolved.append(label)
        if evidence.get('id_conflict') and not set(MB_FIELDS.values()).intersection(conflicts+missing+unresolved):
            unresolved.append('MusicBrainz identifiers')
    elif evidence.get('id_conflict'):
        conflicts.extend(identifier_disagreements(evidence,tags) or ['MusicBrainz identifiers'])
    if evidence.get('invalid_identifiers'):
        unresolved.append('Invalid identifier evidence')
    if evidence.get('conflicting_tags'):
        unresolved.append('Multiple tag values or invalid identifiers')
    delta = evidence.get('duration_delta_ms')
    technical = analysis.get('technical') or {}
    duration = technical.get('duration_ms') or float(technical.get('duration') or 0)*1000
    # Legacy provider rows subtracted zero when the provider lacked a duration.
    if not duration or ('matched_fields' not in evidence and not evidence.get('local_track_id') and delta == duration):
        delta = None
    if evidence.get('outside_tolerance') or ('outside_tolerance' not in evidence and delta is not None and delta > 2000):
        conflicts.append('Outside duration tolerance')
    if evidence.get('version_conflict'):
        conflicts.append('Embedded version')
    if evidence.get('code_conflict') and not (evidence.get('totals_conflict') or
            any(v in ('different', 'partial', 'multiple', 'unverified', 'missing')
                for v in evidence.get('identifiers',{}).values())):
        unresolved.append('Identifier evidence')
    for key in evidence.get('conflicts') or []:
        if isinstance(key,str) and key not in FIELDS and key not in MB_FIELDS:
            unresolved.append('Catalog evidence')
    conflicts = list(dict.fromkeys(conflicts))
    candidate.unverified_checks=list(dict.fromkeys(unresolved))
    candidate.unverified_fields=[name for name,_,_,status in fields if status=='Unverified']+candidate.unverified_checks
    candidate.unverified=len(candidate.unverified_fields)
    candidate.missing_checks=list(dict.fromkeys(missing))
    if delta is None:
        candidate.missing_checks.append('Duration')
    candidate.missing_fields=[name for name,_,_,status in fields if status=='Missing evidence']+candidate.missing_checks
    candidate.gaps=len(candidate.missing_fields)
    candidate.differences=len(conflicts)
    candidate.id_disagreement=bool(set(MB_FIELDS.values()).intersection(conflicts))
    candidate.assessment=dict(evidence.get('assessment') or {})
    if local:
        # The automatic gate labels absence a failed requirement. Present
        # the actual comparison without changing that saved gate or rank.
        for axis,keys in (('recording',('title','isrc')),('edition',('album','albumartist','date',
                           'releasecountry','label','catalognumber','barcode')),('position',('discnumber','tracknumber'))):
            if candidate.assessment.get(axis)!='different':
                continue
            if axis=='recording' and (evidence.get('recording_conflict') or evidence.get('track_isrc_conflict')
                    or evidence.get('version_conflict')
                    or evidence.get('title_relation')=='version difference'):
                continue
            if axis=='position' and evidence.get('totals_conflict'):
                continue
            states=[candidate.local_states.get(k) or evidence.get('identifiers',{}).get(k) for k in keys]
            if 'different' not in states:
                candidate.assessment[axis]='missing evidence' if 'missing' in states else 'unverified'
    basic = {label for label,_,_,status in fields if status=='Different'}
    # Diagnostic labels have no invented provider values. Keep missing facts
    # separate from positive contradictions and filename-only hints.
    candidate.extra_checks = [label for label in conflicts if label not in basic]
    if details:
        candidate.identifier_statuses = [(field_label(k), v) for k,v in evidence.get('identifiers', {}).items()]
        if (evidence.get('id_conflict') or evidence.get('shared_resolution') or evidence.get('code_conflict')
                or evidence.get('identifier_values') or evidence.get('track_isrc')
                or set(MB_FIELDS).intersection(candidate.local_states)
                or evidence.get('invalid_identifiers') or (analysis.get('identifiers') or {}).get('multiple')):
            identifier_details(candidate, analysis)
            candidate.identifier_checks = {
                'Conflicting identifier evidence', 'Invalid identifier evidence', 'MusicBrainz identifiers',
                'Label and catalog number', *MB_FIELDS.values(),
                *(row[0] for row in candidate.identifier_rows),
                *(row[0] + ' needs review' for row in candidate.identifier_rows),
            }
    from .identification_routes import descriptive_field
    candidate.description_field = evidence.get('description_field') or descriptive_field(evidence,tags)
    candidate.version_warning = 'Version descriptions' in conflicts or 'Embedded version' in conflicts
    if details and (candidate.version_warning or evidence.get('version_sources')):
        version_details(candidate, analysis)
    candidate.position_warning = bool({'Disc','Track','Disc or track total'} & set(conflicts))
    candidate.edition_warning = bool(candidate.id_disagreement or
                                     any(v=='different' for v in evidence.get('identifiers',{}).values())
                                     or {'Album','Country','Release date','Album artist'} & set(conflicts))
    candidate.recording_search = mid if identity.valid_external_id(mid) and not evidence.get('local_track_id') else ''
    identifiers = [label for key,label in (('edition_match','release'),('recording_match','recording'),
                   ('placement_match','release track')) if evidence.get(key)]
    if not identifiers and evidence.get('explicit_ids'):
        identifiers.append('recording or release track')
    candidate.comparison = fields
    candidate.conflicts = conflicts
    candidate.delta = delta
    candidate.agreements = sum(s in ('Matches','Matches release type','Equivalent credit') for _,_,_,s in fields)
    if evidence.get('association'):
        identifiers.append('saved suggestion')
    if evidence.get('same_cover'):
        identifiers.append('same cover bytes (supplementary)')
    candidate.identifier_matches = identifiers
    candidate.mb_matches = sum(bool(evidence.get(key)) for key in
                               ('recording_match', 'placement_match', 'edition_match'))
    candidate.recording_support = bool(
        candidate.mb_matches == 3 and evidence.get('unique_acoustic')
        and not candidate.unverified
        and (candidate.acoustic_score or 0) >= .95 and (evidence.get('identifiers') or {}).get('isrc') == 'match'
        and not any(evidence.get(k) for k in ('id_conflict', 'recording_conflict', 'code_conflict', 'track_isrc_conflict',
                                              'outside_tolerance', 'conflicting_tags', 'version_conflict'))
        and delta is not None and delta <= 1000 and set(conflicts) <= {'Version descriptions'})
    candidate.origin = METHODS.get(evidence.get('method'),
        'Local catalog' if evidence.get('local_track_id') else 'MusicBrainz')


# Never infer a placement from title, recording alone or a mapped edition.
RANKING = (F('score').desc(nulls_last=True), 'pk')
LOCAL_KEYS = ('edition_uuid', 'local_track_id', 'recording_uuid')
PROVIDER_KEYS = ('release_id', 'track_id', 'recording_id')
POSITIONS = ('disc', 'position')
UUID_PATTERN = r'^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$'


PLACEMENT_KEYS = LOCAL_KEYS + PROVIDER_KEYS + POSITIONS
_ABSENT = object()


def placement_key(evidence):
    """Mirror the window partition, including absent versus JSON null."""
    if not isinstance(evidence, dict):
        return None
    required = LOCAL_KEYS if 'local_track_id' in evidence else PROVIDER_KEYS
    if not all(identity.valid_external_id(evidence.get(key)) for key in required):
        return None
    if not all(re.fullmatch(r'[1-9][0-9]*', str(evidence.get(k))) for k in POSITIONS):
        return None
    link = evidence.get('provider_link')
    if isinstance(link, dict) and required == LOCAL_KEYS and all(
            re.fullmatch(UUID_PATTERN, str(link.get(k, ''))) for k in PROVIDER_KEYS):
        evidence = {**link, **{k:evidence[k] for k in POSITIONS}}
    values = tuple(evidence.get(k, _ABSENT) for k in PLACEMENT_KEYS)
    if any(isinstance(value, (dict, list)) for value in values):
        return None
    return values


def competition_rows(analysis, result):
    from .identification_routes import explicit_recording
    proof = (analysis.get('album_context') or {}).get('acoustic_comparison') or {}
    deltas = [r['delta'] for r in proof.get('rows', {}).values() if r.get('delta') is not None]
    closest = min(deltas, default=None)
    for mid, score in result['hits'].items():
        row = proof.get('rows', {}).get(mid, {})
        yield dict(mid=mid, score=score, top=mid in result['top'],
                   embedded=explicit_recording(analysis.get('tags') or {}, mid),
                   mapped=mid in proof.get('mapped', []),
                   slots=proof.get('slots', {}).get(mid, []), compared='slots' in proof,
                   closest=closest is not None and row.get('delta') == closest,
                   excluded=bool(proof.get('resolved') and mid != proof.get('target') and row.get('isrc') == 'Disjoint'),
                   assessment=acoustic_assessment(proof, mid, row),
                   **row)


def acoustic_assessment(proof, mid, row):
    if not row:
        return 'Incomplete comparison'
    if mid == proof.get('target'):
        if proof.get('resolved'):
            return 'Strong recording support'
        return 'Tagged recording' if row.get('isrc') != 'Exact' else 'Tagged recording · exact ISRCs'
    return rival_comparison(row)


def check_state(result):
    if result in ('Confirmed', 'Matches', 'Assigned', 'Within tolerance', 'Exact set',
                  'Resolved by independent evidence', 'Unique'):
        return 'Passed'
    if result in ('Outside tolerance', 'Conflicting', 'Tied'):
        return 'Failed'
    if result.startswith('Waiting'):
        return 'Waiting'
    return 'Unresolved'


def automatic_checks(candidate, analysis, result):
    """Describe saved checks, without applying a newer policy to a historical review."""
    from . import acoustid, identification_routes
    e = candidate.evidence
    group = analysis.get('album_context') or {}
    mid = e.get('recording_id') or e.get('evidence_recording_id')
    kind = e.get('acoustic_class') or acoustid.classification(result, mid)
    candidate.acoustic_class = kind
    candidate.acoustic_mid = mid if mid in result['hits'] else ''
    candidate.blockers = []
    candidate.checks = []
    if e.get('manual_lookup') or e.get('method') in ('manual_catalog','manual_local'):
        return
    if e.get('isrc_set_match'):
        embedded = e.get('explicit_recording', identification_routes.explicit_recording(
            analysis.get('tags') or {}, mid))
        candidate.checks = [
            ('Recording ID', 'Confirmed' if embedded else 'Missing or ambiguous'),
            ('Release ID', 'Matches' if e.get('edition_match') else 'Unconfirmed'),
            ('Release-track ID', 'Matches' if e.get('placement_match') else 'Unconfirmed'),
            ('Recording ISRCs', 'Exact set'),
            ('Acoustic evidence', 'Resolved by independent evidence' if e.get('shared_resolution') else kind),
            ('Album assignment', 'Tied' if e.get('assignment_tied') else
             'Assigned' if e.get('joint_assignment') else
             'Waiting for acoustic resolution' if e.get('assignment_waiting') else 'Unconfirmed'),
            ('Duration', 'Unavailable' if candidate.delta is None else
             'Outside tolerance' if e.get('outside_tolerance') else 'Within tolerance')]
        if e.get('slot_check'):
            candidate.checks.append(('Tagged position', {
                'unopposed':'No competing file in this comparison. Check recording evidence separately.',
                'contested':'Another file claims or could fill this position.',
                'incompatible':'The tagged position lacks independent support.',
            }.get(e['slot_check'],'Unconfirmed')))
        candidate.checks = [(name, value, check_state(value)) for name, value in candidate.checks]
        proof = group.get('acoustic_comparison') or {}
        if (proof.get('target') == mid and proof.get('track') == e.get('track_id')
                and proof.get('release') == e.get('release_id')):
            selected = proof.get('rows', {}).get(mid, {})
            candidate.recording_delta = selected.get('delta')
            candidate.unknown_codes = len(proof.get('unknown_codes', []))
            candidate.only_slot = len(proof.get('slots', {}).get(mid, [])) == 1 and len(proof['slots']) == 1
            candidate.strong_slot = bool(proof.get('resolved') and embedded and e.get('edition_match') and e.get('placement_match')
                and selected.get('isrc') == 'Exact' and selected.get('artist_match')
                and selected.get('title_match') == 'same' and candidate.only_slot
                and not candidate.conflicts and not candidate.gaps and not candidate.unverified and not proof.get('catalog_conflict')
                and not e.get('filename_conflicts') and not e.get('outside_tolerance'))
        if (not e.get('isrc_corroborated') and not e.get('shared_resolution')
                and group.get('profile') not in ('custom','strict','review')):
            if not embedded:
                candidate.blockers.append('Confirm the embedded recording ID.')
            if result.get('policy_known') is False and result.get('enabled') is not False:
                candidate.blockers.append('The saved AcoustID settings are incomplete. The qualifying count is unavailable.')
            elif kind in ('Shared', 'Dominant'):
                issues = (proof.get('issues') if proof.get('target') == mid and
                          proof.get('track') == e.get('track_id') and proof.get('release') == e.get('release_id') else [])
                candidate.blockers.append(e.get('acoustic_block') or ' '.join(issues or []) or
                    f"{len(result['hits'])} recordings qualify. The fingerprint does not uniquely identify this recording.")
            elif kind == 'Conflicting':
                candidate.blockers.append('The proposed recording is outside the qualifying acoustic matches.')
            elif kind == 'Unavailable':
                candidate.blockers.append(e.get('acoustic_block') or 'No qualifying acoustic match was recorded.')
    if e.get('total_scope') == 'whole_release':
        candidate.checks.append(('Track count','Whole release confirmed' if e.get('whole_release_total')
                                 else 'Matches the album total only','Passed' if e.get('whole_release_total') else 'Unresolved'))
    if e.get('repeated_guest'):
        candidate.checks.append(('Guest credit','Recording repeats the credited guest','Passed'))
    if e.get('arrangement_suggestion'):
        candidate.blockers.append('Found using a shorter title. Confirm the arrangement and release manually.')
    reason = e.get('automatic_block')
    if (reason=='Unconfirmed edition or conflicting catalog evidence' and e.get('local_track_id')
            and not candidate.conflicts):
        reason='The edition or catalog evidence could not be confirmed.'
    if reason and reason not in candidate.blockers and (not candidate.blockers or not reason.startswith(('Multiple recordings qualify', 'The ISRC sets match'))):
        candidate.blockers.append(reason)
    if not reason:
        for key, message in (('id_conflict','Conflicting MusicBrainz identifiers' if candidate.id_disagreement
                              else 'MusicBrainz identifiers are missing or unverified.'),
                             ('recording_conflict','Acoustic recording conflict'),
                             ('outside_tolerance','Duration outside tolerance'),
                             ('assignment_tied','Tied album assignment'),
                             ('totals_conflict','Disc or track totals differ'),
                             ('invalid_identifiers','Invalid identifier values')):
            if e.get(key) and not (key == 'recording_conflict' and kind == 'Conflicting' and candidate.blockers):
                candidate.blockers.append(message)
        if e.get('version_conflict') or e.get('title_relation') == 'version difference':
            candidate.blockers.append('Version descriptions need review.')
        if e.get('identifier_disagreement', e.get('code_conflict') and not e.get('totals_conflict')):
            candidate.blockers.append('Catalog identifiers need provider comparison.' if e.get('local_track_id')
                                      else 'Unresolved recording or release identifiers.')
        if e.get('conflicting_tags'):
            candidate.blockers.append('The source contains competing tag claims.')
        if e.get('mismatches') and not e.get('id_conflict'):
            different=any(status=='Different' for _,_,_,status in candidate.comparison)
            candidate.blockers.append('Embedded fields disagree with this placement.' if different
                                      else 'Some embedded fields could not be confirmed.')
        if e.get('isrc_set_match') and group.get('profile') in ('custom','strict'):
            candidate.blockers.append('This profile requires review of multiple ISRCs.')
    if group.get('profile') == 'review' and not reason:
        candidate.blockers.append('Review everything requires a manual decision.')


def identification_summary(candidate, analysis):
    """Describe the inspected record only. Never change saved conflicts or rank."""
    evidence = candidate.evidence
    if candidate.blockers and not candidate.conflicts:
        label = candidate.blockers[0]
    elif evidence.get('remix_exception'):
        label = 'Corroborated remix spelling' if evidence.get('remix_spelling') else 'Corroborated remix names'
    elif (candidate.conflicts == ['Version descriptions'] and
          getattr(candidate, 'mix_hint', '') in ('initials', 'terminology', 'initials and terminology')):
        label = 'Check remixer ' + candidate.mix_hint
    elif candidate.conflicts == ['Version descriptions'] and (
            evidence.get('remix_spelling') or matching.remix_spelling(
                (evidence.get('text') or {}).get('title'), evidence.get('version_recording_title'),
                (analysis.get('tags') or {}).get('remixer'))):
        label = 'Possible spelling difference · check the mix name'
        if (not candidate.gaps and not candidate.unverified and evidence.get('unique_acoustic')
                and (candidate.acoustic_score or 0) >= .95 and evidence.get('recording_match')
                and evidence.get('edition_match') and evidence.get('placement_match')
                and evidence.get('joint_assignment') and not evidence.get('assignment_tied')
                and (evidence.get('identifiers') or {}).get('isrc') == 'match'
                and candidate.delta is not None and candidate.delta <= 1000):
            label = 'Strong recording support · check the mix spelling'
    elif candidate.conflicts:
        label = 'Check ' + ', '.join(candidate.conflicts)
    elif candidate.gaps or candidate.unverified:
        label = 'Incomplete comparison'
    elif (evidence.get('unique_acoustic') and evidence.get('recording_match')
          and evidence.get('edition_match') and evidence.get('placement_match')
          and evidence.get('joint_assignment') and not evidence.get('assignment_tied')
          and not evidence.get('review_only_tracklist') and not evidence.get('context_only')):
        label = 'Recording and placement supported'
    else:
        label = 'No direct field conflicts · confirm the edition'
    if candidate.gaps:
        label += f' · {candidate.gaps} evidence gap' + ('s' if candidate.gaps != 1 else '')
    if candidate.unverified:
        label += f' · {candidate.unverified} unverified'
    return label


def warning_labels(candidate):
    labels = {'Conflict · '+name for name in candidate.conflicts}
    labels.update('Unverified · '+name for name in candidate.unverified_fields)
    labels.update('Missing · '+name for name in candidate.missing_fields)
    for field in candidate.evidence.get('filename_conflicts') or []:
        if isinstance(field, str):
            labels.add('Filename · ' + FIELDS.get(field, 'Path evidence'))
    return labels


def summarize_conflicts(choices, visible, analysis, scores):
    """Stream siblings of visible placements, including those outside a lookup."""
    groups = {}
    track_ids = set()
    local_ids = set()
    displayed = {}
    origins = {}
    comparisons = {}
    for candidate in visible:
        key = placement_key(candidate.evidence)
        if key is None:
            continue
        displayed[candidate.pk] = candidate
        groups.setdefault(key, Counter())
        if 'local_track_id' in candidate.evidence:
            local_ids.add(candidate.evidence['local_track_id'])
            if candidate.evidence.get('provider_link'):
                track_ids.add(candidate.evidence['provider_link']['track_id'])
        else:
            track_ids.add(candidate.evidence['track_id'])
    if not groups:
        return

    # One review-scoped query for this page and its two comparison picks.
    # The track IDs narrow the read. Only a complete placement key can merge.
    subset = choices.filter(Q(evidence__local_track_id__in=list(local_ids)) |
                            Q(evidence__track_id__in=list(track_ids)) |
                            Q(evidence__provider_link__track_id__in=list(track_ids)))
    for row in subset.only('review_id', 'evidence').order_by().iterator(chunk_size=100):
        key = placement_key(row.evidence)
        if key not in groups:
            continue
        origin = 'Catalog recording' if row.evidence.get('local_track_id') else row.evidence.get('duration_source', 'MusicBrainz')
        origins.setdefault(key, {}).setdefault(origin, row.evidence.get('duration_delta_ms'))
        if row.evidence.get('catalog_isrc') or row.evidence.get('isrc_set_match'):
            bucket = comparisons.setdefault(key, {})
            snapshot = row.evidence.get('identifier_values')
            values = snapshot.get('isrc') if isinstance(snapshot, dict) else None
            if not isinstance(values, list):
                values = []
            codes = sorted({metadata_fields.safe_display(v) or 'Withheld' for v in values if isinstance(v, str)})
            source = 'Catalog' if row.evidence.get('local_track_id') else 'MusicBrainz'
            entry = (', '.join(codes) or 'Unavailable', row.evidence.get('catalog_isrc', 'Exact'),
                     bool(row.evidence.get('catalog_isrc_manual')))
            if source in bucket and bucket[source] != entry:
                entry = ('See individual records', 'Multiple comparisons', entry[2] or bucket[source][2])
            bucket[source] = entry
        peer = displayed.get(row.pk)
        if peer is None:
            try:
                explain(row, analysis, scores, details=False)
                labels = warning_labels(row)
            except (AttributeError, KeyError, TypeError, ValueError, OverflowError):
                # A malformed old sibling must not hide the usable placement.
                labels = {'Evidence could not be compared'}
        else:
            labels = warning_labels(peer)
        groups[key].update(labels)

    for candidate in visible:
        counts = groups.get(placement_key(candidate.evidence))
        sources = origins.get(placement_key(candidate.evidence), {})
        if len(sources) > 1 and 'Catalog recording' in sources:
            candidate.linked_sources = sources
            pair = comparisons.get(placement_key(candidate.evidence), {})
            if 'Catalog' in pair and 'MusicBrainz' in pair:
                candidate.source_codes = pair
                candidate.source_status = pair['Catalog'][1]
                candidate.source_conflict = candidate.source_status in ('Disjoint', 'Inconsistent')
                if candidate.source_conflict or candidate.source_status in ('Overlapping', 'Invalid', 'Multiple comparisons'):
                    candidate.strong_slot = False
        if not counts:
            continue
        own = warning_labels(candidate)
        candidate.other_conflicts = sorted(label for label, count in counts.items()
                                           if count > int(label in own))


def complete_placement():
    """Use the same completeness rule for counts and ranked rows."""
    def complete(keys):
        return Q(**{'evidence__' + key + '__regex': UUID_PATTERN for key in keys})

    local = Q(evidence__has_key='local_track_id')
    complete_id = (local & complete(LOCAL_KEYS)) | (~local & complete(PROVIDER_KEYS))
    positioned = Q(evidence__disc__regex=r'^[1-9][0-9]*$', evidence__position__regex=r'^[1-9][0-9]*$')
    return complete_id & positioned


def placement_columns():
    """Use the same saved relationship for pagination, counts and expansion."""
    linked = Q(evidence__has_key='local_track_id')
    for k in PROVIDER_KEYS:
        linked &= Q(**{'evidence__provider_link__' + k + '__regex': UUID_PATTERN})
    for k in LOCAL_KEYS:
        yield Case(When(linked, then=None), default=F('evidence__' + k))
    for k in PROVIDER_KEYS:
        yield Case(When(linked, then=F('evidence__provider_link__' + k)), default=F('evidence__' + k))
    for k in POSITIONS:
        yield F('evidence__' + k)


def candidate_counts(choices):
    """One grouped query for a review or the visible inbox page."""
    complete = complete_placement()
    # PostgreSQL ROW preserves JSON types, including absent versus explicit null.
    placement = Func(*placement_columns(), function='ROW')
    totals = choices.order_by().values('review_id').annotate(
        records=Count('pk'),
        revision=Max('pk'),
        identified=Count('pk', filter=complete),
        placements=Count(placement, distinct=True, filter=complete),
    )
    return {row['review_id']: {
        'records': row['records'], 'placements': row['placements'], 'revision': row['revision'],
        'incomplete': row['records'] - row['identified'],
    } for row in totals}


EMPTY_COUNTS = {'records': 0, 'placements': 0, 'incomplete': 0, 'revision': 0}


def grouped_candidates(choices):
    """Keep one actual ranked row per complete placement before paging."""
    # Incomplete and unlinked historical records preserve their original keys.
    partition = [Case(When(complete_placement(), then=None), default=F('pk'))]
    partition.extend(placement_columns())
    return choices.annotate(
        placement_rank=Window(RowNumber(), partition_by=partition, order_by=RANKING),
        suggestion_count=Window(Count('pk'), partition_by=partition),
    ).filter(placement_rank=1)


def candidate_id(value):
    if value and value.isascii() and value.isdigit() and len(value) <= 19 and 0 < int(value) < 2**63:
        return int(value)
    return None


def recording_rows(choices, recording):
    """Filter an existing candidate set without changing approval or rank."""
    return choices.filter(Q(evidence__recording_id=recording) |
                          Q(evidence__provider_link__recording_id=recording) |
                          Q(evidence__evidence_recording_id=recording))


def recording_focus(choices, analysis):
    context = analysis.get('album_context') or {}
    support = context.get('supported_recording') or context.get('provisional_recording')
    if not isinstance(support, dict) or not identity.valid_external_id(support.get('recording')):
        return None
    recording = support['recording']
    first = recording_rows(choices, recording).order_by(*RANKING).values('evidence__text').first()
    text = (first or {}).get('evidence__text') or {}
    return dict(id=recording, provisional=support.get('provisional') is True, available=bool(first), position=support.get('position') is True,
                reason=metadata_fields.safe_display(support.get('reason')),
                artist=metadata_fields.safe_display(text.get('artist')),
                title=metadata_fields.safe_display(text.get('title')))


def matching_records(choices, params):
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
        if placement_key(evidence) is None:
            return choices.filter(pk=anchor.pk)
        link = evidence.get('provider_link')
        if link or 'local_track_id' not in evidence:
            ids = link or {k:evidence[k] for k in PROVIDER_KEYS}
            provider = ~Q(evidence__has_key='local_track_id')
            for k in PROVIDER_KEYS:
                provider &= Q(**{'evidence__' + k:ids[k]})
            return choices.filter(provider | Q(evidence__provider_link=ids),
                                  evidence__disc=evidence['disc'], evidence__position=evidence['position'])
        for key in PLACEMENT_KEYS:
            if key in evidence:
                choices = choices.filter(**{'evidence__' + key: evidence[key]})
            else:
                choices = choices.exclude(evidence__has_key=key)
    return choices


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
        yield 'Missing evidence', ', '.join(candidate.missing_fields)
        yield 'Unverified evidence', ', '.join(candidate.unverified_fields)
        yield 'Other suggestions for this placement', ', '.join(getattr(candidate, 'other_conflicts', ()))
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
