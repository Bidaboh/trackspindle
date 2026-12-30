"""Calendar, territory and release-event evidence for an exact edition."""
from datetime import date
import re

# MusicBrainz release countries use ISO 3166-1 plus selected historical
# and special areas, including Europe and worldwide. Two capitals alone
# do not establish a territory. See https://musicbrainz.org/doc/Release/Country
TERRITORIES = frozenset("""
AD AE AF AG AI AL AM AN AO AQ AR AS AT AU AW AX AZ
BA BB BD BE BF BG BH BI BJ BL BM BN BO BQ BR BS BT BV BW BY BZ
CA CC CD CF CG CH CI CK CL CM CN CO CR CS CU CV CW CX CY CZ
DE DJ DK DM DO DZ EC EE EG EH ER ES ET FI FJ FK FM FO FR
GA GB GD GE GF GG GH GI GL GM GN GP GQ GR GS GT GU GW GY
HK HM HN HR HT HU ID IE IL IM IN IO IQ IR IS IT JE JM JO JP
KE KG KH KI KM KN KP KR KW KY KZ LA LB LC LI LK LR LS LT LU LV LY
MA MC MD ME MF MG MH MK ML MM MN MO MP MQ MR MS MT MU MV MW MX MY MZ
NA NC NE NF NG NI NL NO NP NR NU NZ OM PA PE PF PG PH PK PL PM PN PR PS PT PW PY
QA RE RO RS RU RW SA SB SC SD SE SG SH SI SJ SK SL SM SN SO SR SS ST SU SV SX SY SZ
TC TD TF TG TH TJ TK TL TM TN TO TR TT TV TW TZ UA UG UM US UY UZ
VA VC VE VG VI VN VU WF WS XC XE XG XK XW YE YT YU ZA ZM ZW
""".split())


def valid_territory(value):
    return isinstance(value, str) and len(value) == 2 and value in TERRITORIES


def valid_date(value):
    if (not isinstance(value, str) or len(value) not in (4, 7, 10)
            or not re.fullmatch(r'[0-9]{4}(?:-[0-9]{2}(?:-[0-9]{2})?)?', value)):
        return False
    try:
        # Supply missing parts only to check the calendar, never to store.
        date.fromisoformat(value + {4:'-01-01', 7:'-01', 10:''}[len(value)])
    except ValueError:
        return False
    return True


def compatible_dates(values):
    if not values or not all(valid_date(value) for value in values):
        return False
    precise = max(values, key=len)
    return all(precise.startswith(value) for value in values)


def unresolved(evidence):
    return evidence.get('invalid_country') or evidence.get('status') in ('invalid', 'ambiguous')


def unresolved_rival(option):
    # Removing a malformed date from a proposal cannot, by itself, make
    # another placement unique. Only independent contradictions clear it.
    return (unresolved(option.get('date_evidence', {}))
            and (option.get('joint_assignment') or not option.get('context_only'))
            and not any(option.get(field) for field in (
                'excluded_by','id_conflict','recording_conflict','totals_conflict',
                'version_conflict','outside_tolerance','calendar_conflicts'))
            and 'different' not in option.get('identifiers', {}).values()
            and option.get('title_relation') != 'version difference')


def observe(release):
    raw = release.get('date')
    country = release.get('country')
    if raw not in ('', None):
        evidence = (dict(source='release', status='present', date=raw) if valid_date(raw)
                    else dict(source='release', status='invalid'))
    else:
        evidence = _event(release, country)
    # The original provider response stays in its manifest. Never copy an
    # unbounded malformed field to every track's proposed catalog metadata.
    if evidence['status'] == 'invalid' and isinstance(raw, str):
        evidence.update(raw=raw[:128], raw_length=len(raw))
    if country not in ('', None) and not valid_territory(country):
        evidence['invalid_country'] = True
        if isinstance(country, str):
            evidence.update(raw_country=country[:128], raw_country_length=len(country))
    return evidence


def _event(release, country):
    events=release.get('release-events')
    if not valid_territory(country) or events in (None, []):
        return dict(source='unknown',status='missing')
    if not isinstance(events,list):
        return dict(source='release_event',status='ambiguous')
    dates=[]
    for event in events:
        if not isinstance(event,dict):
            return dict(source='release_event',status='ambiguous')
        area=event.get('area')
        codes=area.get('iso-3166-1-codes') if isinstance(area,dict) else None
        # Do not assign a date to an unknown or ambiguous territory.
        if not isinstance(codes,list) or len(codes)!=1 or not valid_territory(codes[0]):
            return dict(source='release_event',status='ambiguous')
        if codes[0]==country:
            dates.append(event.get('date'))
    if not dates or all(value in (None, '') for value in dates):
        return dict(source='release_event',status='missing')
    if not compatible_dates(dates):
        return dict(source='release_event',status='ambiguous')
    # Same edition and explicit territory only; never a release-group date,
    # search result, source tag or placeholder supplied by another provider.
    return dict(source='release_event',status='corroborated',date=max(dates,key=len),events=len(dates))
