"""Reusable pre-ranking observations of complete fallback comparisons.

Never store a winner, approval, cross-edition rank, or witness authorization.
These are deterministic comparisons of one validated manifest against one
exact source/album input, not independently acquired evidence.
"""
import json
from .identification_evidence import ENGINE, digest
from .identification_policy import snapshot

VERSION=4
# Bump when deterministic fallback inputs or candidate semantics change.
# Engines 68–70 leave fallback comparison semantics unchanged. Engine 70
# adds only explicit primary slots and post-ranking decisions.
# Newly discovered primary release IDs are already bound in scope.
PROJECTION_ENGINE=67 if ENGINE in (68, 69, 70) else ENGINE
MAX_REUSED=1024
MAX_ITEM_BYTES=256*1024
MAX_REUSED_BYTES=32*1024*1024


def disc_input(value):
    # A protected copy changes the location, not the observed claims or scan coverage.
    if not isinstance(value,dict):
        return value
    return {k:v for k,v in value.items() if k not in ('held','historical')}


def acoustic_input(value):
    if not isinstance(value,dict):
        return value
    # The live request scope and returned scores matter. A cache refresh
    # alone is not a new musical comparison. Check expiry separately.
    result={k:v for k,v in value.items() if k not in ('source','binding')}
    if isinstance(value.get('binding'),dict):
        result['binding']=binding_input(value['binding'])
    return result


def binding_input(value):
    return {k:v for k,v in value.items() if k!='expires'} if isinstance(value,dict) else value


def comparison_policy(config):
    settings=snapshot(config)
    # Scheduling effort changes which releases we fetch, never what a
    # validated individual release means. Every other policy key stays bound.
    settings.pop('IDENTIFY_SEARCH_EFFORT',None)
    return settings


def scope(config,data,rows,summary,*,frontier,primary,releases,recordings,suggestions,
          seeds,variants,arrangements,common,expand,components=None):
    # Expose only change flags to diagnostics. Keep these component digests
    # private on the job and never substitute them for the full scope.
    parts=dict(
        source=digest([data['sha256'],data['tags'],data['technical'],data.get('filename'),
                       disc_input(data.get('disc_evidence'))]),
        acoustic=digest(acoustic_input(data.get('acoustid'))),
        policy=digest(comparison_policy(config)),
        peers=digest([[dict(r,disc_evidence=disc_input(r.get('disc_evidence')),
                        acoustic_binding=binding_input(r.get('acoustic_binding'))) for r in rows],
                      summary.get('bases'),summary.get('conflicts'),summary.get('context_limited')]),
        membership=digest([sorted(primary),sorted(releases),sorted(recordings),sorted(suggestions),
                           sorted(seeds),sorted(variants),sorted(arrangements),sorted(common),expand]))
    if components is not None:
        components.update(parts)
    return digest(dict(version=VERSION,engine=PROJECTION_ENGINE,frontier=frontier,parts=parts))


def encode(rid,scope,manifest,report,options,additional,profile,country,domestic,domestic_year):
    # Only call before cross-edition conflict/rank or authorization evaluation.
    if report.get('incomplete') or report.get('release')!=rid:
        return {}
    body=dict(version=VERSION,release=rid,scope=scope,manifest=manifest,report=report,options=options,additional=additional,
              profile=profile,country=country,domestic=domestic,domestic_year=domestic_year)
    # JSON round-trip freezes mutable candidate/report objects before ranking.
    try:
        serialized=json.dumps(body,sort_keys=True,separators=(',',':'),allow_nan=False)
        if len(serialized.encode())>MAX_ITEM_BYTES:
            return {}
        result=json.loads(serialized)
        result['digest']=digest(result)
        return result
    except (ValueError,TypeError):
        return {}


def validated(rid,scope,manifest,payload):
    if not isinstance(payload,dict) or payload.get('version')!=VERSION or payload.get('release')!=rid or payload.get('scope')!=scope or payload.get('manifest')!=manifest:
        return None
    body={k:v for k,v in payload.items() if k!='digest'}
    try:
        if digest(body)!=payload.get('digest'):
            return None
        report=body['report']
        if (report['release']!=rid or report['incomplete'] is not False
                or not isinstance(body['options'],list) or not isinstance(body['additional'],list)):
            return None
        for option in body['options']+body['additional']:
            if (option['release_id']!=rid or not option['context_only'] or not option['recording_fallback']
                    or option['eligible'] or option.get('route') or option.get('decision_evidence')):
                return None
        if not isinstance(body['profile'],dict):
            return None
        return body
    except (KeyError,ValueError,TypeError,AttributeError):
        return None
