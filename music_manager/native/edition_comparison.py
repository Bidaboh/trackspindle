"""Compact full-manifest observations, not an alternative edition acceptance rule."""
from .identification_evidence import digest
from .edition_evidence import compatible_dates, unordered
from .edition_date import valid_territory

AXES=('release_group','edition_title','edition_credit','country','date','barcode','label',
      'packaging','release_status','medium_format','disc_identity','layout','recording_sequence',
      'track_titles','track_credit','recording_titles','recording_credit','track_duration','recording_duration')
STATES=('same','different','unknown')
CLASSES=('recording sequence differs','layout differs','edition attributes differ','metadata unresolved','territorial or date candidate','same observed manifest')


def field(values):
    return dict(digest=digest(values),known=bool(values) and all(v not in (None,'',[],{}) for v in values))


def profile(release):
    media=sorted(release['media'],key=lambda d:d['position'])
    slots=[(d['position'],t) for d in media for t in sorted(d['tracks'],key=lambda t:t['position'])]
    tracks=[t for _,t in slots]
    records=[t['recording'] for t in tracks]
    data=dict(release_group=[release['release-group']['id']],edition_title=[release.get('title')],
        edition_credit=[release.get('artist-credit')],country=[release.get('country')],date=[release.get('date')],
        barcode=[release.get('barcode')],label=[unordered(release.get('label-info'))],
        packaging=[release.get('packaging')],release_status=[release.get('status')],
        medium_format=[d.get('format') for d in media],disc_identity=[unordered(d.get('discs')) for d in media],
        layout=[[disc,t['position'],t.get('number')] for disc,t in slots],
        recording_sequence=[r['id'] for r in records],track_titles=[t.get('title') for t in tracks],
        track_credit=[t.get('artist-credit') for t in tracks],
        recording_titles=[r['title'] for r in records],recording_credit=[r.get('artist-credit') for r in records],
        track_duration=[t.get('length') or None for t in tracks],recording_duration=[r.get('length') or None for r in records])
    axes={k:field(data[k]) for k in AXES}
    axes['date']['known']=compatible_dates([release.get('date')])
    axes['country']['known']=valid_territory(release.get('country'))
    return dict(axes=axes,date=release.get('date') if axes['date']['known'] else '',tracks=len(tracks))


def compare(left,right):
    result={}
    for axis in AXES:
        a,b=left['axes'][axis],right['axes'][axis]
        if not a['known'] or not b['known']:
            result[axis]='unknown'
        elif axis=='date':
            dates=[left['date'],right['date']]
            result[axis]='same' if compatible_dates(dates) else 'different'
        else:
            result[axis]='same' if a['digest']==b['digest'] else 'different'
    return result


def classify(axes):
    if axes['recording_sequence']=='different':
        return 'recording sequence differs'
    if axes['layout']=='different':
        return 'layout differs'
    other=[v for k,v in axes.items() if k not in ('country','date')]
    if 'different' in other:
        return 'edition attributes differ'
    if 'unknown' in other or axes['date']=='unknown' or axes['country']=='unknown':
        return 'metadata unresolved'
    if axes['country']=='different' or axes['date']=='different':
        return 'territorial or date candidate'
    return 'same observed manifest'


def observe(profiles,reports):
    # Compare each available edition to the current best non-excluded focus.
    # Linear in the existing bounded candidate set, not a quadratic pair join.
    observed=[r for r in reports if r['release'] in profiles and r.get('focus')]
    reference=next((r for r in observed if not r.get('excluded_by')),None)
    if len(observed)<2 or not reference:
        return {}
    first=reference['release']
    entries=[dict(release=r['release'],axes=compare(profiles[first],profiles[r['release']]),
                  excluded=bool(r.get('excluded_by'))) for r in observed if r['release']!=first]
    for entry in entries:
        entry['classification']=classify(entry['axes'])
        entry['different_axes']=[k for k,v in entry['axes'].items() if v=='different']
        entry['unknown_axes']=[k for k,v in entry['axes'].items() if v=='unknown']
        entry['date_precision']=len(profiles[entry['release']]['date'] or '')
    return dict(schema=1,reference=first,alternatives=entries,
                counts=dict(compared=len(entries),same_recording_sequence=sum(e['axes']['recording_sequence']=='same' for e in entries),
                    different_layout=sum(e['axes']['layout']=='different' for e in entries),
                    different_edition=sum(any(e['axes'][k]=='different' for k in ('release_group','barcode','label','packaging','medium_format')) for e in entries),
                    unknown_axes=sum(v=='unknown' for e in entries for v in e['axes'].values())))
