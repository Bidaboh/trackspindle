"""Bounded read-only archive generation. Never serialize a model or an arbitrary JSON subtree."""
from collections import Counter
from contextlib import ExitStack
from hashlib import blake2b
import json
import math
from pathlib import Path
import re
import secrets
import shutil
from tempfile import TemporaryFile
from uuid import UUID
from zipfile import ZipFile, ZIP_DEFLATED

from django.db.models import F
from django.http import FileResponse, HttpResponse
from django.db.models.functions import TruncDate
from django.utils import timezone

from . import diagnostics as d
from .identifiers import canonical
from .metadata_fields import safe_display
from .models import ReviewDecision, ReviewCandidate


def event_day(timestamp):
    """Only the calendar day of each event leaves the installation."""
    return timezone.localdate(timestamp).isoformat()


def obj(x):
    return x if isinstance(x, dict) else {}


def seq(x):
    return x if isinstance(x, list) else []


def number(x):
    return x if type(x) in (float, int) and math.isfinite(x) else None


def enum(x, allowed):
    return x if isinstance(x,str) and x in allowed else 'unknown'


RETRY_RESULTS = ('Pending','Recovered','Manual','Automatic','Retry failed','Retry blocked',
                 'Retry cancelled','Retry superseded','Unknown')


SPARSE_FIELDS = (
                'queries','recordings','releases','capped','unexamined','artist_pages','artist_matches',
                'artist_releases','artist_cache_hits','exact_editions','new_editions','artist_incomplete',
                'related_editions','new_candidates','selected_from_browse')


def measures(row, keys):
    return {k:number(row[k]) for k in keys if k in row}


def switches(row, keys):
    return {k:row[k] for k in keys if type(row.get(k)) is bool}


def batches(rows, size=100):
    # Short independent keyset reads. No DB transaction while compressing or downloading.
    cursor = None
    while True:
        chunk = list((rows.filter(pk__gt=cursor) if cursor else rows).order_by('pk')[:size])
        if not chunk:
            return
        cursor = chunk[-1].pk
        yield chunk


RANK_FIELDS = ('method','manual_lookup','release_id','track_id','local_track_id','provider_link')
OPTION_FIELDS = RANK_FIELDS + d.FLAGS + d.NUMBERS + (
    'recording_id','evidence_recording_id','identifiers','matched_fields','mismatches',
    'acoustic_class','album_basis','total_scope','title_relation','remixer_evidence','mix_difference',
    'remix_relation','slot_check','version_evidence','placement_timing','date_evidence',
    'layout_evidence','version_sources','duration_source')
CHECK_FIELDS = ('local_comparison','catalog_isrc','catalog_isrc_manual','identifier_values',
                'filename_conflicts','automatic_block')
EVENT_FIELDS = ('action','original_rank','candidate_id','retry_event','batch','from_engine','from_code',
                'outcome','engine','next_review','next_code','sparse_discovery','artist_browse_recovered')


def projection(field, keys):
    """Keep only requested JSON keys, preserving absent versus explicitly null."""
    from django.db.models import JSONField
    from django.db.models.expressions import RawSQL
    # These are fixed columns on the single-table streams below. No supplied
    # values enter SQL text. Do not fetch tracklists, audit data or source paths.
    column = {'event':'decision', 'selected':"(decision->'candidate')", 'option':'evidence'}[field]
    return RawSQL(f"""SELECT jsonb_object_agg(k,v)
                       FROM jsonb_each(CASE WHEN jsonb_typeof({column})='object'
                                            THEN {column} ELSE '{{}}'::jsonb END) AS item(k,v)
                      WHERE k=ANY(%s::text[])""", [list(dict.fromkeys(keys))], output_field=JSONField())


def candidate_stream(ids, fields):
    """Order distinct original positions by their best suggestion.

    Partition as in diagnostics.position. Separate manual suggestions so they
    cannot promote an original. Contiguous rows sharing the same winner take
    one rank, even when other suggestions have intervening scores.
    """
    from django.db.models import Case, Q, When, Window
    from django.db.models.fields.json import KT
    from django.db.models.functions import FirstValue
    from .review_comparison import RANKING
    linked = Q(evidence__has_key='provider_link') & ~Q(evidence__provider_link={}) & ~Q(evidence__provider_link=None)
    rows = ReviewCandidate.objects.filter(review_id__in=ids).alias(**{
        k:Case(When(linked, then=KT('evidence__provider_link__'+k)), default=KT('evidence__'+k))
        for k in ('release_id','track_id')})
    provider = Q(release_id__gt='',track_id__gt='')
    manual = Q(evidence__manual_lookup=True) | Q(evidence__method__in=('manual_local','manual_catalog'))
    partition = [F('review_id'), Case(When(manual,then=True),default=False),
                 Case(When(provider,then=F('release_id'))),
                 Case(When(provider,then=F('track_id')),default=KT('evidence__local_track_id'))]
    def winner(field):
        return Window(FirstValue(field), partition_by=partition, order_by=RANKING)
    rows = rows.annotate(best_score=winner('score'), winner_id=winner('pk'),
                         item=projection('option', fields)).order_by(
                             'review_id', F('best_score').desc(nulls_last=True), 'winner_id', *RANKING)
    return rows.values_list('review_id','pk','score','winner_id','item').iterator(chunk_size=32)


class Writer:
    def __init__(self, stack, params):
        self.files = {name:stack.enter_context(TemporaryFile()) for name in
                      ('reviews','outcomes','candidates','recordings','albums','identifiers','decisions','successful')}
        self.key = secrets.token_bytes(32)
        self.counts = Counter()
        self.causes = Counter()
        self.purposes = Counter()
        self.providers = Counter()
        self.manual = Counter()
        self.estimated_ranks = Counter()
        self.initial = Counter()
        self.latest = Counter()
        self.job_states = Counter()
        self.latest_job_states = Counter()
        self.engines = Counter()
        self.retry_outcomes = Counter()
        self.factors = Counter()
        self.options = {key:params.get(key) in ('1','on','true')
                        for key in ('detail','history','albums','metadata')}
        self.option_fields = OPTION_FIELDS + (('text','version_recording_title') if self.options['metadata'] else ())

    def token(self, kind, value):
        if not value:
            return None
        return blake2b((kind+'|'+str(value)).encode(), key=self.key, digest_size=16).hexdigest()

    def public(self, kind, value):
        try:
            value = str(UUID(str(value)))
        except ValueError:
            return None
        return value if self.options['metadata'] else self.token(kind,value)

    def put(self, name, row, *, placements=None):
        def encode(value):
            return json.dumps(value,allow_nan=False,ensure_ascii=True).encode()
        stream = self.files[name]
        if placements is None:
            stream.write(encode(row))
        else:
            # A single job may have any number of historical worker events.
            stream.write(encode(row)[:-1] + b',"placement_history":[')
            for i, event in enumerate(placements):
                if i:
                    stream.write(b',')
                stream.write(encode(event))
            stream.write(b']}')
        stream.write(b'\n')
        self.counts[name] += 1

    def music(self, data):
        if not self.options['metadata']:
            return {}
        result = {}
        for k in d.FIELDS:
            vals = data.get(k)
            clean = [safe_display(v) for v in (vals if isinstance(vals,list) else [vals])]
            result[k] = [v for v in clean if v and len(v)<=256 and not re.search(
                r'[/\\@]|://|[\r\n]|[a-fA-F0-9]{32,}',v)]
        return result

    def codes(self, vals):
        codes = {canonical('isrc',v) for v in seq(vals)} - {''}
        return sorted(c if self.options['metadata'] else self.token('isrc',c) for c in codes)

    def mix_observation(self, value):
        from .version_evidence import MIX_RELATIONS
        value=obj(value)
        return dict(relation=enum(value.get('relation'),MIX_RELATIONS),
                    left_type=enum(value.get('left_type'),('mix','remix','re-mix','dub')),
                    right_type=enum(value.get('right_type'),('mix','remix','re-mix','dub')),
                    **switches(value,('exact_designation','source_credit_supplied')))

    def option(self, item):
        link = obj(item.get('provider_link')) or item
        statuses = obj(item.get('identifiers'))
        from .version_evidence import FAMILIES, RELATIONS
        from .recording_constraints import TIMING
        placement=obj(item.get('placement_timing'))
        version = obj(item.get('version_evidence'))
        structured = {k:[v for v in seq(obj(version.get(k)).get('families')) if v in FAMILIES]
                      for k in ('source','filename','track','recording','source_edition','provider_edition') if k in version}
        structured.update({k:enum(version.get(k),RELATIONS)
                           for k in ('source_relation','provider_relation','edition_relation') if k in version})
        return {**switches(item,d.FLAGS), **measures(item,d.NUMBERS),
                'recording':self.public('recording',link.get('recording_id') or item.get('evidence_recording_id')),
                'edition':self.public('edition',link.get('release_id')),
                'track':self.public('track',link.get('track_id')),
                'catalog_track':self.token('local',item.get('local_track_id')),
                'acoustic':enum(item.get('acoustic_class'),('Shared','Dominant','Unique','Conflicting','Unavailable')),
                'matched':[k for k in d.FIELDS if k in seq(item.get('matched_fields'))],
                'different':[k for k in d.FIELDS if k in seq(item.get('mismatches'))],
                'identifiers':{k:enum(statuses[k],('match','different','partial','missing','unverified','multiple'))
                               for k in ('isrc','barcode','label','catalognumber','musicbrainz_artistid',
                                         'musicbrainz_albumartistid','musicbrainz_releasegroupid') if k in statuses},
                'album_basis':enum(item.get('album_basis'),('exact_recording','release_duration')),
                'total_scope':enum(item.get('total_scope'), ('conflicting_counts','disc_conflict','track_conflict','whole_release','consistent')),
                'title_relation':enum(item.get('title_relation'),('same','different','version difference','missing','fragment')),
                'remixer_evidence':enum(item.get('remixer_evidence'),
                    ('corroborated','multiple','different','missing','unavailable','delayed')),
                'mix_difference':enum(item.get('mix_difference'),('extra_credit','mix_type','mix_name')),
                'remix_relation':enum(item.get('remix_relation'),('expanded credit','expanded initials','remix hyphen','remixer word order','spelling','alias',
                    'initials','terminology','initials and terminology')),
                'slot_check':enum(item.get('slot_check'),('unopposed','contested','incompatible')),
                'structured_versions':structured,
                'placement_timing':dict(result=enum(placement.get('result'),TIMING),
                    **measures(placement,('track_minus_recording_ms','source_minus_track_ms','source_minus_recording_ms'))),
                'mix_comparison':self.mix_observation(version.get('mix_comparison')),
                'date_evidence':{**switches(obj(item.get('date_evidence')),('used',)),
                    **measures(obj(item.get('date_evidence')),('events',)),
                    'source':enum(obj(item.get('date_evidence')).get('source'),('release','release_event','unknown')),
                    'status':enum(obj(item.get('date_evidence')).get('status'),('present','invalid','missing','ambiguous','corroborated'))},
                'layout_evidence':{**switches(obj(item.get('layout_evidence')),('source_position_matches',)),
                    **measures(obj(item.get('layout_evidence')),('ordinal','provider_disc','provider_position','provider_discs','provider_tracks','independent_positions','contradictory_positions','timed_positions','duplicate_peers'))},
                'version_sources':[v for v in seq(item.get('version_sources'))
                                   if v in ('recording','filename','omission','tag')],
                'timing_reference':enum(item.get('duration_source'),('MusicBrainz release track','MusicBrainz recording'))
                                   if not item.get('local_track_id') else 'catalog',
                'recording_title':self.music({'title': item.get('version_recording_title')}).get('title', [])
                                  if item.get('version_recording_title') else [],
                'music':self.music(obj(item.get('text')))}

    def observation(self, ref, facts):
        fields = obj(facts.get('fields'))
        from .edition_comparison import AXES, STATES, CLASSES
        edition_proof=obj(facts.get('edition_comparison'))
        edition_summary=dict(counts=measures(obj(edition_proof.get('counts')),
            ('compared','same_recording_sequence','different_layout','different_edition','unknown_axes')))
        if self.options['albums'] and edition_proof.get('reference'):
            edition_summary['reference']=self.public('edition',edition_proof['reference'])
            edition_summary['alternatives']=[dict(edition=self.public('edition',v.get('release')),
                **switches(v,('excluded',)),classification=enum(v.get('classification'),CLASSES),
                date_precision=number(v.get('date_precision')),axes={k:enum(obj(v.get('axes')).get(k),STATES) for k in AXES})
                for v in map(obj,seq(edition_proof.get('alternatives')))]
        proof = obj(facts.get('comparison'))
        witnesses = d.witness_report(proof, obj(facts.get('shared_checks')))
        recording_proof = proof if proof.get('competition_version') else obj(facts.get('recording_competition')) or proof
        from .recording_constraints import RELATIONS as VARIANT_TYPES, TIMING
        trial=obj(recording_proof.get('conditional_assignment'))
        provider = enum(facts.get('provider'),('disabled','unavailable','not_configured','complete','cooldown','too_short'))
        self.providers[provider] += 1
        if facts.get('transient'):
            self.providers['temporary_musicbrainz_failure'] += 1
        if self.options['albums']:
            for report in seq(facts.get('album')):
                entry = obj(report)
                self.put('albums',{**ref,'edition':self.public('edition',entry.get('release')),
                    **measures(entry,('rank','coverage','margin','separation','matched','provisional_count','potential_positions','potential_coverage','collisions','order_breaks')),
                    **switches(entry,('tied','competing','incomplete','isolated','missing_tagged_track'))})
        if self.options['detail']:
            self.put('identifiers',{**ref,'source':'tags','isrc':self.codes(fields.get('isrc'))})
            for mid, score in obj(facts.get('acoustic')).items():
                hit = obj(obj(recording_proof.get('rows')).get(mid)) or obj(obj(recording_proof.get('untimed_metadata')).get(mid))
                measurement = obj(obj(recording_proof.get('duration_observations')).get(mid))
                adjudication=obj(obj(recording_proof.get('adjudication')).get(mid))
                variant=obj(obj(recording_proof.get('variants')).get(mid))
                timing=obj(measurement.get('reconciliation'))
                self.put('recordings',{**ref,'recording':self.public('recording',mid),'score':number(score),
                    'variant':dict(status=enum(variant.get('status'),('observed','conflict','unavailable','delayed')),
                        **measures(variant,('remixer_count','recording_ms')),**switches(variant,('credit_matches',)),
                        related=[dict(recording=self.public('recording',v.get('recording')),kind=enum(v.get('kind'),VARIANT_TYPES))
                                 for v in map(obj,seq(variant.get('related')))]),
                    'timing_reconciliation':dict(result=enum(timing.get('result'),TIMING),
                        **measures(timing,('track_minus_recording_ms','source_minus_track_ms','source_minus_recording_ms')),
                        **switches(timing,('recording_confirmed',))),
                    'duration_observation':{**measures(measurement,('source_ms','recording_ms','release_track_ms','independent_recording_ms')),
                        'recording_origin':enum(measurement.get('recording_origin'),('recording_detail','release_recording','alternate_recording_detail','recording_browse','relationship_recording_detail')),
                        'verification':enum(measurement.get('verification'),('consistent','duration_conflict','metadata_conflict','missing','failed','delayed'))},
                    'adjudication':dict(version=enum(adjudication.get('version'),('same descriptor','different descriptor','unqualified','unparsed','missing')),
                        mix=self.mix_observation(adjudication.get('mix')),
                        membership=enum(adjudication.get('membership'),('present','absent','unknown')),
                        **switches(adjudication,('recording_timed','track_timed')),
                        **measures(adjudication,('slot_count',))),
                    'target':mid==recording_proof.get('target'),
                    'comparison_scope':enum(recording_proof.get('claim_scope'),('multiple','single','none')),
                    'comparison_purpose':enum(recording_proof.get('purpose'),('placement','advisory')),
                    'membership_recovery':{**measures(obj(obj(recording_proof.get('membership_recovery')).get(mid)),('memberships',)),
                        **switches(obj(obj(recording_proof.get('membership_recovery')).get(mid)),('attempted','complete','incomplete'))},
                    'browse_acquisition':{**measures(obj(obj(recording_proof.get('browse_audit')).get(mid)),
                                                   ('memberships','requested','confirmed')),
                                          **switches(obj(obj(recording_proof.get('browse_audit')).get(mid)),
                                                     ('missing','incomplete','conflict'))},
                    'duration_lookup':enum(obj(recording_proof.get('duration_lookup')).get(mid),
                        ('confirmed','conflict','missing','delayed','failed')),
                    'duration_source':enum(hit.get('duration_source'),('recording_detail','release_recording','alternate_recording_detail','recording_browse','relationship_recording_detail')),
                    'nested_length_hint_ms':number(obj(recording_proof.get('nested_duration_hints')).get(mid)),
                    'catalog_length_hint_ms':number(obj(recording_proof.get('catalog_duration_hints')).get(mid)),
                    'present':mid in recording_proof['slots'] if isinstance(recording_proof.get('slots'),dict) else None,
                    **measures(hit,('delta','advantage_ms')), **switches(hit,('artist_match','slot_excluded')),
                    'isrc':enum(hit.get('isrc') or obj(recording_proof.get('untimed_codes')).get(mid),('Exact','Disjoint','Overlapping','Missing','Invalid','Unclaimed')),
                    'detail_status':enum(obj(recording_proof.get('detail_status')).get(mid),
                        ('complete','missing_duration','delayed','lookup_failed','invalid_response','unexamined')),
                    'title_relation':enum(hit.get('title_match'),('same','different','version difference')),
                    'original_title_relation':enum(hit.get('original_title_match'),('same','different','version difference')),
                    'music':self.music(hit)})
        checks = obj(facts.get('checks'))
        requirements = switches(obj(facts.get('requirements')),d.FLAGS+(
            'context_limited','incomplete','second_pass','profile_evaluated','album_compared',
            'source_conflict','acoustic_resolved','acoustic_over_budget','acoustic_catalog_conflict','acoustic_delayed'))
        from .album_consensus import NEIGHBOR_REASONS
        from .edition_evidence import MANIFEST_FIELDS, ASSIGNMENT_FIELDS
        from .track_assignment import EDGE_REASONS
        from .witness_history import ORIGINS, STATES as HISTORY_STATES, CODES
        from .identification_wait import PASS_REASONS
        def position(value):
            return int(value) if re.fullmatch('[0-9]{1,9}',str(value)) else None
        differences = [dict(job=self.token('job',v.get('job')),edition=self.public('edition',v.get('release')),
                            fields=[k for k in ASSIGNMENT_FIELDS if k in seq(v.get('fields'))],
                            **measures(v,('prior_disc','prior_track','disc','track')))
                       for v in map(obj,seq(facts.get('assignment_differences')))] if self.options['albums'] else []
        rejected = [dict(job=self.token('job',v.get('job')),reason=v['note'],**switches(v,('provisional',)))
                    for v in map(obj,seq(facts.get('rejected_inputs'))) if v.get('note') in EDGE_REASONS] if self.options['albums'] else []
        # Preserve the historical Boolean recording vote; identity references
        # use separate keys and the existing export-local privacy filter.
        neighbors = [dict(job=self.token('job',p.get('job')), **switches(p,('album','recording','assigned','anchor_assigned','legacy_timing')),
                          route_code=enum(p.get('route_code'),CODES | {'invalid'}),engine=number(p.get('engine')),
                          disc=position(p.get('disc')),position=position(p.get('position')),
                          recording_ref=self.public('recording',p.get('recording_id')) if self.options['detail'] else None,
                          track_ref=self.public('track',p.get('track_id')) if self.options['detail'] else None,
                          history=enum(p.get('history'),HISTORY_STATES),origin=enum(p.get('origin'),ORIGINS),
                          basis=enum(p.get('basis'),('prior_direct','prior_unique','unique','confirmed','none')),
                          reasons=[v for v in seq(p.get('reasons')) if v in NEIGHBOR_REASONS])
                     for p in map(obj,seq(proof.get('neighbors')))] if self.options['albums'] else []
        from .identification_evidence import AXES, STATES as AXIS_STATES, SCOPES
        dimensions = obj(facts.get('evidence_dimensions'))
        return dict(evidence_dimensions=dict(
            states={k:enum(obj(dimensions.get('states')).get(k),AXIS_STATES) for k in AXES},
            scopes=[v for v in seq(dimensions.get('scopes')) if v in SCOPES],
            recording_basis=enum(dimensions.get('recording_basis'),('comparison','audio','claim','unknown')),
            **switches(dimensions,('dependent',))),
            pass_reason=enum(facts.get('pass_reason'),PASS_REASONS),
            arrangement_hits=number(facts.get('arrangement_hits')),
            arrangement_editions=number(facts.get('arrangement_editions')),
            dependencies=[self.token('job',k) for k in seq(proof.get('witnesses'))] if self.options['albums'] else [],
            shared_checks=witnesses['checks'],
            assignment_differences=differences,
            rejected_inputs=rejected,
            neighbors=neighbors,
            edition_comparison=edition_summary,
            manifest_differences=[v for v in seq(facts.get('manifest_differences')) if v in MANIFEST_FIELDS],
            assigned_peer_count=number(proof.get('assigned_peer_count')),
            independent_assigned_peer_count=witnesses['independent'],
            final_independent_peer_count=witnesses['assigned'],
            unassigned_independent_peers=witnesses['unassigned'],
            album_peer_count=number(proof.get('album_peer_count')), recording_peer_count=number(proof.get('peer_count')),
            territory_check=enum(facts.get('territory_check'), ('date','territory','assignment',
                    'support','recording_or_position','manifest','equivalent')),
            search_gaps=measures(obj(facts.get('search_gaps')),d.SEARCH_GAPS),
            recording_competition=dict(
                exact_catalog=enum(recording_proof.get('exact_catalog'),('agrees','conflicts','unavailable')),
                conditional_assignment=dict(status=enum(trial.get('status'),('consistent','unresolved','budget','dependent')),
                    **measures(trial,('matched','independent','margin','collisions','order_breaks'))),
                scope=enum(recording_proof.get('claim_scope'),('multiple','single','none')),
                purpose=enum(recording_proof.get('purpose'),('placement','advisory')),
                **measures(obj(recording_proof.get('metrics')),('expected','timed','recovered','missing','browse_pages','cache_inputs')),
                **switches(recording_proof,('complete','cache_unbound','delayed','over_budget'))),
            positive_comparisons=measures(obj(facts.get('positive_comparisons')),('reused','built','not_reused','reused_bytes','uncertified','not_stored','required','covered','unresolved','certified_excluded','live')),
            frontier_work=measures(obj(facts.get('frontier_work')),('defective','searchable','tracklist_shape','invalid_manifest','missing_release')),
            frontier_defects=[dict(edition=self.public('edition',rid),reason=reason)
                              for rid,reason in obj(facts.get('frontier_defects')).items()
                              if reason in ('tracklist_shape','invalid_manifest','missing_release')] if self.options['albums'] else [],
            targeted_discovery=measures(obj(facts.get('targeted_discovery')),('cached_probe','cached_extra','certified_negative')),
            membership_reuse=measures(obj(facts.get('membership_reuse')),('hits','built','releases_reused','pages_reused','invalidated','uncertified')),
            sparse_discovery=measures(obj(facts.get('sparse_discovery')), SPARSE_FIELDS),
            evidence_graph=measures(obj(facts.get('evidence_graph')),('recording','edition','position','observations','links','recording_unresolved','edition_unresolved','position_unresolved')),
            fallback=measures(obj(facts.get('fallback')),('available','shown','supported','conflicting','filtered','requested','compared','capped','unexamined','excluded_barcode','excluded_group','provisional','offset','window','replayed',
                'scanned','ordered','remaining','pending_fresh','replay_omitted','excluded_slot_recording','excluded_track','excluded_membership','frontier_compared','frontier_remaining','frontier_live_omitted','frontier_new','frontier_reused_excluded','frontier_certified_excluded','frontier_live_compared','frontier_reused_compared')), provider=provider, requirements=requirements, missing_fields=[k for k in d.FIELDS if k in seq(facts.get('missing_fields'))],
            limits=measures(obj(facts.get('policy')),('families','coverage','lead','tolerance')),
            checks={k:[v for v in seq(checks.get(k)) if isinstance(v,str) and v in d.CODES]
                    for k in ('failed','additional','waiting','missing','advisory')},
            folder=self.token('folder',facts.get('folder')),
            album=self.token('album',[fields.get('albumartist'),fields.get('album')]) if fields.get('album') else None,
            quality=enum(facts.get('quality'),('GENUINE','INCONCLUSIVE','TRANSCODED','SUSPICIOUS','FAILED')),
            fields=self.music(fields), alternatives=number(facts.get('alternatives')),
            family=enum(str(facts.get('family')).lower(),('flac','wav','aiff','alac','mp3','aac','ogg','opus','lossless','lossy')),
            **switches(facts,('transient','incomplete','second_pass')))

    def placement_history(self, batch):
        from itertools import groupby
        from .models import Evidence
        if not (self.options['history'] and self.options['detail']):
            return
        jobs = [v.pk for v in batch if v.latest in ('Automatic','Recovered')]
        rows = Evidence.objects.filter(job_id__in=jobs,kind='identity').order_by('job_id','pk')
        events = rows.values_list('job_id','payload__selected__route','payload__selected__route_code',
            'payload__selected__shared_basis','payload__selected__consensus_jobs',
            'payload__local__album_context__engine')
        yield from groupby(events.iterator(chunk_size=32), key=lambda row:row[0])

    def placements(self, events):
        from .witness_history import ROUTES, LEGACY_TIMING, classify
        for _,route,saved,basis,parents,engine in events:
            yield dict(engine=number(engine), route=enum(route,ROUTES), route_code=classify(route,saved),
                legacy_timing=route==LEGACY_TIMING,
                basis=enum(basis,('disjoint','timing','album','slot_disjoint','slot_mixed')),
                dependencies=[self.token('job',k) for k in seq(parents)] if self.options['albums'] else [])

    def outcomes(self, query):
        from django.db.models import Q
        from .identity_progress import projected_outcome
        query = query.annotate(has_gates=~Q(gates={}))
        if not self.options['detail']:
            query = query.defer('gates')
        for batch in batches(query.annotate(source_kind=F('job__kind'),latest=projected_outcome('job__identityprogress__'),
                                            current_job_state=F('job__state'))):
            # Both reads are ordered by source job. Consume one group directly
            # into the outcomes spool before advancing the history cursor.
            history = self.placement_history(batch)
            job, events = next(history, (None, ()))
            for first in batch:
                ref = dict(job=self.token('job',first.pk),observation='first')
                facts = obj(first.diagnostic)
                automatic = first.route != 'Review'
                self.initial['automatic' if automatic else 'review'] += 1
                latest=enum(first.latest,RETRY_RESULTS+('Rechecking','Dismissed','Unavailable','Untracked'))
                job_state=enum(first.current_job_state,('queued','running','failed','blocked','review',
                    'succeeded','cancelled','superseded'))
                self.latest[latest] += 1
                self.job_states[job_state] += 1
                self.latest_job_states[f'{latest}:{job_state}'] += 1
                self.engines[str(first.diagnostic_engine or 'unknown')] += 1
                code = first.diagnostic_code or (
                    'AUTOMATIC' if automatic else d.HISTORICAL_FIRST_CODES.get(first.reason,'OTHER'))
                self.put('outcomes',{**ref,'source':first.source_kind,'date':event_day(first.created_at),
                    'source_day':first.source_day.isoformat(),
                    'automatic':automatic,'primary':enum(code,d.CODES),'engine':first.diagnostic_engine,
                    'profile':enum(first.profile,d.PROFILES),'revised':first.revised,'missing_mask':first.missing,
                    'latest':latest,'job_state':job_state,
                    'snapshot':bool(facts), **self.observation(ref,facts), 'second_pass':first.second_pass,
                    'first_acoustic':enum(first.acoustic,('complete','cooldown','unavailable','disabled','too_short','not_configured'))},
                    placements=self.placements(events) if job==first.pk else ())
                if job==first.pk:
                    job, events = next(history, (None, ()))
                if automatic:
                    # This UUID identifies the original local placement, never
                    # the later job result or a provider's release track.
                    catalog = self.token('local', first.initial_track)
                    selected = None
                    if self.options['detail']:
                        item = obj(facts.get('lead')) or obj(obj(first.gates).get('option'))
                        if item:
                            selected = self.option(item)
                            if catalog:
                                selected['catalog_track'] = catalog
                    self.put('successful',{**ref,'exact_audio':first.route in ('Identical file','Exact decoded audio'),
                        'initial_track':catalog,'selected':selected,
                        'evidence':'recorded' if facts else 'partial_gate' if first.has_gates else 'unavailable'})

    @staticmethod
    def same_as_top(selected, top, key):
        def external(item):
            item = obj(item)
            return (obj(item.get('provider_link')).get(key) or item.get(key)
                    or (item.get('evidence_recording_id') if key=='recording_id' else None))
        a, b = external(selected), external(top)
        return a == b if a and b else None

    @staticmethod
    def exact(item):
        link = obj(item.get('provider_link')) or item
        return tuple(link.get(k) for k in ('recording_id','release_id','track_id'))

    def candidates(self, cases, refs, leads):
        # Only a pair of identifiers for the first original and the exact
        # missing lead label can survive a row. Never retain alternate text.
        leaders, labels = {}, {}
        if not self.options['detail']:
            return leaders, labels
        targets = {pk:self.exact(lead) for pk,lead in leads.items()
                   if self.options['metadata'] and lead and not obj(lead.get('text'))}
        previous = winner = None
        for rid, pk, score, best, data in candidate_stream(list(cases), self.option_fields+CHECK_FIELDS):
            if rid != previous:
                previous, winner, rank = rid, None, 0
            item = obj(data)
            ref = refs[rid]
            original = (not item.get('manual_lookup') and item.get('method') not in ('manual_local','manual_catalog')
                        and d.position(item))
            if original and best != winner:
                rank += 1
                winner = best
                if rank==1 and self.options['history']:
                    link = obj(item.get('provider_link'))
                    leaders[rid] = dict(recording_id=link.get('recording_id') or item.get('recording_id')
                                        or item.get('evidence_recording_id'),
                                        release_id=link.get('release_id') or item.get('release_id'))
            if rid in targets and all(targets[rid]) and self.exact(item)==targets[rid] and obj(item.get('text')):
                music = self.music(item['text'])
                if rid not in labels:
                    labels[rid] = music
                elif labels[rid] != music:
                    labels[rid] = None
            token = self.token('candidate',pk)
            self.put('candidates',{**ref,'id':token,'rank':rank if original else None,'checks':d.checks(item),
                **self.option(item),'score':number(score)})
            self.put('identifiers',{**ref,'source':'candidate','id':token,
                'isrc':self.codes(obj(item.get('identifier_values')).get('isrc')),
                'catalog':enum(item.get('catalog_isrc'),('Exact','Missing','Invalid','Overlapping','Disjoint','Inconsistent')),
                **switches(item,('catalog_isrc_manual',))})
        return leaders, labels

    def reviews(self, query):
        from .models import Job
        for batch in batches(query.annotate(source_kind=F('job__kind')), size=32):
            cases = {case.pk:case for case in batch}
            refs = {case.pk:dict(job=self.token('job',case.job_id),review=self.token('case',case.pk),
                                observation='review') for case in batch}
            for case in batch:
                case.provenance = 'recorded' if case.diagnostic else 'reason_only'
                if not case.diagnostic and case.state=='pending' and case.purpose in ('identity','quality'):
                    # Do not keep the current analyses for a population of old
                    # jobs. Only infer from the exact pending case on this job.
                    data = obj(Job.objects.filter(pk=case.job_id,result__review_id=str(case.pk)).values_list(
                        'result__analysis',flat=True).first())
                    if data.get('album_context'):
                        reason = 'Quality' if case.purpose=='quality' else case.reason
                        inferred = d.observation(data,reason,[])
                        case.diagnostic = inferred['diagnostic']
                        case.diagnostic_engine = inferred['diagnostic_engine']
                        case.provenance = 'linked_pending_analysis'
            leads = {case.pk:obj(obj(case.diagnostic).get('lead')) for case in batch}
            leaders, labels = self.candidates(cases, refs, leads)
            for case in batch:
                ref = refs[case.pk]
                facts = obj(case.diagnostic)
                code = enum(case.cause,d.CODES)
                purpose = enum(case.purpose, ('identity','quality','adopt','unknown'))
                self.causes[code] += 1
                self.purposes[purpose] += 1
                for state in ('additional','missing','waiting','advisory'):
                    for issue in seq(obj(facts.get('checks')).get(state)):
                        if isinstance(issue,str) and issue in d.CODES:
                            self.factors[state+'_'+issue] += 1
                lead = leads[case.pk]
                if labels.get(case.pk):
                    lead = {**lead,'text':labels[case.pk]}
                self.put('reviews',{**ref,'source':case.source_kind,'engine':case.diagnostic_engine,'primary':code,
                    'purpose':purpose,'profile':enum(facts.get('profile'),d.PROFILES),'provenance':case.provenance,
                    'date':event_day(case.created_at),'source_day':case.source_day.isoformat(),
                    'lead':self.option(lead) if lead and self.options['detail'] else None,
                    'state':enum(case.state,('pending','resolved','dismissed','retrying','approved','source_missing')),
                    **self.observation(ref,facts)})
            if self.options['history']:
                self.decisions(cases, refs, leaders)

    def decisions(self, cases, refs, leaders):
        from django.db.models import Exists, OuterRef, TextField
        from django.db.models.fields.json import KT
        from django.db.models.functions import Cast
        from .reviews import original_rank
        detail = self.options['detail']
        rows = ReviewDecision.objects.filter(review_id__in=list(cases)).defer('decision').annotate(
            info=projection('event',EVENT_FIELDS),
            choice=projection('selected',self.option_fields if detail else RANK_FIELDS))
        if detail:
            # A recorded key must name a candidate on this very review. If a
            # saved snapshot conflicts, keep the relationship unknown. Compare
            # as text so malformed historical JSON can never overflow bigint.
            matching = ReviewCandidate.objects.filter(review_id=OuterRef('review_id'),
                evidence=OuterRef('decision__candidate')).alias(
                    stored_id=Cast('pk',TextField())).filter(stored_id=OuterRef('saved_id'))
            rows = rows.alias(saved_id=KT('decision__candidate_id')).annotate(linked=Exists(matching))
        for event in rows.order_by('review_id','pk').iterator(chunk_size=32):
            rid = event.review_id
            info = obj(event.info)
            selected = obj(event.choice)
            action = enum(info.get('action'),('approve','dismiss','retry','reconsider','automatic_reconsider',
                                             'playback_only','manual','group_approve','approve_group','queue_retry','retry_outcome'))
            label = enum(info.get('original_rank'),d.RANK_LABELS)
            estimate = None
            if action == 'approve' and selected.get('method')=='manual_local':
                label = 'manual_unranked'
            elif action == 'approve' and 'original_rank' not in info and selected:
                # Only legacy approvals need a second, narrow scan. Agreement
                # remembers at most the first two distinct original positions.
                rank = original_rank(cases[rid], selected)
                if rank in ('top','second','lower'):
                    estimate = rank
            if action=='retry_outcome':
                engine = number(info.get('engine'))
                outcome = enum(info.get('outcome'),RETRY_RESULTS)
                self.retry_outcomes[f'{engine if engine is not None else "unknown"}:{outcome}'] += 1
            if event.actor_id and action=='approve':
                self.manual[label] += 1
                if estimate:
                    self.estimated_ranks[estimate] += 1
            self.put('decisions',{**refs[rid],'action':action,'human':bool(event.actor_id),
                'date':event_day(event.created_at),'comparison':label,
                'estimated_comparison':estimate,
                'event':self.token('decision',event.pk),
                'retry_event':self.token('decision',info.get('retry_event')),
                'batch':self.token('batch',info.get('batch')),
                'from_engine':number(info.get('from_engine')),
                'from_code':enum(info.get('from_code'),d.CODES),
                'outcome':enum(info.get('outcome'),RETRY_RESULTS),
                'engine':number(info.get('engine')),
                'next_review':self.token('case',info.get('next_review')),
                'next_code':enum(info.get('next_code'),d.CODES),
                'sparse_discovery':measures(obj(info.get('sparse_discovery')), SPARSE_FIELDS),
                'artist_browse_recovered':switches(info,('artist_browse_recovered',)).get('artist_browse_recovered'),
                'rank_at_decision':'original_rank' in info,
                'same_recording_as_top':self.same_as_top(selected,leaders.get(rid),'recording_id') if detail else None,
                'same_edition_as_top':self.same_as_top(selected,leaders.get(rid),'release_id') if detail else None,
                'candidate_id':self.token('candidate',info.get('candidate_id')) if detail and event.linked else None,
                'selected':self.option(selected) if detail and selected else None})


def archive(first, cases, filters, scope, kind, params, *, selection_current=None):
    started = timezone.now()
    from .configuration import effective
    from .storage_budget import release_connection
    zone = timezone.get_current_timezone()
    config = effective()
    release_connection()
    settings = {**measures(config,('IDENTIFY_ACOUSTID_MIN','IDENTIFY_DURATION_MS','IDENTIFY_GROUP_MS',
                                   'IDENTIFY_MARGIN','IDENTIFY_COVERAGE','IDENTIFY_CORROBORATION')),
                **switches(config,('IDENTIFY_ACOUSTID','IDENTIFY_CATALOG','IDENTIFY_FILENAME_HINTS',
                                   'IDENTIFY_EXACT_BYTES','IDENTIFY_EXACT_PCM','IDENTIFY_FILENAME_REVIEW')),
                'profile':enum(config.get('IDENTIFY_PROFILE'),d.PROFILES),
                'musicbrainz':enum(config.get('IDENTIFY_MUSICBRAINZ'),('standard','ids','suggest','off'))}
    try:
        version = (Path(__file__).resolve().parents[2]/'VERSION').read_text(encoding='ascii').strip()
    except (OSError,UnicodeError):
        version = 'unknown'
    target = TemporaryFile()
    def changed():
        target.close()
        return HttpResponse('The selected reviews, sources or suggestions changed. '
                            'Reload the list and select the current rows again.',
                            status=409, content_type='text/plain; charset=utf-8',
                            headers={'Cache-Control':'private, no-store'})

    try:
        with ExitStack() as stack:
            writer = Writer(stack,params)
            source_day = TruncDate('job__created_at', tzinfo=zone)
            selected = filters.get('selected_count') if scope == 'selected' else None
            try:
                if scope == 'selected' and (not selected or not selection_current
                        or not selection_current(writer.options['detail'])):
                    return changed()
                writer.outcomes(first.filter(created_at__lte=started).annotate(source_day=source_day))
                writer.reviews(cases.filter(created_at__lte=started).annotate(source_day=source_day))
                if scope == 'selected' and writer.counts['reviews'] != selected:
                    return changed()
            finally:
                # No cursor or pool slot is needed while compressing the
                # private spools, writing the archive or waiting for a client.
                release_connection()
            applied = {k:str(filters[k]) for k in ('source','engine','profile','start','end') if filters.get(k)}
            applied.update(timezone=str(zone), pending=bool(filters.get('pending')),
                           cause=enum(filters['cause'],d.CODES) if filters.get('cause') else None,
                           selected_count=selected, review_purpose=kind)
            if 'inbox_path_filter' in filters:
                from .review_comparison import TOPICS
                applied.update(inbox_path_filter=bool(filters['inbox_path_filter']),
                               inbox_topic=enum(filters['inbox_topic'], TOPICS)
                               if filters.get('inbox_topic') else None)
            manifest = dict(schema=2, application='TrackSpindle',version=version,scope=scope,review_type=kind,
                cause=applied['cause'], review_count=writer.counts['reviews'],
                created=started.isoformat(),finished=timezone.now().isoformat(), options=writer.options,
                include_successful=scope=='successful' or (scope=='all' and 'success' in params),
                filters=applied,
                notes=['Source-job creation days (source_day) filter both populations, inclusive of both dates.',
                       'Event dates use the filter time zone and may be outside that source range. Archive timestamps use UTC.',
                       'Review purpose, review state and cause filters apply to reviews only.',
                       'Live bounded reads. Decisions can change during generation.',
                       'Summaries include recorded checks, counts and anonymous references where available.',
                       'History adds review decisions and retry outcomes. Detail adds candidate projections and links.',
                       'Worker placement history requires both detail and history. Album evidence is a separate option.',
                       'Music metadata adds identifying fields only in enabled sections.',
                       'First outcomes and review events overlap. Never sum them as files.',
                       'Retry events by engine count decision rows, not unique sources or accuracy.',
                       'Rechecking includes queued and running retries with a recorded request.',
                       'A terminal retry failure or block records the job outcome without deciding identity.',
                       'Unknown historical evidence is not a passed or failed check.',
                       'Only recorded top, second and lower comparisons count toward agreement.',
                       'Manually created placements are unranked. Older retained-candidate estimates overlap unknown approvals and are reported separately.',
                       'Identifiers are archive-local unless detailed public music metadata was requested.'])
            total = writer.counts['outcomes']
            success = writer.counts['successful']
            summary = dict(records={name:writer.counts[name] for name in writer.files},
                review_reasons=writer.causes,review_purposes=writer.purposes,manual_approvals=writer.manual,
                estimated_approval_ranks=writer.estimated_ranks,
                first_outcomes=writer.initial, latest_status=writer.latest, current_job_states=writer.job_states,
                latest_status_by_job_state=writer.latest_job_states, first_engines=writer.engines,
                review_factors=writer.factors,retry_events_by_engine_outcome=writer.retry_outcomes,
                first_automatic_percent=round(100*success/total,2) if scope=='all' and 'success' in params and total else None)
            with ZipFile(target,'w',compression=ZIP_DEFLATED,compresslevel=4) as out:
                for name, data in [('manifest',manifest),('summary',summary),('settings',settings),
                                   ('provider-summary',dict(observations=writer.providers))]:
                    out.writestr(name+'.json',json.dumps(data,indent=2,allow_nan=False))
                csv = ['population,category,count'] + [f'{group},{code},{count}' for group,rows in
                    [('records',summary['records']),('reviews',writer.causes),('purposes',writer.purposes),
                     ('approvals',writer.manual),
                     ('estimated_approval_ranks',writer.estimated_ranks),
                     ('first',writer.initial),('latest',writer.latest),('job_state',writer.job_states),
                     ('latest_job_state',writer.latest_job_states),('factors',writer.factors),('retry_events',writer.retry_outcomes)]
                    for code,count in sorted(rows.items())]
                out.writestr('summary.csv','\r\n'.join(csv)+'\r\n')
                for name, handle in writer.files.items():
                    handle.seek(0)
                    with out.open(name+'.jsonl','w',force_zip64=True) as entry:
                        shutil.copyfileobj(handle,entry,1024*256)
        # Re-read after the ZIP is complete, before handing off any bytes.
        if scope == 'selected':
            try:
                if not selection_current(writer.options['detail']):
                    return changed()
            finally:
                release_connection()
        target.seek(0)
        response = FileResponse(target,as_attachment=True,content_type='application/zip',
            filename=timezone.localtime(started,zone).strftime('TrackSpindle-diagnostics-%Y%m%d-%H%M%S.zip'))
        response['Cache-Control']='private, no-store'
        response['X-Content-Type-Options']='nosniff'
        return response
    except BaseException:
        target.close()
        raise

