"""Album-scoped MusicBrainz searches. Results seed full comparisons only."""
import re
from . import matching as m, release_pages
from .provider_frontier import discovery_get


def metrics(summary):
    return summary.setdefault('sparse_discovery',dict(queries=0,recordings=0,releases=0,
        capped=0,unexamined=0))


def pages(config, params, budget, summary):
    # No focus title or job key in this request. Concurrent album members
    # join the same provider call and each retains its own page certificates.
    stats = metrics(summary)
    search = 'query' in params
    def fetch(offset, limit):
        sources=[]
        body=discovery_get(config,'release',dict(params,offset=offset,limit=limit),summary,sources=sources)
        stats['album_pages']=stats.get('album_pages',0)+1
        stats['album_cache_hits']=stats.get('album_cache_hits',0)+int(any(
            source.get('via')=='cache' for source in sources))
        return body
    stats['album_queries']=stats.get('album_queries',0)+1
    return release_pages.complete(fetch,item_key='releases',
        count_key='count' if search else 'release-count',offset_key='offset' if search else 'release-offset',
        allow_missing_offset=search,page_budget=budget,max_results=300)


def version_base(value):
    if not isinstance(value,str) or len(value)>512:
        return ''
    hit=re.fullmatch(r'(.+?)\s+(?:\((?:live|bonus track|deluxe edition|expanded edition|(?:[0-9]{4} )?(?:digital )?remaster(?:ed)?|extended (?:edition|version))\)|'
                     r'\[(?:live|bonus track|deluxe edition|expanded edition|(?:[0-9]{4} )?(?:digital )?remaster(?:ed)?|extended (?:edition|version))\])',value.strip(),re.I)
    base=hit[1].strip() if hit else m.arrangement_base(value)
    return base if len(m.discovery_text(base))>=4 else ''


def numbered_variant(album):
    # Only a trailing numbered part/volume, never performance qualifiers.
    found=re.fullmatch(r'(.{2,400}?[ ,:-]+)(pt|part|vol|volume)\.?\s+([0-9]{1,3})',album or '',re.I)
    if not found:
        return ''
    alternate={'pt':'Part','part':'Pt.','vol':'Volume','volume':'Vol.'}[found[2].lower()]
    return found[1]+alternate+' '+found[3]


def variants(album):
    # Preserve original text during comparison. Changes here only broaden
    # discovery, never the definition of a matching title or performance.
    names = [album]
    names.extend(numbered_names(album))
    folded = m.discovery_text(album)
    if len(folded)>=4 and folded!=m.normalize(album):
        names.append(folded)
    base=version_base(album)
    if base:
        names.append(base)
    return list(dict.fromkeys(names))


def scoped(config, album, artist, year, artist_ids, budget, summary):
    from .identity import valid_external_id
    from .edition_date import valid_date
    stats = metrics(summary)
    names = variants(album)
    stats['album_variants']=len(names)-1
    if version_base(album):
        stats['version_queries']=stats.get('version_queries',0)+1
    allowed = {m.discovery_text(name) for name in names}
    queries = []
    for name in names:
        prefix='release:'+m.lucene_quote(name)
        if len(artist_ids)==1 and valid_external_id(artist_ids[0]):
            queries.append(prefix+' AND arid:'+artist_ids[0])
        if name!=album:
            queries.append(prefix+' AND artist:'+m.lucene_quote(artist))
        if name!=album and valid_date(year) and len(m.discovery_text(name))>=4:
            queries.append(prefix+' AND date:'+m.lucene_quote(year[:4]))
    results={}
    for query in dict.fromkeys(queries):
        for item in pages(config,{'query':query},budget,summary):
            if m.discovery_text(item.get('title')) in allowed and m.credit_matches(item.get('artist-credit'),artist):
                results[item['id']]=item
    stats['album_editions']=len(results)
    return results


def by_artist(config, artist_ids, album, budget, summary):
    """Search every exact namesake for this album, never truncate an artist list."""
    if len(artist_ids)>8:
        raise release_pages.DiscoveryError('Too many matching artists')
    stats=metrics(summary)
    stats['artist_scoped']=len(artist_ids)
    results={}
    for mid in artist_ids:
        for name in variants(album):
            query='release:'+m.lucene_quote(name)+' AND arid:'+mid
            for item in pages(config,{'query':query},budget,summary):
                if m.discovery_text(item.get('title'))!=m.discovery_text(name):
                    continue
                credit=item.get('artist-credit')
                if not isinstance(credit,list) or not any(isinstance(member,dict)
                        and isinstance(member.get('artist'),dict) and member['artist'].get('id')==mid
                        for member in credit):
                    continue
                results[item['id']]=item
    return expand(config,results,budget,summary)


def expand(config, results, budget, summary):
    """Fetch complete release groups from matching searches, never count summaries as proof."""
    from .identity import valid_external_id
    groups={item['release-group']['id'] for item in results.values()
            if isinstance(item.get('release-group'),dict) and valid_external_id(item['release-group'].get('id'))}
    if len(groups)>8:
        raise release_pages.DiscoveryError('Too many candidate release groups')
    stats=metrics(summary)
    stats['release_groups']=stats.get('release_groups',0)+len(groups)
    editions=dict(results)
    for mid in sorted(groups):
        for item in pages(config,{'release-group':mid},budget,summary):
            if not isinstance(item.get('title'),str) or not item['title'].strip():
                raise release_pages.DiscoveryError('Missing release group member title')
            editions.setdefault(item['id'],item)
    stats['group_editions']=stats.get('group_editions',0)+len(editions)-len(results)
    return editions


def additional(config, groups, existing, budget, summary):
    """Review leads for a tagged ordinal outside the known album layout."""
    from .identity import search_recordings
    from .album_memberships import complete
    if len(groups)>8:
        raise release_pages.DiscoveryError('Too many candidate release groups')
    editions=set()
    for group in sorted(groups):
        editions.update(r['id'] for r in pages(config,{'release-group':group},budget,summary))
    # Album-only request keys let consecutive extra positions share the same
    # cache and in-flight work, even if the release group itself was incomplete.
    album=existing.get('album') or ''
    base=m.description_base('album',album) or album
    credit=existing.get('artist') or existing.get('albumartist')
    if len(m.discovery_text(base))>=4 and credit:
        for term in ('artist:'+m.lucene_quote(credit), '(release:expanded OR release:bonus OR format:Digital OR status:promotion)'):
            query='release:'+m.lucene_quote(base)+' AND '+term
            for row in pages(config,{'query':query},budget,summary):
                name=m.discovery_text(row.get('title'))
                if name==m.discovery_text(base) or name.startswith(m.discovery_text(base)+' '):
                    editions.add(row['id'])
    # A composer may be indexed on a separate soundtrack or a digital release
    # absent from the original group. Search the exact recording independently.
    title,artist=existing['title'],existing['artist']
    if title and artist and len(m.discovery_text(title))>=3:
        query='recording:'+m.lucene_quote(title)+' AND artist:'+m.lucene_quote(artist)
        records=search_recordings(config,query,budget,summary,max_results=200,advisory=True)
        targets={r['id'] for r in records if m.title_relation(title,r.get('title'))=='same'
                 and m.credit_matches(r.get('artist-credit'),artist)}
        for rid in sorted(targets)[:4]:
            editions.update(r['id'] for r in complete(config,rid,summary,budget,advisory=True))
        metrics(summary)['unexamined']+=max(0,len(targets)-4)
    return editions


def focused_releases(config, album, artist, total, compilation, budget, summary):
    from . import providers
    terms = ['release:'+m.lucene_quote(album)]
    if not compilation:
        terms.append('artist:'+m.lucene_quote(artist))
    terms.append('tracks:'+str(total))
    # Supplemental search. A capped query contributes no partial results and
    # cannot consume the ordinary recording traversal's remaining page budget.
    local = [2]
    try:
        results = pages(config,{'query':' AND '.join(terms)},local,summary)
        return [v for v in results if m.discovery_text(v.get('title'))==m.discovery_text(album)]
    except (release_pages.DiscoveryError,providers.InvalidResponse):
        metrics(summary)['layout_incomplete']=1
        return []
    finally:
        budget[0] -= 2-local[0]


def version_queries(album,title,artist,year):
    """Use a remaster year separately from the original date. Neither overwrites tags."""
    if not all(isinstance(v,str) and v for v in (album,artist)):
        return []
    found = re.search(r'\b((?:19|20)\d{2})\s+(?:digital\s+)?re-?master(?:ed)?\b',
                      (title or '')[:512]+' '+album[:512], re.I)
    if not found or found[1]==(year or '')[:4]:
        return []
    base = version_base(album) or album
    return ['release:'+m.lucene_quote(base)+' AND artist:'+m.lucene_quote(artist)
            +' AND date:'+m.lucene_quote(found[1])]


def confirmed_leads(rows):
    """Peer editions supply discovery leads only, never implied votes or slot assignments."""
    from .witness_history import permits_vote
    from .identity import valid_external_id
    if not rows or not rows[0].get('tag_album'):
        return set()
    result = set()
    for row in rows[1:]:
        ids = row.get('confirmed')
        if (row.get('tag_album')==rows[0]['tag_album'] and isinstance(ids,(list,tuple))
                and len(ids)==3 and valid_external_id(ids[0]) and permits_vote(row)):
            result.add(ids[0])
    return result


def alternate_titles(title):
    """Advisory terms only. Never replace the tags used by comparison."""
    text=(title or '')[:512].strip()
    variants=[
        re.sub(r'(?i)([(\[]live[)\]])\s+live$',r'\1',text),
        re.sub(r'(?i)\s+(extended (?:version|mix|edition))$',r' (\1)',text),
        re.sub(r'(?i)\s*[(\[]feat(?:uring)?\.?\s+[^()\[\]]{1,80}[)\]](?=\s+.{2,64}remix$)','',text),
        re.sub(r'(?i)\s+(?:cover version|piano rendition)$','',text),
        re.sub(r'(?i)\s+[(\[]([^()\[\]]{2,64}remix)[)\]]$',r' \1',text),
    ]
    return list(dict.fromkeys(t for t in variants if t!=text and len(m.discovery_text(t))>=4))[:2]


def numbered_names(album):
    alternate=numbered_variant(album)
    if not alternate:
        return []
    names=[alternate]
    match=re.fullmatch(r'(.{2,400}?)[ ,:-]+(?:pt|part|vol|volume)\.?\s+([1-9]|10)',album,re.I)
    if match:
        stem=match[1].rstrip(' ,:-')
        roman=('I','II','III','IV','V','VI','VII','VIII','IX','X')[int(match[2])-1]
        names.append(stem+' '+roman)
    return names
