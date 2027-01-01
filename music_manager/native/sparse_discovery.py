"""Bounded advisory recording leads and independent exact artist release discovery."""
import re
from . import matching, providers, release_pages
from .album_memberships import complete as memberships


def leads(config,title,album,artist,albumartist,artist_ids,budget,summary):
    from .identity import valid_external_id, search_recordings, credit_names
    from .edition_evidence import split_type
    metrics=summary.setdefault('sparse_discovery',dict(queries=0,recordings=0,releases=0,
                                                       capped=0,unexamined=0))
    # Never send unconstrained title-only searches or invent a source credit.
    from .album_discovery import version_base
    # Advisory only. Keep original titles and all performance qualifiers
    # intact for every subsequent identity and placement comparison.
    work=re.fullmatch(r'(.+?)\s*[([](?:from\s+["“]?(.+?)["”]?|extended(?: edition| version| mix)?|cover|[^()]{0,48}remix)[])]',
                      (title or '')[:512],re.I)
    base=version_base(title) or (work[1].strip() if work and len(matching.discovery_text(work[1]))>=4 else title)
    album_base=version_base(album) or split_type(album)[0]
    # Qualifiers can be stacked, as in a piano rendition of a soundtrack.
    # Keep the original title for all comparisons and never search by title alone.
    qualified = re.fullmatch(r'(.{4,256}?)\s+[(\[]from\s+["“]?([^"”\]\)]{3,128})["”]?[)\]](?:\s+.{1,96})?', (title or '')[:512], re.I)
    if qualified:
        base = qualified[1].strip()
    edition = re.fullmatch(r'(.{4,256}?)\s*[(\[](?:(?:piano|orchestral|instrumental|acoustic|cover|extended)(?:\s+(?:cover|version|arrangement|mix))?)[)\]]', (title or '')[:512], re.I)
    if edition and not qualified:
        base = edition[1].strip()
    names={matching.discovery_text(v) for v in (title,base) if v}
    albums={matching.discovery_text(v) for v in (album,album_base) if v}
    queries=[]
    if title and album and len(matching.discovery_text(album_base))>=3:
        queries.append(('recording', [('recording',title),('release',album_base)]))
        if base!=title and len(matching.discovery_text(base))>=4:
            queries.append(('recording',[('recording',base),('release',album_base)]))
    if base!=title and artist:
        queries.append(('recording',[('recording',base),('artist',artist)]))
        metrics['version_queries']=metrics.get('version_queries',0)+1
    if title and not artist and albumartist and matching.discovery_text(albumartist) not in ('various artists','various','va'):
        queries.append(('recording',[('recording',title),('artist',albumartist)]))
    if title and len(artist_ids)==1 and valid_external_id(artist_ids[0]) and base!=title:
        queries.append(('recording',[('recording',base),('arid',artist_ids[0])]))
    soundtrack = qualified[2] if qualified else work[2] if work else ''
    if soundtrack and len(matching.discovery_text(soundtrack))>=3:
        queries.insert(0,('recording',[('recording',base),('release',soundtrack)]))
        albums.add(matching.discovery_text(soundtrack))
    # Soundtrack wording varies between releases. These are advisory
    # queries only and share the existing six-query limit.
    if base and len(matching.discovery_text(base))>=3:
        for source in (soundtrack,album):
            if not source:
                continue
            stem=re.sub(r'(?i)(?:\s+|\s*[:(\[–—-]\s*)(?:original\s+)?(?:(?:motion picture|film|game|video game|series)\s+)?(?:soundtrack|ost)[)\]]?$', '', (source or '')[:512]).strip()
            if len(matching.discovery_text(stem))<4 or (stem==source and not soundtrack):
                continue
            for lead in (stem,stem+' Soundtrack'):
                albums.add(matching.discovery_text(lead))
                queries.append(('recording',[('recording',base),('release',lead)]))
    if base and albumartist and albumartist!=artist and matching.discovery_text(albumartist) not in ('various artists','various','va'):
        queries.append(('recording',[('recording',base),('artist',albumartist)]))
    if base and artist:
        folded = matching.discovery_text(base)
        if len(folded)>=4 and folded!=base and matching.discovery_text(artist):
            queries.append(('recording',[('recording',folded),('artist',matching.discovery_text(artist))]))
        for alias in dict.fromkeys([*matching.credit_variants(artist),matching.discovery_text(artist)]):
            if alias and alias!=artist:
                queries.append(('recording',[('recording',base),('artist',alias)]))
    # Catalog aliases are compared locally only, never sent to the provider.
    credits=set(matching.credit_variants(artist)) | credit_names(artist) if artist else set()
    # Split joint credits only for advisory lookups. Never send catalog aliases.
    split_at = min(3,len(queries))
    if artist and base:
        for part in re.split(r'\s+(?:&|with|x|and|vs\.?)\s+',artist[:512],flags=re.I)[:3]:
            if part!=artist and len(matching.discovery_text(part))>=3:
                credits.add(part)
                queries.insert(split_at,('recording',[('recording',base),('artist',part)]))
                split_at+=1
    from .album_discovery import alternate_titles, numbered_names
    from . import search_metrics
    extra=[]
    if artist:
        for alternate in alternate_titles(title):
            names.add(matching.discovery_text(alternate))
            extra.append(('recording',[('recording',alternate),('artist',artist)]))
    if title:
        for alternate in numbered_names(album):
            albums.add(matching.discovery_text(alternate))
            extra.append(('recording',[('recording',title),('release',alternate)]))
    queries[1:1]=extra
    search_metrics.count('variant_leads',len(extra))
    found=set()
    ranked={}
    for resource,fields in list(dict.fromkeys((resource,tuple(fields)) for resource,fields in queries))[:6]:
        query=' AND '.join(k+':'+(v if k=='arid' else matching.lucene_quote(v)) for k,v in fields)
        metrics['queries']+=1
        try:
            results=search_recordings(config,query,budget,summary,max_results=200,advisory=True)
        except (release_pages.DiscoveryError,providers.InvalidResponse):
            metrics['capped']+=1
            continue
        for row in results:
            name=matching.discovery_text(row.get('title'))
            related=matching.discovery_text(version_base(row.get('title')) or '')
            # Preserve exact or explicitly related title hypotheses; no
            # fuzzy score or provider search summary can prove a recording.
            credit=row.get('artist-credit')
            if any(k=='arid' for k,_ in fields) and not (isinstance(credit,list) and any(
                    isinstance(c,dict) and isinstance(c.get('artist'),dict)
                    and c['artist'].get('id')==artist_ids[0] for c in credit)):
                continue
            if artist and not any(matching.credit_matches(credit,alias) for alias in credits):
                continue
            if name in names or related and related in names:
                found.add(row['id'])
                from .discovery_priority import album_hint
                rank = (name!=matching.discovery_text(title), not album_hint(row,albums),
                        name!=matching.discovery_text(base))
                ranked[row['id']] = min(rank,ranked.get(row['id'],rank))
    metrics['recordings']=len(found)
    if len(found)>8:
        metrics['unexamined']+=len(found)-8
    results=set()
    other=set()
    for recording in sorted(found,key=lambda rid:(ranked[rid],rid))[:8]:
        try:
            rows=memberships(config,recording,summary,budget,advisory=True)
        except (release_pages.DiscoveryError,providers.InvalidResponse):
            metrics['capped']+=1
            continue
        for row in rows:
            if not albums or matching.discovery_text(row.get('title')) in albums:
                results.add(row['id'])
            elif (work or edition or qualified) and artist:
                other.add(row['id'])
    if not results:
        results=other
    metrics['releases']=len(results)
    return results,found


def artist_editions(config, artist, album, budget, metrics, summary):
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
        from .provider_frontier import discovery_get
        body = discovery_get(config,resource,dict(params,offset=offset,limit=limit),summary,sources=sources)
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
            # A complete album search per artist is cheaper and more specific
            # than downloading several unbounded discographies.
            from .album_discovery import by_artist
            hits=by_artist(config,ids,album,budget,summary)
            metrics['artist_releases']=len(hits)
            exact={rid for rid,item in hits.items() if matching.discovery_text(item.get('title'))==target}
            metrics['exact_editions']=len(exact)
            if len(exact)>16:
                raise release_pages.DiscoveryError('Too many matching artist releases')
            return exact, set(hits)-exact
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
