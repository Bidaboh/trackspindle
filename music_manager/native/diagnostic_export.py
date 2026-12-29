"""Bounded read-only archive generation. Never serialize a model or an arbitrary JSON subtree."""
from collections import Counter, defaultdict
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
from django.http import FileResponse
from django.utils import timezone

from . import diagnostics as d
from .identifiers import canonical
from .metadata_fields import safe_display
from .models import ReviewDecision, ReviewCandidate


def obj(x):
    return x if isinstance(x, dict) else {}


def seq(x):
    return x if isinstance(x, list) else []


def number(x):
    return x if type(x) in (float, int) and math.isfinite(x) else None


def enum(x, allowed):
    return x if isinstance(x,str) and x in allowed else 'unknown'


SPARSE_FIELDS = (
                'queries','recordings','releases','capped','unexamined','artist_pages','artist_matches',
                'artist_releases','artist_cache_hits','exact_editions','new_editions','artist_incomplete',
                'related_editions','new_candidates','selected_from_browse')


def measures(row, keys):
    return {k:number(row[k]) for k in keys if k in row}


def switches(row, keys):
    return {k:row[k] for k in keys if type(row.get(k)) is bool}


def batches(rows):
    # Short independent keyset reads. No DB transaction while compressing or downloading.
    cursor = None
    while True:
        chunk = list((rows.filter(pk__gt=cursor) if cursor else rows).order_by('pk')[:100])
        if not chunk:
            return
        cursor = chunk[-1].pk
        yield chunk


class Writer:
    def __init__(self, stack, params):
        self.files = {name:stack.enter_context(TemporaryFile()) for name in
                      ('reviews','outcomes','candidates','recordings','albums','identifiers','decisions','successful')}
        self.key = secrets.token_bytes(32)
        self.counts = Counter()
        self.causes = Counter()
        self.providers = Counter()
        self.manual = Counter()
        self.initial = Counter()
        self.latest = Counter()
        self.job_states = Counter()
        self.latest_job_states = Counter()
        self.engines = Counter()
        self.retry_outcomes = Counter()
        self.factors = Counter()
        self.options = {key:(key in params or params.get('scope') in ('selected','filtered') and key!='metadata')
                        for key in ('detail','history','albums','metadata')}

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

    def put(self, name, row):
        self.files[name].write((json.dumps(row,allow_nan=False,ensure_ascii=True)+'\n').encode())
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
                       for v in map(obj,seq(facts.get('assignment_differences')))]
        rejected = [dict(job=self.token('job',v.get('job')),reason=v['note'],**switches(v,('provisional',)))
                    for v in map(obj,seq(facts.get('rejected_inputs'))) if v.get('note') in EDGE_REASONS]
        # Preserve the historical Boolean recording vote; identity references
        # use separate keys and the existing export-local privacy filter.
        neighbors = [dict(job=self.token('job',p.get('job')), **switches(p,('album','recording','assigned','anchor_assigned','legacy_timing')),
                          route_code=enum(p.get('route_code'),CODES | {'invalid'}),engine=number(p.get('engine')),
                          disc=position(p.get('disc')),position=position(p.get('position')),
                          recording_ref=self.public('recording',p.get('recording_id')),
                          track_ref=self.public('track',p.get('track_id')),
                          history=enum(p.get('history'),HISTORY_STATES),origin=enum(p.get('origin'),ORIGINS),
                          basis=enum(p.get('basis'),('prior_direct','prior_unique','unique','confirmed','none')),
                          reasons=[v for v in seq(p.get('reasons')) if v in NEIGHBOR_REASONS])
                     for p in map(obj,seq(proof.get('neighbors')))]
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
            shared_checks=switches(obj(facts.get('shared_checks')),d.SHARED_CHECKS),
            assignment_differences=differences if self.options['albums'] else [],
            rejected_inputs=rejected if self.options['albums'] else [],
            neighbors=neighbors if self.options['albums'] else [],
            edition_comparison=edition_summary,
            manifest_differences=[v for v in seq(facts.get('manifest_differences')) if v in MANIFEST_FIELDS],
            assigned_peer_count=number(proof.get('assigned_peer_count')),
            independent_assigned_peer_count=number(proof.get('independent_assigned_peer_count')),
            unassigned_independent_peers=(max(0,proof['peer_count']-proof['assigned_peer_count'])
                if type(proof.get('peer_count')) is int and type(proof.get('assigned_peer_count')) is int else None),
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
                              if reason in ('tracklist_shape','invalid_manifest','missing_release')],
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

    def outcomes(self, query):
        for batch in batches(query.annotate(source_kind=F('job__kind'),latest=F('job__identityprogress__outcome'),
                                            current_job_state=F('job__state'))):
            # Project historical worker events independently of first-outcome
            # snapshots. Never export payloads, internal IDs or raw file paths.
            from .models import Evidence
            from .witness_history import ROUTES, LEGACY_TIMING, classify
            history = defaultdict(list)
            if self.options['detail']:
                rows = Evidence.objects.filter(job_id__in=[v.pk for v in batch
                    if v.latest in ('Automatic','Recovered')],kind='identity').order_by('pk')
                for pk,route,saved,basis,parents,engine in rows.values_list('job_id','payload__selected__route',
                        'payload__selected__route_code',
                        'payload__selected__shared_basis','payload__selected__consensus_jobs',
                        'payload__local__album_context__engine'):
                    history[pk].append(dict(engine=number(engine),
                        route=enum(route,ROUTES), route_code=classify(route,saved),
                        legacy_timing=route==LEGACY_TIMING,
                        basis=enum(basis,('disjoint','timing','album','slot_disjoint','slot_mixed')),
                        dependencies=[self.token('job',k) for k in seq(parents)] if self.options['albums'] else []))
            for first in batch:
                ref = dict(job=self.token('job',first.pk),observation='first')
                facts = obj(first.diagnostic)
                automatic = first.route != 'Review'
                self.initial['automatic' if automatic else 'review'] += 1
                latest=enum(first.latest,('Automatic','Recovered','Manual','Pending','Rechecking','Dismissed'))
                job_state=enum(first.current_job_state,('queued','running','failed','blocked','review',
                    'succeeded','cancelled','superseded'))
                self.latest[latest] += 1
                self.job_states[job_state] += 1
                self.latest_job_states[f'{latest}:{job_state}'] += 1
                self.engines[str(first.diagnostic_engine or 'unknown')] += 1
                code = first.diagnostic_code or ('AUTOMATIC' if automatic else d.reason_code(first.reason))
                self.put('outcomes',{**ref,'source':first.source_kind,'date':first.created_at.date().isoformat(),
                    'automatic':automatic,'primary':enum(code,d.CODES),'engine':first.diagnostic_engine,
                    'profile':enum(first.profile,d.PROFILES),'revised':first.revised,'missing_mask':first.missing,
                    'latest':latest,'job_state':job_state,
                    'placement_history':history[first.pk], 'snapshot':bool(facts), **self.observation(ref,facts), 'second_pass':first.second_pass,
                    'first_acoustic':enum(first.acoustic,('complete','cooldown','unavailable','disabled','too_short','not_configured'))})
                if automatic:
                    self.put('successful',{**ref,'exact_audio':first.route in ('Identical file','Exact decoded audio'),
                        'selected':self.option(obj(facts.get('lead')) or obj(obj(first.gates).get('option'))),
                        'evidence':'recorded' if facts else 'partial_gate' if first.gates else 'unavailable'})

    @staticmethod
    def same_as_top(selected, top, key):
        def external(item):
            item = obj(item)
            return (obj(item.get('provider_link')).get(key) or item.get(key)
                    or (item.get('evidence_recording_id') if key=='recording_id' else None))
        a, b = external(selected), external(top)
        return a == b if a and b else None

    def reviews(self, query):
        from .review_comparison import RANKING
        for batch in batches(query.annotate(source_kind=F('job__kind'))):
            ids = [case.pk for case in batch]
            # Only use a live analysis for the pending review it actually names.
            from .models import Job
            legacy = [r.job_id for r in batch if not r.diagnostic and r.state=='pending']
            current = {str(rid):obj(data) for rid,data in Job.objects.filter(pk__in=legacy).values_list(
                'result__review_id','result__analysis')}
            decisions = defaultdict(list)
            if self.options['history']:
                for event in ReviewDecision.objects.filter(review_id__in=ids).order_by('pk'):
                    decisions[event.review_id].append(event)
            ranks = defaultdict(dict)
            leaders = {}
            lead_text = {}
            refs = {case.pk:dict(job=self.token('job',case.job_id),review=self.token('case',case.pk),
                                observation='review') for case in batch}
            if self.options['detail'] or decisions:
                rows = ReviewCandidate.objects.filter(review_id__in=ids).order_by('review_id', *RANKING)
                for candidate in rows.iterator(chunk_size=100):
                    item = obj(candidate.evidence)
                    ref = refs[candidate.review_id]
                    key = d.position(item)
                    rank = None
                    if key and not item.get('manual_lookup') and item.get('method') not in ('manual_local','manual_catalog'):
                        seen = ranks[candidate.review_id]
                        rank = seen.setdefault(key,len(seen)+1)
                        leaders.setdefault(candidate.review_id,item)
                    if self.options['detail']:
                        link = obj(item.get('provider_link')) or item
                        if all(link.get(k) for k in ('recording_id','release_id','track_id')):
                            exact = (candidate.review_id,link['recording_id'],link['release_id'],link['track_id'])
                            music = obj(item.get('text'))
                            if music and exact not in lead_text:
                                lead_text[exact] = music
                            elif music and lead_text.get(exact) != music:
                                lead_text[exact] = None
                        token = self.token('candidate',candidate.pk)
                        self.put('candidates',{**ref,'id':token,'rank':rank,'checks':d.checks(item),
                            **self.option(item),'score':number(candidate.score)})
                        self.put('identifiers',{**ref,'source':'candidate','id':token,
                            'isrc':self.codes(obj(item.get('identifier_values')).get('isrc')),
                            'catalog':enum(item.get('catalog_isrc'),('Exact','Missing','Invalid','Overlapping','Disjoint','Inconsistent')),
                            **switches(item,('catalog_isrc_manual',))})
            for case in batch:
                ref = refs[case.pk]
                facts = obj(case.diagnostic)
                engine = case.diagnostic_engine
                provenance = 'recorded' if facts else 'reason_only'
                code = case.diagnostic_code or d.reason_code(case.reason)
                if not facts and str(case.pk) in current:
                    data = current[str(case.pk)]
                    if data.get('album_context'):
                        inferred = d.observation(data,case.reason,[])
                        facts = inferred['diagnostic']
                        engine = inferred['diagnostic_engine']
                        provenance = 'linked_pending_analysis'
                if case.reason.startswith('Quality'):
                    code = 'QUALITY_REVIEW'
                code = enum(code,d.CODES)
                self.causes[code] += 1
                for state in ('additional','missing','waiting','advisory'):
                    for issue in seq(obj(facts.get('checks')).get(state)):
                        if isinstance(issue,str) and issue in d.CODES:
                            self.factors[state+'_'+issue] += 1
                lead = obj(facts.get('lead'))
                if lead and not obj(lead.get('text')) and self.options['detail']:
                    exact = (case.pk,lead.get('recording_id'),lead.get('release_id'),lead.get('track_id'))
                    if lead_text.get(exact):
                        lead = {**lead,'text':lead_text[exact]}
                self.put('reviews',{**ref,'source':case.source_kind,'engine':engine,'primary':code,
                    'profile':enum(facts.get('profile'),d.PROFILES),'provenance':provenance,
                    'date':case.created_at.date().isoformat(),
                    'lead':self.option(lead) if lead and self.options['detail'] else None,
                    'state':enum(case.state,('pending','resolved','dismissed','retrying','approved','source_missing')),
                    **self.observation(ref,facts)})
                for event in decisions[case.pk]:
                    info = obj(event.decision)
                    selected = obj(info.get('candidate'))
                    rank = ranks[case.pk].get(d.position(selected))
                    action = enum(info.get('action'),('approve','dismiss','retry','reconsider','automatic_reconsider',
                                                     'playback_only','manual','group_approve','approve_group','retry_outcome'))
                    label = enum(info.get('original_rank'),('top','second','lower','manual_search'))
                    if action != 'retry_outcome' and 'original_rank' not in info and rank:
                        label = 'top' if rank==1 else 'second' if rank==2 else 'lower'
                    if action=='retry_outcome':
                        engine = number(info.get('engine'))
                        outcome = enum(info.get('outcome'),('Pending','Recovered','Manual','Automatic'))
                        self.retry_outcomes[f'{engine if engine is not None else "unknown"}:{outcome}'] += 1
                    if event.actor_id and action=='approve':
                        self.manual[label] += 1
                    self.put('decisions',{**ref,'action':action,'human':bool(event.actor_id),
                        'date':event.created_at.date().isoformat(),'comparison':label,
                        'event':self.token('decision',event.pk),
                        'retry_event':self.token('decision',info.get('retry_event')),
                        'batch':self.token('batch',info.get('batch')),
                        'from_engine':number(info.get('from_engine')),
                        'from_code':enum(info.get('from_code'),d.CODES),
                        'outcome':enum(info.get('outcome'),('Pending','Recovered','Manual','Automatic')),
                        'engine':number(info.get('engine')),
                        'next_review':self.token('case',info.get('next_review')),
                        'next_code':enum(info.get('next_code'),d.CODES),
                        'sparse_discovery':measures(obj(info.get('sparse_discovery')), SPARSE_FIELDS),
                        'artist_browse_recovered':switches(info,('artist_browse_recovered',)).get('artist_browse_recovered'),
                        'rank_at_decision':'original_rank' in info,
                        'same_recording_as_top':self.same_as_top(selected,leaders.get(case.pk),'recording_id'),
                        'same_edition_as_top':self.same_as_top(selected,leaders.get(case.pk),'release_id'),
                        'selected':self.option(selected) if selected else None})


def archive(first, cases, filters, scope, kind, params):
    started = timezone.now()
    from .configuration import effective
    config = effective()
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
    try:
        with ExitStack() as stack:
            writer = Writer(stack,params)
            writer.outcomes(first.filter(created_at__lte=started))
            writer.reviews(cases.filter(created_at__lte=started))
            manifest = dict(schema=1, application='TrackSpindle',version=version,scope=scope,review_type=kind,
                cause=enum(params.get('cause'),d.CODES) if scope=='filtered' else None,
                created=started.isoformat(),finished=timezone.now().isoformat(), options=writer.options,
                include_successful=scope=='successful' or (scope=='all' and 'success' in params),
                filters={k:str(filters[k]) for k in ('source','engine','profile','start','end') if filters.get(k)},
                notes=['Current installation. Source-job dates filter both populations.',
                       'Live bounded reads. Decisions can change during generation.',
                       'First outcomes and review events overlap. Never sum them as files.',
                       'Retry events by engine count decision rows, not unique sources or accuracy.',
                       'Latest identification status is independent of current job state; Rechecking is not necessarily running.',
                       'Unknown historical evidence is not a passed or failed check.',
                       'Ranks without a recorded approval comparison are estimates from retained candidates.',
                       'Identifiers are archive-local unless detailed public music metadata was requested.'])
            total = writer.counts['outcomes']
            success = writer.counts['successful']
            summary = dict(records={name:writer.counts[name] for name in writer.files},
                review_reasons=writer.causes,manual_approvals=writer.manual,
                first_outcomes=writer.initial, latest_status=writer.latest, current_job_states=writer.job_states,
                latest_status_by_job_state=writer.latest_job_states, first_engines=writer.engines,
                review_factors=writer.factors,retry_events_by_engine_outcome=writer.retry_outcomes,
                first_automatic_percent=round(100*success/total,2) if scope=='all' and 'success' in params and total else None)
            with ZipFile(target,'w',compression=ZIP_DEFLATED,compresslevel=4) as out:
                for name, data in [('manifest',manifest),('summary',summary),('settings',settings),
                                   ('provider-summary',dict(observations=writer.providers))]:
                    out.writestr(name+'.json',json.dumps(data,indent=2,allow_nan=False))
                csv = ['population,category,count'] + [f'{group},{code},{count}' for group,rows in
                    [('records',summary['records']),('reviews',writer.causes),('approvals',writer.manual),
                     ('first',writer.initial),('latest',writer.latest),('job_state',writer.job_states),
                     ('latest_job_state',writer.latest_job_states),('factors',writer.factors),('retry_events',writer.retry_outcomes)]
                    for code,count in sorted(rows.items())]
                out.writestr('summary.csv','\r\n'.join(csv)+'\r\n')
                for name, handle in writer.files.items():
                    handle.seek(0)
                    with out.open(name+'.jsonl','w',force_zip64=True) as entry:
                        shutil.copyfileobj(handle,entry,1024*256)
        target.seek(0)
        response = FileResponse(target,as_attachment=True,content_type='application/zip',
            filename=started.strftime('TrackSpindle-diagnostics-%Y%m%d-%H%M%S.zip'))
        response['Cache-Control']='private, no-store'
        response['X-Content-Type-Options']='nosniff'
        return response
    except BaseException:
        target.close()
        raise

