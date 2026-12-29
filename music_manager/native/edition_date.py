"""Release date provenance from the exact validated MusicBrainz edition."""
from .edition_evidence import compatible_dates


def observe(release):
    raw=release.get('date') or ''
    if raw:
        return dict(source='release',status='present',date=raw) if compatible_dates([raw]) else dict(source='release',status='invalid')
    country=release.get('country') or ''
    events=release.get('release-events')
    if not country or not isinstance(events,list) or not events:
        return dict(source='unknown',status='missing')
    dates=[]
    for event in events:
        if not isinstance(event,dict):
            return dict(source='release_event',status='ambiguous')
        area=event.get('area')
        codes=area.get('iso-3166-1-codes') if isinstance(area,dict) else None
        # Do not assign a date to an unknown or ambiguous territory.
        if not isinstance(codes,list) or len(codes)!=1 or not isinstance(codes[0],str):
            return dict(source='release_event',status='ambiguous')
        if codes[0]==country:
            dates.append(event.get('date'))
    if not dates:
        return dict(source='release_event',status='missing')
    if not compatible_dates(dates):
        return dict(source='release_event',status='ambiguous')
    # Same edition and explicit territory only; never a release-group date,
    # search result, source tag or placeholder supplied by another provider.
    return dict(source='release_event',status='corroborated',date=max(dates,key=len),events=len(dates))
