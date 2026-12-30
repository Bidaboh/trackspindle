"""Selected supplementary metadata and immutable competing evidence.

Only curated, typed facts enter this store. Provider cache and original job
evidence remain separate. No new HTTP calls or file writes are made here.
"""
import hashlib
import json
import math
from django.db import transaction
from django.db.models import Q
from . import metadata_fields as fields, metadata_policy as policy
from .models import MetadataFact, Artist, Album, Edition, Recording, Track, AudioAsset, Work, Medium, MetadataLink, Event

SUBJECTS = {'artist': Artist, 'album': Album, 'edition': Edition,
            'recording': Recording, 'track': Track, 'asset': AudioAsset, 'work': Work, 'medium': Medium}


def scope_of(subject):
    for scope, model in SUBJECTS.items():
        if isinstance(subject, model) and subject.pk:
            return scope
    raise ValueError('Expected a saved catalog entity')


@transaction.atomic
def record(subject, field, values, *, source, source_entity='', rights='unreviewed',
           confidence=None, precision='', manual=False, select=True):
    scope = scope_of(subject)
    if source not in ('musicbrainz', 'manual', 'local_analysis', 'inherited') or manual != (source == 'manual'):
        raise ValueError('Invalid metadata source')
    if source == 'musicbrainz':
        source_entity = fields.normalized_value('uuid', source_entity)
    elif source_entity:
        raise ValueError('Non-provider source must not contain an external reference')
    if rights not in ('unreviewed', 'allowed', 'withheld'):
        raise ValueError('Invalid redistribution status')
    if confidence is not None and (type(confidence) not in (float, int)
            or not math.isfinite(confidence) or not 0 <= confidence <= 1):
        raise ValueError('Invalid confidence')
    if precision not in ('', 'year', 'month', 'day', 'measured', 'provider'):
        raise ValueError('Invalid metadata precision')
    values = fields.normalize(field, scope, values)
    digest = hashlib.sha256(json.dumps(
        [values, rights, confidence, precision, manual], sort_keys=True,
        ensure_ascii=False, separators=(',', ':')).encode()).hexdigest()
    # Serialize selection on the actual catalog subject, not on external IDs.
    locked = SUBJECTS[scope].objects.select_for_update().get(pk=subject.pk)
    query = {scope: locked, 'field': field}
    fact, _ = MetadataFact.objects.get_or_create(
        **query, source=source, source_entity=source_entity, digest=digest,
        defaults={'values': values, 'rights': rights, 'confidence': confidence,
                  'precision': precision, 'manual': manual})
    # Ambiguous provider observations cannot select or upgrade a value.
    # Leave any choice made before this observation intact.
    if not select:
        return fact
    current = MetadataFact.objects.filter(**query, selected=True).first()
    # An explicitly confirmed manual fact may replace selection; provider
    # refresh cannot displace manual or competing previously selected evidence.
    # Existing scalar manual catalog fields retain their separate authority.
    if not current and field not in getattr(locked, 'manual_fields', []):
        fact.selected = True
        fact.save(update_fields=['selected'])
    elif current and not current.manual and field not in getattr(locked,'manual_fields',[]) and (
            current.source == source and current.source_entity == source_entity
            and current.values == values and current.rights == 'unreviewed' and rights == 'allowed'):
        MetadataFact.objects.filter(pk=current.pk).update(selected=False)
        fact.selected = True
        fact.save(update_fields=['selected'])
    elif current and not current.manual and current.source==source=='local_analysis' and current.pk!=fact.pk:
        # A fresh measurement supersedes an earlier local measurement of
        # the exact asset. History remains; manual selection remains protected.
        MetadataFact.objects.filter(pk=current.pk).update(selected=False)
        fact.selected=True;fact.save(update_fields=['selected'])
    elif manual and (not current or current.pk != fact.pk):
        if current:
            MetadataFact.objects.filter(pk=current.pk).update(selected=False)
        fact.selected = True
        fact.save(update_fields=['selected'])
    return fact


def provider_rights(subject, field):
    """Read original observations across the canonical identity's whole merge history."""
    scope = scope_of(subject)
    evidence = MetadataFact.objects.filter(field=field, source='musicbrainz')
    if scope in ('artist', 'album'):
        # Each catalog merge redirects all prior sources to the new target.
        # Follow these indexed links even when identical manual projections
        # coalesced or a later edit replaced the selected fact.
        identities = SUBJECTS[scope].objects.filter(
            Q(pk=subject.pk) | Q(merged_into_id=subject.pk)).values('pk')
        evidence = evidence.filter(**{scope + '_id__in': identities})
    else:
        evidence = evidence.filter(**{scope: subject})
    return evidence.values_list('rights', 'values')


def preserve_manual_merge(source,target,actor):
    """Called under catalog maintenance/identity lock, within merge transaction.

    Keep all original evidence. A canonical manual projection is copied only
    where it cannot displace a different manual decision.
    """
    scope=scope_of(source)
    if scope not in ('artist','album') or scope_of(target)!=scope:raise ValueError('Invalid metadata merge scope')
    for fact in MetadataFact.objects.filter(**{scope:source},selected=True,manual=True).iterator():
        current=MetadataFact.objects.filter(**{scope:target},field=fact.field,selected=True).first()
        if current and current.manual:
            if current.values!=fact.values or current.rights!=fact.rights:
                raise ValueError('Conflicting manual supplementary metadata. Resolve the selected field on both identities before merging: '+fact.field)
            continue
        projection=record(target,fact.field,fact.values,source='manual',manual=True,
            rights=fact.rights,precision=fact.precision,confidence=fact.confidence)
        Event.objects.create(kind='manual_metadata_merge',message='Manual supplementary decision retained on canonical identity',
            data={'scope':scope,'source_subject':str(source.pk),'target_subject':str(target.pk),'field':fact.field,
                  'origin_fact':fact.pk,'selected_fact':projection.pk,'previous_fact':current.pk if current else None,'actor':actor})


def optional(subject, field, values, public_id, precision='', rights='unreviewed', *, select=True):
    if not values:
        return
    try:
        return record(subject, field, values, source='musicbrainz', source_entity=public_id,
               precision=precision, rights=rights, select=select)
    except (ValueError, TypeError, KeyError, OverflowError):
        # Malformed or potentially private optional provider data is omitted,
        # not a new identity/retention gate. Do not log the rejected value.
        return


def sequence(value):
    return value if isinstance(value, (list, tuple)) else []


def mapping(value):
    return value if isinstance(value, dict) else {}


def texts(values):
    return [v for v in sequence(values) if isinstance(v, str) and v.strip()]


def credit_values(credit):
    # Do not turn a malformed multi-artist credit into a different credit by
    # silently dropping a member. Validation rejects the entire optional fact.
    entries = sequence(credit)
    if any(not isinstance(v, dict) or not isinstance(v.get('artist'), dict) for v in entries):
        return []
    return [{'name': v.get('name') or v['artist'].get('name'),
             'artist_id': v['artist'].get('id'), 'joinphrase': v.get('joinphrase', '')}
            for v in entries]


def capture_release(release, selected, medium, placement, rights='unreviewed'):
    """Use already accepted exact-release evidence, never choose a new identity.

    Capture only fields known in the accepted manifest, for the selected track
    and shared release entities. Missing supplementary fields are normal.
    """
    def save(subject,field,values,public_id,precision=''):
        optional(subject,field,values,public_id,precision,rights=rights)
    edition, recording = selected.edition, selected.recording
    group = mapping(release.get('release-group'))
    recording_data = placement['recording']
    rid, gid, recid, tid = release['id'], group.get('id'), recording_data['id'], placement['id']
    save(edition, 'artist_credit', credit_values(release.get('artist-credit')), rid)
    save(selected, 'artist_credit', credit_values(placement.get('artist-credit')), tid)
    save(recording, 'artist_credit', credit_values(recording_data.get('artist-credit')), recid)
    save(edition, 'releasestatus', texts([release.get('status')]), rid)
    save(edition, 'releasetype', texts([group.get('primary-type'), *sequence(group.get('secondary-types'))]), rid)
    original = group.get('first-release-date')
    from .edition_date import valid_date
    if valid_date(original):
        precision = {4: 'year', 7: 'month', 10: 'day'}.get(len(original), '')
        save(edition.album, 'originaldate', [original], gid, precision)
    representation = mapping(release.get('text-representation'))
    save(edition, 'language', texts([representation.get('language')]), rid)
    save(edition, 'script', texts([representation.get('script')]), rid)
    save(edition, 'barcode', texts([release.get('barcode')]), rid)
    save(selected, 'media', texts([medium.get('format')]), tid)
    save(selected, 'discsubtitle', texts([medium.get('title')]), tid)
    save(recording, 'isrc', texts(recording_data.get('isrcs') or []), recid)
    labels = [v for v in sequence(release.get('label-info')) if isinstance(v, dict)]
    save(edition, 'label', texts([mapping(v.get('label')).get('name') for v in labels]), rid)
    save(edition, 'catalognumber', texts([v.get('catalog-number') for v in labels]), rid)


def linked_works(recording_id):
    return MetadataLink.objects.filter(recording_id=recording_id,target_work__isnull=False,role='performance').order_by(
        'target_work_id').values_list('target_work_id',flat=True).distinct()


def selected_for(track, asset):
    query = Q(track_id=track.pk) | Q(recording_id=track.recording_id) | Q(
        edition_id=track.edition_id) | Q(album_id=track.edition.album_id)
    artist_ids = [pk for pk in (track.recording.artist_id, track.edition.album_artist_id) if pk]
    if artist_ids:
        query |= Q(artist_id__in=artist_ids)
    query |= Q(medium__edition_id=track.edition_id,medium__position=track.disc)
    work_ids=linked_works(track.recording_id)
    query |= Q(work_id__in=work_ids)
    if asset:
        query |= Q(asset_id=asset.pk)
    return MetadataFact.objects.filter(query, selected=True).order_by('field', 'id')


def inspection_rows(track, asset, output_policy):
    rows = []
    for fact in selected_for(track, asset):
        spec = fields.FIELDS.get(fact.field)
        if not spec:
            continue
        scope = next((s for s in SUBJECTS if getattr(fact, s + '_id')), None)
        valid = True
        try:
            values = fields.display_values(fact.field, fields.normalize(fact.field, scope, fact.values))
        except (ValueError, TypeError, KeyError, OverflowError):
            valid = False
            values = ['Withheld: invalid or potentially sensitive value']
        if not valid:
            status = 'Withheld by display safety filter'
        elif fact.rights != 'allowed':
            status = 'Redistribution not reviewed' if fact.rights == 'unreviewed' else 'Withheld by rights policy'
        elif fact.source=='local_analysis' and fact.field in ('bpm','initialkey'):
            status='Saved estimate. Only supported current analysis can supply automatic tags. See Local audio measurements.'
        elif fact.field=='mediumtrackcount':
            status='Compare with Tracks on disc. The edition track list determines the embedded total.'
        elif output_policy and not policy.includes(output_policy, spec.category, fact.manual):
            status = 'Excluded by desired output categories'
        else:
            status = 'Catalog fact; see portable text comparison for output eligibility'
        rows.append({'field': spec.label, 'scope': scope, 'category': policy.CATEGORIES[spec.category],
                     'values': values, 'source': fact.source, 'manual': fact.manual, 'source_entity': fact.source_entity,
                     'subject_pk':str(getattr(fact,scope+'_id')),
                     'precision': fact.precision, 'confidence': fact.confidence, 'status': status})
    return rows
