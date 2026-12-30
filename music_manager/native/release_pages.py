"""Bounded complete MusicBrainz result sets; shared by ingestion and review.
The caller supplies transport/cache, so no credentials or database ownership live here.
"""
import uuid
from contextvars import ContextVar

class DiscoveryError(RuntimeError): pass


# Each fetch may be a cache hit, a network response or a joined request.
# Keep provenance outside the MusicBrainz JSON so it cannot be supplied by
# a remote field, change a manifest digest or leak across workers.
_page_sources=ContextVar('musicbrainz_page_sources',default=None)
ORIGINS=('primary','backup')


def observe_source(source):
    active=_page_sources.get()
    if active is not None:
        active.append(source)


def origin(sources):
    if len(sources)!=1:
        return None
    via=sources[0].get('via')
    endpoint=sources[0].get('origin') if via=='cache' else via
    return endpoint if endpoint in ORIGINS else None


def validate_page(value, *, item_key, count_key, offset_key, offset, page_size, max_results, allow_missing_offset=False):
    def require(ok, message):
        if not ok: raise DiscoveryError(message)
    require(isinstance(value, dict) and 'error' not in value, 'Invalid provider response')
    page=value.get(item_key);count=value.get(count_key);pos=value.get(offset_key,0 if allow_missing_offset and offset==0 else None)
    require(isinstance(page,list) and type(count) is int and count>=0 and type(pos) is int and pos==offset,'Invalid result count or offset')
    require(count<=max_results, f'Result count exceeds {max_results}; no partial result')
    require(len(page)<=page_size and offset+len(page)<=count and (bool(page) or offset==count),'Incomplete or invalid result page; no partial result')
    ids=[]
    for item in page:
        require(isinstance(item,dict),'Invalid result row')
        v=item.get('id')
        try: valid=isinstance(v,str) and str(uuid.UUID(v))==v
        except (ValueError,TypeError,AttributeError): valid=False
        require(valid,'Invalid result identifier');ids.append(v)
    require(len(ids)==len(set(ids)),'Duplicate identifiers within result page')
    return page,count


def complete(fetch, *, item_key, count_key, offset_key, page_size=100, max_results=2000, page_budget=None, allow_missing_offset=False):
    """Fetch all pages or fail; budgets are shared mutable one-element counters."""
    if page_budget is None: page_budget=[64]
    rows=[];seen=set();total=None;offset=0
    endpoint=None
    while True:
        if page_budget[0]<=0: raise DiscoveryError('Provider page budget exceeded; no partial result')
        page_budget[0]-=1
        sources=[]
        token=_page_sources.set(sources)
        try:
            page=fetch(offset,page_size)
        finally:
            _page_sources.reset(token)
        actual=origin(sources)
        if not actual or endpoint and actual!=endpoint:
            raise DiscoveryError('Unknown or inconsistent provider origin; no partial result')
        endpoint=actual
        part,count=validate_page(page,item_key=item_key,count_key=count_key,offset_key=offset_key,offset=offset,page_size=page_size,max_results=max_results,allow_missing_offset=allow_missing_offset)
        if total is None: total=count
        if total!=count: raise DiscoveryError('Provider result count changed between pages; no partial result')
        ids={x['id'] for x in part}
        if seen&ids: raise DiscoveryError('Duplicate result identifiers across pages; no partial result')
        seen.update(ids);rows.extend(part);offset+=len(part)
        if offset==total:return rows



