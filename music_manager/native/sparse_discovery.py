"""Bounded advisory recording leads and independent exact artist release discovery."""
from . import matching, providers, release_pages
from .album_memberships import complete as memberships


def leads(config,title,album,artist,albumartist,artist_ids,budget,summary):
    from .identity import valid_external_id
    from .edition_evidence import split_type
    metrics=summary.setdefault('sparse_discovery',dict(queries=0,recordings=0,releases=0,
                                                       capped=0,unexamined=0))
    # Never send unconstrained title-only searches or invent a source credit.
    base=matching.arrangement_base(title) or title
    album_base=matching.arrangement_base(album) or split_type(album)[0]
    names={matching.discovery_text(v) for v in (title,base) if v}
    albums={matching.discovery_text(v) for v in (album,album_base) if v}
    queries=[]
    if title and album and len(matching.discovery_text(album_base))>=3:
        queries.append(('recording', [('recording',title),('release',album_base)]))
        if base!=title and len(matching.discovery_text(base))>=4:
            queries.append(('recording',[('recording',base),('release',album_base)]))
    if title and not artist and albumartist and matching.discovery_text(albumartist) not in ('various artists','various','va'):
        queries.append(('recording',[('recording',title),('artist',albumartist)]))
    if title and len(artist_ids)==1 and valid_external_id(artist_ids[0]) and base!=title:
        queries.append(('recording',[('recording',base),('arid',artist_ids[0])]))
    found=set()
    for resource,fields in list(dict.fromkeys((resource,tuple(fields)) for resource,fields in queries))[:4]:
        query=' AND '.join(k+':'+(v if k=='arid' else matching.lucene_quote(v)) for k,v in fields)
        metrics['queries']+=1
        try:
            results=release_pages.complete(lambda offset,limit:providers.get(config,resource,
                {'query':query,'limit':limit,'offset':offset}),item_key='recordings',count_key='count',
                offset_key='offset',allow_missing_offset=True,page_budget=budget,max_results=200)
        except (release_pages.DiscoveryError,providers.InvalidResponse):
            metrics['capped']+=1
            continue
        for row in results:
            name=matching.discovery_text(row.get('title'))
            related=matching.discovery_text(matching.arrangement_base(row.get('title')) or '')
            # Preserve exact or explicitly related title hypotheses; no
            # fuzzy score or provider search summary can prove a recording.
            credit=row.get('artist-credit')
            if any(k=='arid' for k,_ in fields) and not (isinstance(credit,list) and any(
                    isinstance(c,dict) and isinstance(c.get('artist'),dict)
                    and c['artist'].get('id')==artist_ids[0] for c in credit)):
                continue
            if artist and not any(matching.credit_matches(credit,alias) for alias in matching.credit_variants(artist)):
                continue
            if name in names or related and related in names:
                found.add(row['id'])
    metrics['recordings']=len(found)
    if len(found)>8:
        metrics['unexamined']+=len(found)-8
    results=set()
    for recording in sorted(found)[:8]:
        try:
            rows=memberships(config,recording,summary,budget)
        except (release_pages.DiscoveryError,providers.InvalidResponse):
            metrics['capped']+=1
            continue
        results.update(row['id'] for row in rows
                       if not albums or matching.discovery_text(row.get('title')) in albums)
    metrics['releases']=len(results)
    return results,found


def artist_editions(config, artist, album, budget, metrics):
    """Find exact albums independently of recording search and its release snippets.

    Exhaust every matching artist and every release page or return no primary
    evidence. Never infer a unique artist from a search score or the first hit.
    """
    name = matching.discovery_text(artist)
    target = matching.discovery_text(album)
    if not name or name in ('va', 'various', 'various artists') or not target:
        return set(), set()
    metrics.update(artist_pages=0, artist_matches=0, artist_releases=0,
                   exact_editions=0, artist_incomplete=0, artist_cache_hits=0)

    def page(resource, params, offset, limit):
        if metrics['artist_pages'] >= 6:
            raise release_pages.DiscoveryError('Artist discovery page limit')
        metrics['artist_pages'] += 1
        sources = []
        body = providers.get(config, resource, dict(params, offset=offset, limit=limit),
                             sources=sources)
        metrics['artist_cache_hits'] += int(any(s.get('via') == 'cache' for s in sources))
        return body

    try:
        artists = release_pages.complete(
            lambda offset, limit: page('artist', {'query': 'artist:' + matching.lucene_quote(artist)},
                                       offset, limit),
            item_key='artists', count_key='count', offset_key='offset',
            allow_missing_offset=True, page_budget=budget, max_results=100)
        if any(not isinstance(a.get('name'), str) or not a['name'].strip() for a in artists):
            raise release_pages.DiscoveryError('Missing artist name')
        ids = sorted(a['id'] for a in artists if matching.discovery_text(a['name']) == name)
        metrics['artist_matches'] = len(ids)
        if len(ids) > 3:
            raise release_pages.DiscoveryError('Ambiguous artist browse')
        editions, variants = set(), set()
        base = matching.discovery_text(matching.arrangement_base(album) or album)
        for mid in ids:
            releases = release_pages.complete(
                lambda offset, limit: page('release', {'artist': mid}, offset, limit),
                item_key='releases', count_key='release-count', offset_key='release-offset',
                page_budget=budget, max_results=500)
            metrics['artist_releases'] += len(releases)
            for release in releases:
                if not isinstance(release.get('title'), str) or not release['title'].strip():
                    raise release_pages.DiscoveryError('Missing release title')
                if matching.discovery_text(release['title']) == target:
                    editions.add(release['id'])
                elif len(base) >= 4 and base == matching.discovery_text(
                        matching.arrangement_base(release['title']) or release['title']):
                    variants.add(release['id'])
        metrics['exact_editions'] = len(editions)
        if len(editions) > 16:
            raise release_pages.DiscoveryError('Too many matching artist releases')
        return editions, variants - editions
    except (release_pages.DiscoveryError, providers.InvalidResponse):
        metrics['artist_incomplete'] = 1
        return set(), set()
