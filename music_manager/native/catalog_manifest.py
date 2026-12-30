"""Catalog work under the existing transaction and catalog identity lock."""
import hashlib
import json
from . import credit_comparison, matching
from .models import Artist, ExternalIdentity, Recording, Track


def recording_duration(recording):
    """A pre-existing provider length might actually belong to a release track."""
    evidence = recording.provenance
    if evidence.get('source') != 'manual' and (
            evidence.get('recording_length_ms') != recording.duration_ms):
        return 0
    return recording.duration_ms


def _length(item):
    value = item.get('length')
    return value if type(value) is int and 0 < value < 2**31 else 0


def _conflict(message):
    from .identity import SelectedPlacementError
    raise SelectedPlacementError(message)


def _mappings(kind, keys, *, provider='musicbrainz'):
    result = {}
    keys = sorted(keys)
    for start in range(0, len(keys), 500):
        pairs = ExternalIdentity.objects.filter(provider=provider, kind=kind,
            external_id__in=keys[start:start+500], entity_id__isnull=False
        ).values_list('external_id', 'entity_id')
        for key, pk in pairs:
            if result.setdefault(key, pk) != pk:
                _conflict('Competing external mappings')
    return result


def _entities(model, mappings):
    ids = sorted(set(mappings.values()))
    saved = {}
    for start in range(0, len(ids), 500):
        saved.update(model.objects.in_bulk(ids[start:start+500]))
    if len(saved) != len(ids):
        _conflict('Catalog mapping no longer has a matching entity')
    return {key: saved[pk] for key, pk in mappings.items()}


def _artist_key(credit):
    if not matching.artist_credit(credit):
        return None
    members = credit_comparison.members(credit)
    # Counting only entries with IDs would turn "A feat. B" into A when B
    # lacks an ID. Preserve the entire credit and its original join phrases.
    if len(members) == 1 and not members[0]['join'].strip():
        return ('musicbrainz', members[0]['id'])
    key = hashlib.sha256(json.dumps(credit, sort_keys=True).encode()).hexdigest()
    return ('musicbrainz-credit', key)


def _artists(credits, *, needed=None):
    definitions = {}
    for credit in credits:
        key = _artist_key(credit)
        if key:
            definitions.setdefault(key, credit)
    result = {None: None}
    created, links = [], []
    for provider in ('musicbrainz', 'musicbrainz-credit'):
        keys = {key for namespace, key in definitions if namespace == provider}
        saved = _entities(Artist, _mappings('artist', keys, provider=provider))
        for key in keys:
            artist = saved.get(key)
            if artist is None:
                if needed is not None and (provider, key) not in needed:
                    continue
                credit = definitions[provider, key]
                name = matching.artist_credit(credit)
                evidence = {'source': 'validated release manifest'}
                if provider == 'musicbrainz-credit':
                    evidence = {'credit': credit}
                artist = Artist(name=name, normalized_name=matching.normalize(name)[:512],
                                provenance=evidence)
                created.append(artist)
                links.append(ExternalIdentity(provider=provider, kind='artist', external_id=key,
                    entity_id=artist.pk, evidence=evidence))
            result[provider, key] = artist
    Artist.objects.bulk_create(created, batch_size=500)
    ExternalIdentity.objects.bulk_create(links, batch_size=500)
    return result


def artist(credit):
    return _artists([credit])[_artist_key(credit)]


def check_members(saved, incoming, role):
    """A track credit need not be the recording or release credit."""
    if not saved or not incoming:
        return
    if (not isinstance(saved,list) or any(not isinstance(row,dict) for row in saved)
            or [row.get('id') for row in saved]!=[row['id'] for row in incoming]):
        _conflict(f'The ordered {role} artist identifiers need catalog comparison')


def check_relations(rows, role):
    """Compare existing artist relations in batches, even before a provenance backfill."""
    from collections import defaultdict
    relations=defaultdict(set)
    ids={pk for pk,_,_ in rows if pk}
    if ids:
        links=ExternalIdentity.objects.filter(kind='artist',entity_id__in=ids,
            provider__in=('musicbrainz','musicbrainz-credit')).values_list(
                'entity_id','provider','external_id','evidence')
        for pk,provider,external,evidence in links.iterator():
            if provider=='musicbrainz':
                relations[pk].add((external,))
            else:
                members=credit_comparison.members(evidence.get('credit'))
                relations[pk].add(tuple(row['id'] for row in members))
    for pk,saved,members in rows:
        check_members(saved,members,role)
        if not pk or not members:
            continue
        incoming=tuple(row['id'] for row in members)
        if relations[pk]!={incoming}:
            _conflict(f'Existing {role} artist relation needs catalog comparison')


def _check_positions(edition, existing, slots, recordings):
    """An existing provider edition is an entire expected list, never an append target."""
    saved = {(t.disc, t.position): t for t in Track.objects.filter(edition=edition)}
    if (existing and saved.keys() != slots.keys()) or (not existing and saved):
        _conflict('Expected tracklist changed. Reconcile this edition before registration.')
    links = _mappings('track', {t['id'] for _, t in slots.values()})
    if not existing:
        if links:
            _conflict('A release track is already assigned to a different edition')
        return saved
    expected = {}
    for position, (_, item) in slots.items():
        track = saved[position]
        if (links.get(item['id']) != track.pk or
                recordings.get(item['recording']['id']) != track.recording_id):
            _conflict('Existing placement conflicts with provider manifest')
        expected[track.pk] = item['id']
    ids = sorted(expected)
    for start in range(0, len(ids), 500):
        reverse = ExternalIdentity.objects.filter(provider='musicbrainz', kind='track',
            entity_id__in=ids[start:start+500]).values_list('entity_id', 'external_id')
        if any(expected[pk] != key for pk, key in reverse):
            _conflict('Existing track has competing release-track identifiers')
    return saved


def _recordings(slots):
    """Require agreement across repeated occurrences of the same recording."""
    details = {}
    for _, item in slots.values():
        rec = item['recording']
        key = rec['id']
        previous = details.get(key)
        if previous:
            if (previous['title'] != rec['title'] or
                    previous.get('artist-credit') != rec.get('artist-credit') or
                    (_length(previous) and _length(rec) and _length(previous) != _length(rec))):
                _conflict('Repeated recording has conflicting details')
            if _length(previous):
                continue
        details[key] = rec
    return details


def register_tracks(release, choice, edition, existing, provenance):
    """Compare both mapping directions before applying any recording or slot deltas."""
    slots = {(medium['position'], t['position']): (medium, t)
             for medium in release['media'] for t in medium['tracks']}
    focus = (choice['disc'], choice['position'])
    if (focus not in slots or slots[focus][1]['id'] != choice['track_id'] or
            slots[focus][1]['recording']['id'] != choice['recording_id']):
        _conflict('Selected track position changed or is ambiguous')
    details = _recordings(slots)
    mappings = _mappings('recording', details)
    saved = _check_positions(edition, existing, slots, mappings)
    if len(set(mappings.values())) != len(mappings):
        _conflict('Distinct recording identifiers share a catalog identity')
    records = _entities(Recording, mappings)
    check_relations([(record.artist_id,record.provenance.get('recording_credit_members'),
                      credit_comparison.members(details[key].get('artist-credit')))
                     for key,record in records.items()],'recording')
    # No track or album artist substitution on the recording itself.
    needed = {_artist_key(rec.get('artist-credit')) for key, rec in details.items()
              if key not in records}
    artists = _artists((rec.get('artist-credit') for rec in details.values()), needed=needed)
    new_records, changed_records, links = [], [], []
    for key, rec in details.items():
        length = _length(rec)
        credit = rec.get('artist-credit')
        performer = artists.get(_artist_key(credit))
        members = credit_comparison.members(credit)
        record = records.get(key)
        if record is None:
            record = Recording(title=rec['title'], artist=performer, duration_ms=length,
                provenance={**provenance, 'recording_length_ms': length,
                            'recording_credit_members': members})
            new_records.append(record)
            links.append(ExternalIdentity(provider='musicbrainz', kind='recording', external_id=key,
                entity_id=record.pk, evidence=provenance))
            records[key] = record
        elif (credit and not members and record.artist_id and
              (not performer or record.artist_id != performer.pk)):
            _conflict('Incomplete recording credit needs catalog comparison')
        elif (record.provenance.get('provider') == 'musicbrainz' and not record.manual_fields
                and not record.provenance.get('local_link') and record.title == rec['title']
                and performer and record.artist_id == performer.pk and members):
            # A fresh, matching nested measurement can corroborate a legacy
            # value. Never overwrite a differing duration or a protected edit.
            evidence = dict(record.provenance)
            evidence.setdefault('recording_credit_members', members)
            if length and record.duration_ms in (0, length):
                evidence['recording_length_ms'] = length
                record.duration_ms = length
            if record.provenance != evidence:
                record.provenance = evidence
                changed_records.append(record)
    Recording.objects.bulk_create(new_records, batch_size=500)
    Recording.objects.bulk_update(changed_records, ['duration_ms', 'provenance'], batch_size=500)

    new_tracks, changed_tracks = [], []
    for position, (_, item) in slots.items():
        rec = item['recording']
        credit = item.get('artist-credit') or rec.get('artist-credit')
        name = matching.artist_credit(credit)
        members = credit_comparison.members(credit)
        if not existing:
            track = Track(edition=edition, recording=records[rec['id']], disc=position[0],
                position=position[1], title=item.get('title') or rec['title'],
                provenance={**provenance, 'track_artist_credit': name,
                    'track_credit_members': members, 'release_track_length_ms': _length(item)})
            saved[position] = track
            new_tracks.append(track)
            links.append(ExternalIdentity(provider='musicbrainz', kind='track', external_id=item['id'],
                entity_id=track.pk, evidence=provenance))
        else:
            track = saved[position]
            evidence = dict(track.provenance)
            check_members(evidence.get('track_credit_members'),members,'track')
            if name and 'artist' not in track.manual_fields:
                if not evidence.get('track_artist_credit'):
                    evidence['track_artist_credit'] = name
                if evidence['track_artist_credit'] == name and members:
                    evidence.setdefault('track_credit_members', members)
            if _length(item):
                evidence.setdefault('release_track_length_ms', _length(item))
            if evidence != track.provenance:
                track.provenance = evidence
                changed_tracks.append(track)
    Track.objects.bulk_create(new_tracks, batch_size=500)
    Track.objects.bulk_update(changed_tracks, ['provenance'], batch_size=500)
    ExternalIdentity.objects.bulk_create(links, batch_size=500)
    selected = saved[focus]
    selected.edition = edition
    selected.recording = records[choice['recording_id']]
    return selected, slots[focus]
