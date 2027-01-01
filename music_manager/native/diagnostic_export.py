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
from .decision_guidance import guidance, next_check
from . import search_metrics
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


ANALYSIS_GUIDE = '''TrackSpindle identification decision analysis

Start with summary.json / decision_analysis. First outcomes count jobs. Reviews
count events and may repeat the same job. Keep these populations separate.
Use observation + job for first outcomes and observation + review for reviews.
Join those keys across decision-analysis.jsonl, match-candidates.jsonl and
the standard files. Recording, edition and track references link placements
within this ZIP. Anonymous references change on every download. An optional
stable_source is linkable across exports with the same site key, location and
source bytes. A missing key means the original file could not be bound.

Blockers list the primary decision first, then search gaps and unmet checks.
Evidence needed describes the next check. Resolving one may reveal another.
Candidate steps and audio checks identify where individual proposals stopped.
A provisional recording never grants placement. A staff return records a
challenge. Only a recorded resolution establishes a changed or restored track.

remaster_checks lists each edition's source and witness counts, rejected evidence and last family check.
A verified family still needs audio, placement and registration checks.
Registration identifies a failed final check and the attempted slot, not an accepted placement.
decision-analysis.jsonl records the attempt settings and final gate if available.
settings.json describes the export date. The gate proposal can differ from the
highest display score. Upstream means no final gate was recorded. Prerequisite
and profile identify rejected gates. Downstream means registration stopped
after the gate passed. Consult primary and the recorded checks for the reason.
Missing or unknown data does not mean a check passed. Earlier runs may lack
candidate traces. An ordinary match can succeed without invoking Best match.

match-candidates.jsonl records the step each Best match candidate reached.
A blocker names the first unmet condition. Contender means it reached comparison.
Lower preference names the deciding factor. Proposed still requires live checks.
Peers count independent recordings, copies share a position, disputed counts
unresolved repeated positions and occupied flags a competing slot claim.
Candidate steps count alternatives, not songs. Use decisions.jsonl for manual
outcomes. Neither acceptance rates nor display scores establish accuracy.

In search_totals, strategy_cached and strategy_joined (for example release_detail_cached)
count lookups served without a separate network request. membership_pages_reused counts
validated pages served by the membership cache. Deferred counts measure work left for
later, not guaranteed network savings. A lead may require zero or multiple requests.
In remaster_checks, details link peer jobs and their rejection or rival evidence.
Rival timing values are absolute differences in milliseconds. An outside-edition
recording has no position on that edition. Collision claimants are in albums.jsonl.
edition_check describes the comparison of otherwise viable alternatives.
search_totals is cumulative per source job as of export, across measured
attempts only. Count it once per job. Null means no measured attempts.
Elapsed milliseconds cover identification including provider waits within
a pass, excluding time parked in the queue. Requests count HTTP attempts.
Cache hits count validated responses including cache-only release lookups.
New and repeated count live fallback comparisons by release within a job.
Reused means exact projection replay. Cache rechecks recompute comparisons.
In positive_comparisons, changed peer, policy, source, acoustic and membership
flags compare with the prior continuation. Other rejection counts describe
individual stored projections. An omitted field is not evidence of success.

For the all population, processing-jobs.jsonl lists failed, blocked, queued
and running source jobs, including those without first outcomes. Join their
processing-attempts.jsonl rows by job. These are separate counts, not extra
identifications. A better_version_exists block preserves a superior copy.
Other blocks are not necessarily failures. Steps and discovery details reflect
the last saved checkpoint. An attempt may predate the recorded engine or
profile. Raw errors, paths, queries and connection details are withheld.
Engine and profile filters use saved checkpoint values when present, otherwise
first outcome values. Missing values cannot match a filter. Review purpose
does not filter processing jobs. Excluding successful first outcomes also
excludes their processing rows.

Complete analysis with successful sources included adds population rates over
original source jobs. all_jobs includes correction_jobs and return_jobs,
which are excluded from total. Automatic, first_review and without_outcome partition that
population. Current job states overlap those counts. The legacy first outcome
percentage includes decided sources only. Counts describe jobs, not songs.
Compare albums.jsonl decision-time coverage with edition-distribution.jsonl
by edition. Current managed positions count once across pre-share and playback.
They do not establish quality or publication eligibility. Collision evidence
links archive-local source jobs. Unknown historical collisions have no links.
Edition reconciliation rows describe attempts, including deferred corrections.
A queued correction still needs successful retention.
yield_attempts counts attempts with MusicBrainz response measurements.
New pages introduced at least one ID during this attempt. Repeat pages
introduced none. Empty pages contained no IDs. Detail responses count new,
repeated or absent compatible recording and slot candidates after comparison.
Unassessed details had no completed comparison. Cache hits and joined calls
are excluded from network response counts. Novelty resets on each attempt.
Strategy requests include attempts without usable responses. Release detail
yield counts compatible candidates. Recording detail yield counts distinct
lookups. Excluded and unassessed details are separate. detail_conflict and
detail_no_slot subdivide detail_no_candidate. timed_attempts identifies
timing coverage. Durations in milliseconds include SQL execution, network,
pacing and shared lookup waits within identification. Do not sum them to
estimate job duration. Older attempts can lack these measurements.
better_fit flags a lower ranked candidate matching source totals with the
same recording and position and measured timing when the leader conflicts
on totals. This is a review hint only. cover_delivery counters cover one
web process and reset on restart. They are independent of source filters.

provider_health and provider-attempts.jsonl cover original jobs in complete
analysis with successful sources included. Join by job and attempt. Network
counts begin with Engine 79. A request without a recorded response stays
unclassified. A cache hit or suppressed circuit request is not a live call.
First acoustic unavailable includes cooldowns and may include local failures.
Provider evidence uses fixed error categories and numeric HTTP status. Blocked
routes lacked provider evidence. Other conflicts can still prevent placement.
Alerts flag at least half unavailable or failed among five or more observations
or requests, or a confirmed user-key requirement. These are investigation hints.
Do not sum first outcomes and review history or repeated job search totals.
artwork-search.jsonl joins edition-distribution by catalog_edition. Each row
shows the last search and current record separately. Found does not mean
installed. Unknown includes editions predating search tracking. Borrowed
covers never imply that the audio belongs on the artwork donor release.
Engine 83 slot_timed measures coverage. slot_queue_ms is time in the worker
line. slot_sleep_ms measures MusicBrainz reservation sleeps. Both overlap
pacing_ms. slot_ahead sums queue depth observations. variant_leads counts
generated alternatives before the advisory cap. These are not HTTP calls.
'''


RETRY_RESULTS = ('Pending','Recovered','Manual','Automatic','Retry failed','Retry blocked',
                 'Retry cancelled','Retry superseded','Unknown')


SPARSE_FIELDS = (
                'album_queries','album_pages','album_cache_hits','album_variants','album_editions',
                'artist_scoped','release_groups','group_editions','peer_editions','extended_editions','version_queries',
                'queries','recordings','releases','capped','unexamined','artist_pages','artist_matches',
                'artist_releases','artist_cache_hits','exact_editions','new_editions','artist_incomplete',
                'related_editions','new_candidates','selected_from_browse','layout_incomplete')


def measures(row, keys):
    return {k:number(row[k]) for k in keys if k in row}


def switches(row, keys):
    return {k:row[k] for k in keys if type(row.get(k)) is bool}


PROCESSING_STEPS = ('queued','analyzing_audio','audio_analyzed','waiting_for_album','waiting_for_slot','waiting_for_album_inputs',
    'waiting_for_provider','waiting_for_identity_search','retaining','retention_disabled','review_hold_disabled',
    'existing_version_conflict','quality_conflict','equal_lossy_quality','competing_versions','destination_conflict',
    'better_version_exists','existing_playback_version','partial_retention','metadata_required',
    'adopted_version_protected','pending_track_operation','retained','adopted_identity')


def attempt_class(row):
    # Never echo exception text. Recognize only complete legacy signatures.
    if row.failure_category=='Identification error' or row.error.strip()=="cannot access local variable 'budget' where it is not associated with a value":
        return 'identification_error'
    if row.failure_category=='Database value too long' or re.fullmatch(
            r'value too long for type character varying\([0-9]+\)', row.error.strip()):
        return 'database_value_too_long'
    if row.outcome=='album_busy' or row.error.strip()=='Album inputs changed or are busy. Retry identification.':
        return 'album_contention'
    if row.outcome in ('album_wait','provider_wait','search_wait','interrupted'):
        return row.outcome
    if not row.error and not row.failure_category:
        return 'none_recorded'
    return enum(row.failure_category,('Provider delay','Missing file','Permission denied','Timeout',
        'Connection error','Other I/O error','Invalid value','Other exception','Scratch space limit'))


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
    'layout_evidence','version_sources','duration_source','release_group','remaster_family','calendar_conflicts')
CHECK_FIELDS = ('local_comparison','catalog_isrc','catalog_isrc_manual','identifier_values',
                'filename_conflicts','automatic_block')
EVENT_FIELDS = ('action','track','prior_best_match','edition_reconciliation','original_rank','candidate_id','retry_event','batch','from_engine','from_code',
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
        self.cutoff = timezone.now()
        self.stack = stack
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
        self.link_sources = params.get('stable_sources') in ('1','on','true')
        if self.link_sources:
            self.options['stable_sources']=True
        self.analysis_counts = {}
        if params.get('analysis') in ('1','on','true'):
            self.options.update(analysis=True, detail=True, history=True, albums=True)
            for name in ('decision-analysis','match-candidates'):
                self.files[name] = stack.enter_context(TemporaryFile())
            for population in ('first','review'):
                self.analysis_counts[population] = {k:Counter() for k in
                    ('stage','stage_by_reason','match_result','candidate_steps','evidence','discovery','search_gaps','comparison_work','audio_checks','registration','unresolved_recordings')}
        self.option_fields = OPTION_FIELDS + (('text','version_recording_title') if self.options['metadata'] else ())

    def token(self, kind, value):
        if not value:
            return None
        return blake2b((kind+'|'+str(value)).encode(), key=self.key, digest_size=16).hexdigest()

    def source_refs(self, ids):
        if not self.link_sources:
            return {}
        from django.utils.crypto import salted_hmac
        from .models import Job
        # Never pair an old job with the current occupant of a reused path.
        rows = Job.objects.filter(pk__in=ids,generation=F('location__generation'),
            signature=F('location__signature'),location__asset__isnull=False).values_list(
                'pk','location__path_key','location__asset__sha256')
        return {job:salted_hmac('trackspindle.diagnostics.source.v1',path+'|'+sha,
                                algorithm='sha256').hexdigest()[:32]
                for job,path,sha in rows if path and sha}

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
                'release_group':self.public('release_group',item.get('release_group')),
                'calendar_conflicts':[v for v in seq(item.get('calendar_conflicts')) if v in ('date','releasecountry')],
                **switches(item,('remaster_family',)),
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

    def copy_evidence(self, item):
        if not item:
            return {}
        return dict(status=enum(item.get('status'),('matched','ambiguous','conflict','missing','unverified')),
            method=enum(item.get('method'),('exact_bytes','exact_pcm','retained_acoustic')),
            quality=enum(item.get('quality'),('equivalent','compare','weaker')),
            **switches(item,('occupied','dependent','without_acoustid')),
            **{k:self.public(k,item.get(k)) for k in ('recording','edition','track')})

    def analysis(self, ref, facts, primary, engine, fallback=None):
        # Saved observations only. Never copy a raw gate, reason, setting,
        # provider response or job result into a downloadable report.
        from .best_match import AUDIO_CHECKS, CANDIDATE_BLOCKS, PREFERENCES
        from .identification_evidence import AXES, STATES
        replay = obj(facts.get('replay'))
        policy = obj(replay.get('settings'))
        gates = obj(replay.get('gates')) or obj(fallback)
        option = obj(gates.get('option'))
        source = obj(gates.get('data'))
        group = obj(gates.get('summary'))
        assessment = obj(option.get('assessment'))
        report = next((r for r in seq(group.get('editions')) if isinstance(r,dict)
                       and r.get('release') and r['release']==option.get('release_id')), {})
        stage = enum(replay.get('stage'),('upstream','prerequisite','profile','passed','downstream'))
        trace = obj(facts.get('match_trace'))
        result = enum(trace.get('status'),('placement','recording','conflict','incomplete'))
        coverage = 'match_trace' if trace else 'gate' if gates else 'summary' if facts else 'unavailable'
        counts = self.analysis_counts[ref['observation']]
        # Per observation, never interpreted as distinct network requests.
        for metric,field,allowed in (
                ('discovery','sparse_discovery',SPARSE_FIELDS),
                ('comparison_work','positive_comparisons',('reused','built','not_stored','uncertified','unresolved')),
                ('comparison_work','targeted_discovery',('cached_probe','cached_extra','certified_negative','cached_peers'))):
            for key,value in measures(obj(facts.get(field)),allowed).items():
                if type(value) is int and value>=0:
                    counts[metric][key]+=value
        counts['search_gaps'].update(key for key in d.SEARCH_GAPS if key in obj(facts.get('search_gaps')))
        if primary!='AUTOMATIC':
            state=enum(facts.get('recording_state'),('accepted','supported','provisional','unresolved'))
            counts['unresolved_recordings'][state+' / '+primary]+=1
        counts['stage'][stage] += 1
        counts['stage_by_reason'][stage+' / '+primary] += 1
        counts['match_result'][result] += 1
        counts['evidence'][coverage] += 1
        settings = {**measures(policy,('IDENTIFY_ACOUSTID_MIN','IDENTIFY_DURATION_MS','IDENTIFY_GROUP_MS',
                        'IDENTIFY_MARGIN','IDENTIFY_COVERAGE','IDENTIFY_CORROBORATION','IDENTIFY_LOCAL_SIMILARITY')),
                    **switches(policy,('IDENTIFY_ACOUSTID','IDENTIFY_CATALOG','IDENTIFY_FILENAME_HINTS',
                        'IDENTIFY_EXACT_BYTES','IDENTIFY_EXACT_PCM','IDENTIFY_FILENAME_REVIEW','IDENTIFY_SIDECARS',
                        'IDENTIFY_REQUIRE_RECORDING','IDENTIFY_REQUIRE_EDITION','IDENTIFY_REQUIRE_POSITION',
                        'IDENTIFY_SECTIONS','IDENTIFY_SECOND_PASS','IDENTIFY_LOCAL_ACOUSTIC')),
                    'profile':enum(policy.get('IDENTIFY_PROFILE'),d.PROFILES),
                    'search_effort':enum(policy.get('IDENTIFY_SEARCH_EFFORT'),('standard','thorough','exhaustive')),
                    'musicbrainz':enum(policy.get('IDENTIFY_MUSICBRAINZ'),('standard','ids','suggest','off'))}
        from .best_match import EXCEPTIONS, EDITION_CHECKS
        candidates = seq(trace.get('candidates'))
        from .registration_diagnostics import CHECKS
        failed=obj(facts.get('registration'))
        registration={}
        if failed:
            check=enum(failed.get('check'),(*CHECKS.values(),'other'))
            counts['registration'][check]+=1
            registration=dict(check=check,**switches(failed,('best_match','remaster')),
                **measures(failed,('peers','shared_peers','disc','position')),
                **{k:self.public(k,failed.get(k)) for k in ('recording','release','track')})
        from .album_support import REMASTER_CHECKS, REMASTER_REJECTIONS
        def witness(item):
            rival=obj(item.get('rival'))
            return dict(job=self.token('job',item['job']) if isinstance(item.get('job'),str) else None,
                track=self.public('track',item.get('track')),recording=self.public('recording',item.get('recording')),
                position=number(item.get('position')),focus=item.get('focus') is True,
                rejection=enum(item.get('rejection'),(*REMASTER_REJECTIONS,'none')),
                rival=dict(kind=enum(rival.get('kind'),('same_edition','outside_edition')),
                    recording=self.public('recording',rival.get('recording')),
                    **measures(rival,('position','track_delta','recording_delta')),
                    **switches(rival,('credit_differs','title_differs','separated'))) if rival else {})
        remaster_checks=[dict(edition=self.public('edition',r.get('edition')),
            check=enum(r.get('check'),REMASTER_CHECKS),
            rejected=measures(obj(r.get('rejected')),REMASTER_REJECTIONS),
            details=[witness(v) for v in seq(r.get('details')) if isinstance(v,dict)],
            **measures(r,('sources','peers','replayed')))
            for r in seq(facts.get('remaster_checks')) if isinstance(r,dict)]
        self.put('decision-analysis',dict(**ref,remaster_checks=remaster_checks,registration=registration,engine=number(engine),primary=primary,stage=stage,
            edition_check=enum(trace.get('edition_check'),EDITION_CHECKS),
            exceptions=[k for k in EXCEPTIONS if k in seq(facts.get('exceptions')) or k in seq(trace.get('exceptions'))],
            blockers=guidance(primary,facts),
            recording_state=enum(facts.get('recording_state'),('accepted','supported','provisional','unresolved')),
            recording_hint=self.public('recording',facts.get('recording_hint')),
            edition_state=enum(facts.get('edition_state'),('explicit','accepted','inferred','unresolved')),
            manifest_recovery=enum(facts.get('manifest_recovery'),('attempted','recovered','exhausted')),
            search_stop=enum(facts.get('search_stop'),('unproductive_window','effort_limit','provider_wait',
                'fallback_limit','sparse_limit','incomplete','accepted','no_candidates','unresolved')),
            copy_comparison=self.copy_evidence(obj(facts.get('copy_comparison'))),
            evidence=coverage,attempt_settings=settings,match_result=result,
            supported_recording=self.public('recording',trace.get('recording')),
            certification_stop=enum(trace.get('stop'),('coverage_or_discovery','release_certificates')),
            candidate_count=len(candidates) if trace else None,
            **switches(gates,('best_match_selected',)),
            gate_option=self.option(option) if option else None,
            assessment={k:enum(assessment.get(k),STATES) for k in AXES},
            path=switches(obj(source.get('filename')),('conflicts',)),
            identifiers=switches(obj(source.get('identifiers')),('invalid',)),
            disc=switches(obj(source.get('disc_evidence')),('incomplete','skipped')),
            context=switches(group,('incomplete','conflicts','context_limited')),
            assignment={**measures(report,('rank','coverage','margin','separation','distinct_separation',
                                          'collisions','order_breaks')),
                        **switches(report,('isolated','incomplete','tied','competing','country_resolved')),
                        'focus_track':self.public('track',report.get('focus'))}))
        steps = CANDIDATE_BLOCKS + ('invalid_identifiers','release_date','missing_placement',
            'missing_metadata','identifier_values','artist_credit','missing_timing','missing_report',
            'version','identifiers','title_or_artist','audio_or_timing','rival_recording',
            'edition_support_or_policy','filename_policy','source_differences','position',
            'corroboration','contender','proposed','lower_preference','shorter_layout','edition_tie')
        for item in map(obj,candidates):
            step = enum(item.get('step'),steps)
            counts['candidate_steps'][step] += 1
            check=enum(item.get('audio_check'),AUDIO_CHECKS)
            if 'audio_check' in item:
                counts['audio_checks'][check]+=1
            self.put('match-candidates',dict(**ref,step=step,audio_check=check,next_check=next_check(step,check,item),
                album_support=enum(item.get('album_support'),('live','score')),
                **switches(item,('numbered_album','paired_slot','catalog_timing','adjacent_isrc','remaster_family','score_release_timing','same_position','shared_slot',
                                 'retained_exact_slot','credit_order','compatible_total','equivalent_numbering',
                                 'extended_timing','established_edition','flattened','explicit_priority','label_exception',
                                 'structured_score_credit','album_rival_excluded','reused_isrc','expanded_layout')),
                blocking_rival=self.public('recording',item.get('blocking_rival')),
                rival_isrc=enum(item.get('rival_isrc'),('Missing','Unclaimed','Disjoint','Exact','Overlapping','Invalid')),
                **measures(item,('acoustic_hits','duration_limit_ms','release_delta_ms','rival_delta_ms',
                                 'rival_slots','timed_slots','nearest_slot_ms')),
                **{k:self.public(k,item.get(k)) for k in ('recording','edition','track')},
                **measures(item,('disc','position','timing_ms','peers','copies','disputed','shifted','tied_rows')),
                **switches(item,('direct','occupied','established','assigned','excluded','adjacent_correction')),
                slot=enum(item.get('slot'),('unopposed','contested','incompatible')),
                different=[k for k in d.FIELDS if k in seq(item.get('different'))],
                acoustic=enum(item.get('acoustic'),('Shared','Dominant','Unique','Conflicting','Unavailable')),
                preference=enum(item.get('preference'),PREFERENCES+('equivalent placement',))))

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
                from .best_match import COPY_CHECKS
                collisions = [dict(claimants=[dict(job=self.token('job',v['job']),
                        check=enum(v.get('check'),COPY_CHECKS),**measures(v,('delta_ms','relative_ms')))
                        for v in seq(c.get('claimants')) if isinstance(v,dict) and isinstance(v.get('job'),str)],
                    kind=enum(c.get('kind'),('copies','disputed')),
                    jobs=[self.token('job',key) for key in seq(c.get('jobs')) if isinstance(key,str) and key],
                    **measures(c,('disc','position'))) for c in map(obj,seq(entry.get('collision_evidence')))]
                for collision in collisions:
                    if not collision['claimants']:
                        del collision['claimants']
                self.put('albums',{**ref,'collision_evidence':collisions,'edition':self.public('edition',entry.get('release')),
                    **measures(entry,('rank','coverage','margin','separation','matched','provisional_count','potential_positions','potential_coverage','collisions','order_breaks')),
                    **switches(entry,('tied','competing','incomplete','isolated','missing_tagged_track'))})
        if self.options['detail']:
            self.put('identifiers',{**ref,'source':'tags','isrc':self.codes(fields.get('isrc'))})
            blockers = {v for entry in seq(obj(facts.get('match_trace')).get('candidates'))
                        if isinstance(v := obj(entry).get('blocking_rival'), str)}
            for mid, score in obj(facts.get('acoustic')).items():
                hit = obj(obj(recording_proof.get('rows')).get(mid)) or obj(obj(recording_proof.get('untimed_metadata')).get(mid))
                measurement = obj(obj(recording_proof.get('duration_observations')).get(mid))
                adjudication=obj(obj(recording_proof.get('adjudication')).get(mid))
                variant=obj(obj(recording_proof.get('variants')).get(mid))
                timing=obj(measurement.get('reconciliation'))
                self.put('recordings',{**ref,'recording':self.public('recording',mid),'score':number(score),
                    'rival_decision':enum(obj(facts.get('rival_decisions')).get(mid) or
                        ('different_slot_code_timing' if hit.get('slot_excluded') else
                         'blocking' if mid in blockers else None),
                        ('different_slot_code_timing','outside_selected_release','blocking')),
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
        stage = enum(obj(facts.get('replay')).get('stage'),
                     ('upstream','prerequisite','profile','passed','downstream'))
        requirements = switches(obj(facts.get('requirements')),d.FLAGS+(
            'context_limited','incomplete','second_pass','profile_evaluated','album_compared',
            'invalid_barcode','invalid_label','invalid_catalognumber','invalid_isrc',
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
        from .provider_report import safe
        return dict(provider_evidence=safe(facts.get('provider_evidence')),evidence_dimensions=dict(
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
            album_search={**measures(obj(facts.get('album_search')),('matching_editions','recordings','positions','flattened_candidates')),
                          **switches(obj(facts.get('album_search')),('unique_recording','decisive'))},
            **switches(obj(facts.get('positive_comparisons')),('effort_reached',)),
            search_effort=enum(obj(facts.get('positive_comparisons')).get('effort'),('standard','thorough','exhaustive')),
            positive_comparisons=measures(obj(facts.get('positive_comparisons')),('allowance','cache_only','reused','built','not_reused','reused_bytes','uncertified','not_stored','required','covered','unresolved','certified_excluded','live',
                'new_comparisons','repeated_comparisons','cache_rechecked','charged','extension','new_hypotheses','viable_hypotheses',
                'expired_cache','changed_manifest','changed_request','missing_projection','changed_inputs',
                'rejected_projection','changed_peers','changed_membership','changed_source','changed_policy','changed_acoustic')),
            frontier_work=measures(obj(facts.get('frontier_work')),('defective','searchable',
                'remaining_supported','remaining_layout_match','remaining_layout_conflict','tracklist_shape','invalid_manifest','missing_release')),
            frontier_defects=[dict(edition=self.public('edition',rid),reason=reason)
                              for rid,reason in obj(facts.get('frontier_defects')).items()
                              if reason in ('tracklist_shape','invalid_manifest','missing_release')] if self.options['albums'] else [],
            targeted_discovery=measures(obj(facts.get('targeted_discovery')),('cached_probe','cached_extra','certified_negative','cached_peers')),
            membership_reuse=measures(obj(facts.get('membership_reuse')),('hits','built','releases_reused','pages_reused','invalidated','uncertified')),
            sparse_discovery=measures(obj(facts.get('sparse_discovery')), SPARSE_FIELDS),
            evidence_graph=measures(obj(facts.get('evidence_graph')),('recording','edition','position','observations','links','recording_unresolved','edition_unresolved','position_unresolved')),
            fallback=measures(obj(facts.get('fallback')),('available','shown','supported','conflicting','filtered','requested','compared','capped','unexamined','excluded_barcode','excluded_group','provisional','offset','window','replayed',
                'scanned','ordered','remaining','pending_fresh','replay_omitted','excluded_slot_recording','excluded_track','excluded_membership','frontier_compared','frontier_remaining','frontier_live_omitted','frontier_new','frontier_reused_excluded','frontier_certified_excluded','frontier_live_compared','frontier_reused_compared')), provider=provider, decision_stage=stage, requirements=requirements, missing_fields=[k for k in d.FIELDS if k in seq(facts.get('missing_fields'))],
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

    def processing(self, jobs, started, filters, include_auto):
        from .models import Attempt
        from django.db.models import Q
        from django.db.models.fields.json import KT
        from django.db.models.functions import Coalesce
        for name in ('processing-jobs','processing-attempts'):
            self.files[name] = self.stack.enter_context(TemporaryFile())
        counts = {key:Counter() for key in ('state','step','blocked','attempt_class','first_outcome')}
        # Do not fetch full analysis, paths or provider bodies. Tags require explicit opt-in.
        base = 'result__analysis__album_context__'
        cols = {name:F(base+name) for name in ('search_gaps','frontier_work','sparse_discovery')}
        if self.options['metadata']:
            cols['music_tags'] = F('result__analysis__tags')
        query = jobs.filter(created_at__lte=started,state__in=('queued','running','blocked','failed'))
        if not include_auto:
            query = query.filter(Q(identificationoutcome__isnull=True) | Q(identificationoutcome__route='Review'))
        query = query.only('id','kind','state','step','progress','attempts','created_at').annotate(
            first_route=F('identificationoutcome__route'),
            first_engine=F('identificationoutcome__diagnostic_engine'),
            first_profile=F('identificationoutcome__profile'),
            saved_engine=F(base+'engine'), saved_profile=Coalesce(KT(base+'profile'),
                KT('result__identification_policy__IDENTIFY_PROFILE')),
            contention=F('result__album_contention'), frontier=F('result__frontier_search'),
            provider_retries=F('result__provider_retries'), **cols)
        for batch in batches(query, size=32):
            totals = search_metrics.totals([row.pk for row in batch], self.cutoff)
            refs = {}
            links=self.source_refs([row.pk for row in batch])
            for row in batch:
                engine = row.saved_engine if row.saved_engine is not None else row.first_engine
                profile = enum(row.saved_profile or row.first_profile,d.PROFILES)
                if (filters.get('engine') and str(engine)!=str(filters['engine']) or
                        filters.get('profile') and profile!=filters['profile']):
                    continue
                ref = refs[row.pk] = self.token('job',row.pk)
                step = enum(row.step,PROCESSING_STEPS)
                outcome = ('missing' if row.first_route is None else
                           'review' if row.first_route=='Review' else 'automatic')
                counts['state'][row.state] += 1
                counts['step'][step] += 1
                counts['first_outcome'][outcome] += 1
                if row.state=='blocked':
                    counts['blocked'][step] += 1
                busy = obj(row.contention)
                self.put('processing-jobs',dict(job=ref,**({'stable_source':links[row.pk]} if row.pk in links else {}),search_totals=totals.get(row.pk),source=row.kind,source_day=event_day(row.created_at),
                    state=row.state,step=step,progress=row.progress,attempt_count=row.attempts,
                    first_outcome=outcome,engine=number(engine),profile=profile,
                    music=self.music(obj(getattr(row,'music_tags',None))),
                    contention=dict(reason=enum(busy.get('reason'),('source_changed','busy','inputs_changed','evidence_changed')),
                                    **measures(busy,('count','delay_seconds','attempt','yields'))),
                    provider_retries=number(row.provider_retries),
                    search_gaps=measures(obj(row.search_gaps),d.SEARCH_GAPS),
                    sparse_discovery=measures(obj(row.sparse_discovery),SPARSE_FIELDS),
                    frontier_work=measures(obj(row.frontier_work),('searchable','defective','invalid_manifest','missing_release','tracklist_shape')),
                    search_effort=enum(obj(row.frontier).get('effort'),('standard','thorough','exhaustive')),
                    frontier=measures(obj(row.frontier),('spent','windows','scope_changes','covered','required','defective','searchable'))))
            from .models import Event
            from .identification_failures import project
            failures = {(pk,v['attempt']):v for pk,data in Event.objects.filter(
                job_id__in=refs,kind='identification_exception',created_at__lte=started
                ).values_list('job_id','data').iterator() if 'attempt' in (v:=project(data))}
            attempts = Attempt.objects.filter(job_id__in=refs.keys(),started_at__lte=started).defer('token')
            for history in batches(attempts):
                for attempt in history:
                    category = attempt_class(attempt)
                    failure = failures.get((attempt.job_id,attempt.number))
                    if category=='unknown' and failure:
                        category = {'TimeoutError':'Timeout','ConnectionError':'Connection error',
                                    'PermissionError':'Permission denied','FileNotFoundError':'Missing file',
                                    'OSError':'Other I/O error'}.get(failure.get('exception'),'unknown')
                    counts['attempt_class'][category] += 1
                    self.put('processing-attempts',dict(job=refs[attempt.job_id],number=attempt.number,
                        day=event_day(attempt.started_at),category=category,
                        failure=failure,
                        outcome=enum(attempt.outcome,('queued','running','blocked','failed','succeeded','review',
                            'interrupted','album_busy','album_wait','provider_wait','search_wait','superseded','cancelled'))))
        return counts

    def outcomes(self, query):
        from django.db.models import Q
        from .identity_progress import projected_outcome
        query = query.annotate(has_gates=~Q(gates={}))
        if not self.options['detail']:
            query = query.defer('gates')
        for batch in batches(query.annotate(source_kind=F('job__kind'),latest=projected_outcome('job__identityprogress__'),
                                            current_job_state=F('job__state')), size=32):
            # Both reads are ordered by source job. Consume one group directly
            # into the outcomes spool before advancing the history cursor.
            totals = search_metrics.totals([first.pk for first in batch], self.cutoff)
            links=self.source_refs([first.pk for first in batch])
            history = self.placement_history(batch)
            job, events = next(history, (None, ()))
            for first in batch:
                ref = dict(job=self.token('job',first.pk),observation='first')
                if first.pk in links:
                    ref['stable_source']=links[first.pk]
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
                if self.analysis_counts:
                    self.analysis(ref,facts,enum(code,d.CODES),first.diagnostic_engine,first.gates)
                self.put('outcomes',{**ref,'search_totals':totals.get(first.pk),'source':first.source_kind,'date':event_day(first.created_at),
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
        previous = winner = first_fit = None
        for rid, pk, score, best, data in candidate_stream(list(cases), self.option_fields+CHECK_FIELDS):
            if rid != previous:
                previous, winner, rank, first_fit = rid, None, 0, None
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
            total = number(item.get('source_track_total'))
            fit = bool(total and total in (item.get('track_count'),item.get('album_track_count'))
                       and not item.get('totals_conflict'))
            slot = (obj(item.get('provider_link')).get('recording_id') or item.get('recording_id')
                    or item.get('evidence_recording_id'), item.get('disc'), item.get('position'), total)
            if original and rank==1 and first_fit is None:
                first_fit = slot if item.get('totals_conflict') and all(slot) else False
            better_fit = bool(original and rank>1 and first_fit==slot and fit and item.get('title_relation')=='same'
                              and number(item.get('duration_delta_ms')) is not None
                              and not any(item.get(k) for k in ('outside_tolerance','version_conflict',
                                  'recording_conflict','id_conflict','code_conflict','placement_conflict')))
            token = self.token('candidate',pk)
            self.put('candidates',{**ref,'id':token,'rank':rank if original else None,'checks':d.checks(item),
                **({'better_fit':better_fit} if self.analysis_counts else {}),
                **self.option(item),'score':number(score)})
            self.put('identifiers',{**ref,'source':'candidate','id':token,
                'isrc':self.codes(obj(item.get('identifier_values')).get('isrc')),
                'catalog':enum(item.get('catalog_isrc'),('Exact','Missing','Invalid','Overlapping','Disjoint','Inconsistent')),
                **switches(item,('catalog_isrc_manual',))})
        return leaders, labels

    def reviews(self, query):
        from .models import Job
        for batch in batches(query.annotate(source_kind=F('job__kind')), size=32):
            totals = search_metrics.totals([case.job_id for case in batch], self.cutoff)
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
            links=self.source_refs([case.job_id for case in batch])
            for case in batch:
                if case.job_id in links:
                    refs[case.pk]['stable_source']=links[case.job_id]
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
                if self.analysis_counts:
                    self.analysis(ref,facts,code,case.diagnostic_engine)
                self.put('reviews',{**ref,'search_totals':totals.get(case.job_id),'source':case.source_kind,'engine':case.diagnostic_engine,'primary':code,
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
        from .models import Event
        # A queued approval isn't a completed correction. Join only the
        # worker's resolution for the same review and job.
        resolved={(job,review):track for job,review,track in Event.objects.filter(
            job_id__in={c.job_id for c in cases.values()},kind='placement_resolved',
            created_at__lte=self.cutoff).values_list('job_id','data__review','data__track')
            if isinstance(review,str) and isinstance(track,str)}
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
            action = enum(info.get('action'),('return_to_review','approve','dismiss','retry','reconsider','automatic_reconsider',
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
            correction={}
            if action=='return_to_review':
                old=info.get('track')
                new=resolved.get((cases[rid].job_id,str(rid)))
                correction=dict(prior_best_match_job=self.token('job',info.get('prior_best_match')),
                    prior_track=self.token('local',old),resolution_track=self.token('local',new),
                    resolution='unknown' if not old or not new else 'restored' if old==new else 'changed')
                self.manual['return_'+correction['resolution']]+=1
            if action=='approve' and obj(info.get('edition_reconciliation')):
                correction['edition_reconciliation']=True
            self.put('decisions',{**refs[rid],**correction,'action':action,'human':bool(event.actor_id),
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


def archive(first, cases, filters, scope, kind, params, *, selection_current=None, source_jobs=None):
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
                'search_effort':enum(config.get('IDENTIFY_SEARCH_EFFORT'),('standard','thorough','exhaustive')),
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
            writer.cutoff = started
            source_day = TruncDate('job__created_at', tzinfo=zone)
            processing_counts = population_counts = None
            selected = filters.get('selected_count') if scope == 'selected' else None
            try:
                if scope == 'selected' and (not selected or not selection_current
                        or not selection_current(writer.options['detail'])):
                    return changed()
                if scope=='all' and source_jobs is not None and writer.analysis_counts:
                    processing_counts = writer.processing(source_jobs, started, filters, 'success' in params)
                    if 'success' in params:
                        from .diagnostic_population import population
                        population_counts = population(writer,source_jobs,started,filters)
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
            if writer.analysis_counts:
                from . import cover_metrics
                summary['cover_delivery']=cover_metrics.snapshot()
                manifest['decision_analysis_schema'] = 1
                manifest['notes'].append('Discovery totals count observations including shared cache reuse. They are not network call counts. Search gaps can overlap.')
                summary['decision_analysis'] = writer.analysis_counts
                if processing_counts is not None:
                    manifest['processing_schema'] = 1
                    summary['processing'] = processing_counts
                    if population_counts is not None:
                        summary['population'] = population_counts
                        summary['provider_health'] = writer.provider_report
                        if hasattr(writer,'artwork_counts'):
                            summary['artwork_search']=writer.artwork_counts
            with ZipFile(target,'w',compression=ZIP_DEFLATED,compresslevel=4) as out:
                for name, data in [('manifest',manifest),('summary',summary),('settings',settings),
                                   ('provider-summary',dict(observations=writer.providers))]:
                    out.writestr(name+'.json',json.dumps(data,indent=2,allow_nan=False))
                if writer.analysis_counts:
                    out.writestr('READ-ME.txt', ANALYSIS_GUIDE)
                csv = ['population,category,count'] + [f'{group},{code},{count}' for group,rows in
                    [('records',summary['records']),('reviews',writer.causes),('purposes',writer.purposes),
                     ('approvals',writer.manual),
                     ('estimated_approval_ranks',writer.estimated_ranks),
                     ('first',writer.initial),('latest',writer.latest),('job_state',writer.job_states),
                     ('latest_job_state',writer.latest_job_states),('factors',writer.factors),('retry_events',writer.retry_outcomes)]
                    for code,count in sorted(rows.items())]
                if population_counts:
                    csv.extend(f'population,{k},{v}' for k,v in population_counts.items() if isinstance(v,int))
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

