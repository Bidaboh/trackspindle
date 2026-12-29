"""Structured version observations and a strictly literal provider-wording proof.

No arbitrary suffix stripping, remix-name inference or recording equivalence.
The ordinary placement and independent audio gates remain authoritative.
"""
import re
import unicodedata
from . import matching

FAMILIES = ('performance','arrangement','mix','edit','mastering','channel','content','unspecified')
RELATIONS = ('same descriptor','different descriptor','unqualified','unparsed','missing')
MASTER = re.compile(r'(?:(\d{4}) )?(digital )?remaster(?:ed)?(?: (\d{4}))?')
LITERAL = {
    'live':'performance','studio':'performance','demo':'performance','demo version':'performance',
    'alternate take':'performance','acoustic':'arrangement','acoustic version':'arrangement',
    'instrumental':'arrangement','instrumental version':'arrangement','karaoke':'arrangement',
    'unplugged':'arrangement','radio edit':'edit','extended version':'edit','extended edit':'edit',
    'extended mix':'mix','mono':'channel','stereo':'channel','clean':'content','explicit':'content',
    'clean version':'content','explicit version':'content','original mix':'mix',
}
# Entire terminal phrase only. A bare ordinary word (e.g. "Live") is
# never removed from a title by the proof parser.
BARE = re.compile(r'(.+?)\s+((?:\d{4} )?(?:digital )?remaster(?:ed)?(?: \d{4})?|'
                  r'radio edit|extended version|extended edit|extended mix|instrumental version|'
                  r'acoustic version|demo version|clean version|explicit version)',re.I)
TERMINAL = re.compile(r'(.+?)\s*(?:\(([^()]+)\)|\[([^\[\]]+)\]|\s+[-–—]\s+([^()\[\]]+))')


def text_key(value):
    return ' '.join(unicodedata.normalize('NFKC',value).casefold().split())


def literal(description):
    raw=text_key(description)
    master=MASTER.fullmatch(raw)
    if master and not (master[1] and master[3]):
        return dict(family='mastering',designation='remaster',year=master[1] or master[3] or '',
                    digital=bool(master[2]))
    if raw in LITERAL:
        return dict(family=LITERAL[raw],designation=raw)
    return None


def parsed(title):
    if not isinstance(title,str) or not title.strip() or len(title)>768:
        return None
    match=TERMINAL.fullmatch(title.strip())
    if match:
        base=match[1].strip()
        description=next(v for v in match.groups()[1:] if v is not None)
    else:
        match=BARE.fullmatch(title.strip())
        if not match:
            return None
        base,description=match.groups()
    descriptor=literal(description)
    # Do not silently discard a second qualifier, medley or nested version.
    if (not descriptor or len(matching.discovery_text(base))<3 or matching.versions(base)
            or matching._MEDLEY.search(base)):
        return None
    return dict(base=text_key(base),descriptor=descriptor)


def family(description):
    exact=literal(description)
    if exact:
        return exact['family']
    v=text_key(description)
    if re.search(r'\bremaster(?:ed)?\b',v): return 'mastering'
    if re.search(r'\b(?:mix|remix|re-mix|dub)\b',v): return 'mix'
    if re.search(r'\b(?:edit|extended|sped up|slowed)\b',v): return 'edit'
    if re.search(r'\b(?:live|studio|demo|take|rerecorded)\b',v): return 'performance'
    if re.search(r'\b(?:acoustic|instrumental|karaoke|unplugged|choral|choir|piano|strings|orchestral|arrangement)\b',v): return 'arrangement'
    if re.search(r'\b(?:mono|stereo)\b',v): return 'channel'
    if re.search(r'\b(?:clean|explicit)\b',v): return 'content'
    return 'unspecified'


def describe(title):
    value=parsed(title)
    phrases=matching.version_descriptions(title)
    if value and not phrases:
        phrases=[value['descriptor']['designation']]
    return dict(families=sorted({family(p) for p in phrases}),literal=value,
                phrases=phrases)


def relation(left,right):
    if not left or not right:
        return 'missing'
    a,b=parsed(left),parsed(right)
    if a and b:
        return 'same descriptor' if a==b else 'different descriptor'
    if not matching.version_descriptions(left) and not matching.version_descriptions(right) and not a and not b:
        return 'unqualified'
    return 'unparsed'


def observe(tags,hints,track_title,recording_title,album_title):
    title=(tags.get('title') or [''])[0]
    album=(tags.get('album') or [''])[0]
    return dict(schema=1,source=describe(title),filename=describe(hints.get('title_hint','')),
                track=describe(track_title),recording=describe(recording_title),
                source_edition=describe(album),provider_edition=describe(album_title),
                embedded_version=[dict(family=family(v),description=v) for v in tags.get('edition_version',[]) if isinstance(v,str)],
                source_relation=relation(title,track_title),provider_relation=relation(track_title,recording_title),
                mix_comparison=compare_mix(track_title,recording_title,tags.get('remixer'),(tags.get('artist') or [''])[0]),
                edition_relation=relation(album,album_title))


def wording_proof(track_title,recording_title):
    # Only exact canonical base + full explicit literal. No missing qualifier,
    # differing mastering year, digital flag, mix name or performance scope.
    a,b=parsed(track_title),parsed(recording_title)
    return a if a and a==b and track_title!=recording_title else None


MIX_RELATIONS=('unavailable','literal designation','existing wording relation','credit extension',
               'different type','different designation','unparsed')

def compare_mix(left,right,remixers=None,artist=''):
    """Preserve type, full designation and credited boundaries separately.

    A proposed relation is advisory; the existing slot, identifier, acoustic,
    timing and protected-catalog gates still authorize any wording exception.
    """
    if not left or not right:
        return {'relation':'unavailable'}
    def parts(value):
        if not isinstance(value,str) or len(value)>768:
            return None
        hit=TERMINAL.fullmatch(value.strip())
        if not hit:
            return None
        base=hit[1].strip()
        desc=next(v for v in hit.groups()[1:] if v is not None)
        suffix=re.fullmatch(r'(.+?)\s+(mix|remix|re-mix|dub)',text_key(desc))
        if not suffix or matching.versions(base) or matching._MEDLEY.search(base):
            return None
        return text_key(base),suffix[1],suffix[2]
    a,b=parts(left),parts(right)
    if not a or not b:
        return {'relation':'unparsed'}
    if a[0]!=b[0]:
        return {'relation':'different designation'}
    # Existing parser is the only source of a named wording relationship.
    kind=matching.remix_relation(artist,left,right,remixers)
    if a==b:
        relation='literal designation'
    elif kind:
        relation='existing wording relation'
    elif a[2]!=b[2]:
        relation='different type'
    elif a[1].endswith(' '+b[1]) or b[1].endswith(' '+a[1]):
        relation='credit extension'
    else:
        relation='different designation'
    return dict(relation=relation,wording=kind or '',left_type=a[2],right_type=b[2],
                exact_designation=a[1]==b[1],source_credit_supplied=bool(remixers))
