"""On-demand read-only inspection of actual embedded tags at one catalog location."""
from collections import Counter
from pathlib import Path
from uuid import UUID

from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.db.models import Case, Exists, OuterRef, Q, Subquery, When
from django.shortcuts import get_object_or_404, render
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_safe
from mutagen import MutagenError
from . import metadata, tag_adapter, metadata_fields, metadata_facts, metadata_policy, portable_tags, output_metadata, embedded_art, artwork, measurements, structured_tags
from .configuration import effective, ROLES
from .discovery import checked_path, observation_matches, signature
from .models import AudioAsset, BestMatchPlacement, Job, Location, PlacementReturn, Publication, Review
from .playback_views import catalog_preview_offers
from .pagination import page as keyset_page

def share_evidence(loc,profile):
    # A matched installed manifest is the authority for derivative markers.
    # Older manifests did not snapshot source evidence: look up their recorded
    # source asset, not the current file's inherited LOSSLESS_CHECK tag.
    from . import publication, upgrades
    pub=Publication.objects.filter(edition_id=loc.track.edition_id,profile_id=profile).first()
    item=next((v for v in pub.details.get('manifest',[]) if v.get('track')==str(loc.track_id)
               and v.get('sha256')==loc.asset.sha256),{}) if pub else {}
    evidence=item.get('source_lossless',{})
    marker=item.get('lossless_check')
    if marker in (('NOT_APPLICABLE',) if profile.startswith('mp3') else ('TRUE','INCONCLUSIVE')) and evidence:
        return item,marker,evidence
    source=AudioAsset.objects.filter(pk=item['source_asset']).first() if item.get('source_asset') else None
    if source and upgrades.eligible_lossless(source):
        return item,publication.lossless_marker(source,profile),source.quality['lossless']
    # MP3 is not lossless irrespective of source; an unproven lossless
    # derivative must not be labeled TRUE based only on its profile.
    return item,'NOT_APPLICABLE' if profile.startswith('mp3') else None,{}

LABELS = {
    'title': 'Title', 'artist': 'Artist', 'album': 'Album', 'albumartist': 'Album artist',
    'date': 'Release date', 'originaldate': 'Original date', 'tracknumber': 'Track number',
    'tracktotal': 'Tracks on disc', 'discnumber': 'Disc number', 'disctotal': 'Total discs',
    'releasecountry': 'Release country', 'musicbrainz_recordingid': 'MusicBrainz recording ID',
    'musicbrainz_trackid': 'MusicBrainz track ID (legacy recording-ID alias)',
    'musicbrainz_albumid': 'MusicBrainz release ID',
    'musicbrainz_releasetrackid': 'MusicBrainz release track ID',
    'musicbrainz_releasegroupid': 'MusicBrainz release group ID',
    'musicbrainz_artistid': 'MusicBrainz artist ID',
    'musicbrainz_albumartistid': 'MusicBrainz album artist ID',
    'lossless_check': 'LOSSLESS_CHECK',
}

def current_sources(config):
    """Use the same source preference as the review preview."""
    from .return_review import ROLES as source_roles
    roots = Q()
    order = []
    for rank, role in enumerate(source_roles):
        roots |= Q(role=role, root=config[ROLES[role]])
        order.append(When(role=role, then=rank))
    return Location.objects.filter(roots, present=True, asset__isnull=False).alias(source_rank=Case(*order))


def decision_locations(locations, decision=''):
    """Attribute the automatic choice to the exact audio and position together."""
    chosen = BestMatchPlacement.objects.filter(asset_id=OuterRef('asset_id'), track_id=OuterRef('track_id'))
    if decision:
        if decision == 'inferred':
            chosen = chosen.filter(inferred=True)
        locations = locations.filter(Exists(chosen))
    # A null subquery means no matching decision. False means Best match
    # resolved a difference without inferring the release.
    return locations.annotate(edition_inferred=Subquery(chosen.values('inferred')[:1]))


def choice_context(loc, share_item, config):
    if not loc.track_id or not loc.asset_id:
        return {}
    # A Share conversion may inherit the original decision. Only its verified
    # manifest can tell us which source to offer for a return to review.
    try:
        source = UUID(str(share_item['source_asset'])) if loc.role == 'share' else None
    except (ValueError, KeyError):
        source = None
    choices = {row.asset_id: row for row in BestMatchPlacement.objects.filter(
        track_id=loc.track_id, asset_id__in=[loc.asset_id, source])}
    original = choices.get(source)
    context = {'automatic_choice': original or choices.get(loc.asset_id)}
    if original:
        context['decision_source'] = current_sources(config).filter(
            asset_id=source, track_id=loc.track_id).order_by('source_rank','pk').values_list('pk', flat=True).first()
    return context


def pending_placements(locations):
    """Link outstanding manual returns and raw observations on the visible page."""
    detached={loc.pk:loc for loc in locations if not loc.track_id}
    returned=PlacementReturn.objects.filter(location_id__in=detached, restored_at=None,
        review__state='pending', review__job__state='review')
    for pk,generation,asset,review in returned.values_list('location_id','generation','asset_id','review_id'):
        loc=detached[pk]
        if generation==loc.generation and asset==loc.asset_id:
            loc.return_review_id=review
    rows={pk:loc for pk,loc in detached.items() if loc.role=='raw'}
    if not rows:
        return
    jobs=Job.objects.filter(kind='raw',location_id__in=rows,state__in=['queued','running','review'],
        result__has_key='prior_placement').values_list('location_id','generation','signature','result__asset_id')
    for pk,generation,signature,asset in jobs:
        loc=rows[pk]
        if generation==loc.generation and signature==loc.signature and str(loc.asset_id)==asset:
            loc.placement_pending=True


def recorded_context(loc, config):
    """Display catalog evidence separately from a successful current tag read."""
    root = Path(config[ROLES['pre-share' if loc.role == 'hold' else loc.role]])
    context = {
        'location': loc, 'section': 'catalog', 'rows': [], 'read_ok': False,
        'file_name': Path(loc.relative_path).name or loc.relative_path,
        'current_root': str(root) == loc.root,
        'technical': loc.asset.technical if loc.asset_id else {},
        'lossless_evidence': loc.asset.quality.get('lossless', {}) if loc.asset_id and loc.role != 'share' else {},
        'quality_class': loc.asset.quality.get('quality', {}) if loc.asset_id else {},
        'source_state': 'unread',
    }
    policy = None
    try:
        policy = metadata_policy.for_location(loc)
        if policy:
            context['policy_categories'] = [metadata_policy.CATEGORIES[k] for k in policy['categories']]
            context['policy_inheritance'] = metadata_policy.INHERITANCE[policy['inheritance']]
    except (ValueError, TypeError, KeyError, tag_adapter.TagAdapterError):
        policy = None
        context['policy_error'] = 'Desired output policy could not be interpreted safely.'
    if loc.track_id:
        try:
            context['fact_rows'] = metadata_facts.inspection_rows(loc.track, loc.asset, policy)
        except (ValueError, TypeError, KeyError, tag_adapter.TagAdapterError):
            context['fact_error'] = 'Recorded catalog facts could not be interpreted safely.'
    return context, policy


@login_required
@require_safe
@never_cache
def detail(request, pk):
    loc=get_object_or_404(Location.objects.filter(role__in=(*ROLES, 'hold')).select_related(
        'asset','track__edition__album_artist','track__recording__artist'),pk=pk)
    pending_placements([loc])
    config = effective()
    context, desired_policy = recorded_context(loc, config)
    # A share marker describes its recorded publication source, not a scan
    # of the derivative. Keep this history available even when unreadable.
    share_item, marker = {}, None
    if loc.role == 'share' and loc.track_id and loc.asset_id:
        try:
            output = loc.relative_path.split('/', 1)[0]
            share_item, marker, source_lossless = share_evidence(loc, output)
            context.update(source_lossless=source_lossless, share_marker_unknown=marker is None)
        except (ValueError, TypeError, KeyError, ValidationError):
            context['share_marker_unknown'] = True
    context.update(choice_context(loc, share_item, config))
    if loc.role == 'hold':
        # A hold may be reused by a later review. Preserve history, with
        # signed adjacent cursors instead of counting or deep offsets.
        related = Review.objects.filter(held_location_id=loc.pk).select_related('job__location').only(
            'id', 'state', 'created_at', 'job__location__relative_path')
        context['hold_reviews'] = keyset_page(related, request, ('-created_at', 'pk'), size=25, param='review_cursor')
    if not context['current_root']:
        context.update(source_state='previous', error='This location belongs to a previous configured directory. No current file was read.')
        return render(request, 'native/file_detail.html', context)
    if not loc.present:
        context.update(source_state='unavailable', error=(
            'This protected review location is unavailable in the catalog. Open the associated review to inspect the source status.'
            if loc.role == 'hold' else 'This location is unavailable in the catalog. It may be missing, excluded, or retired. Check the directory and scan again if the file has returned.'))
        return render(request,'native/file_detail.html',context)
    recorded = context.copy()
    try:
        path=checked_path(loc,config)
        before=path.stat()
        try:
            inventory=portable_tags.read(path)
            actual,family=inventory.values,inventory.family
        except tag_adapter.TagAdapterError:
            inventory=None
            _,actual,family=tag_adapter.read_normalized_tags(path)
            context['read_only_format']=True
        # Do not show tags from a file replaced during the inspection.
        if checked_path(loc,config)!=path or signature(path.stat())!=signature(before):
            raise ValueError('File changed during inspection; refresh to read it again')
        if not Location.objects.filter(pk=loc.pk,present=True,generation=loc.generation,
                asset_id=loc.asset_id,track_id=loc.track_id,root=loc.root,signature=loc.signature).exists():
            raise ValueError('Catalog location changed during inspection; refresh to read it again')
    except (OSError, ValueError, TypeError, EOFError, MutagenError, tag_adapter.TagAdapterError) as exc:
        recorded.update(source_state='unreadable', error='Could not read current embedded tags safely. The file may be missing, changed or unsupported.')
        return render(request,'native/file_detail.html',recorded)
    context.update(read_ok=True, family=family, inspected_at=timezone.now(),
        observation_matches=observation_matches(before,loc.signature,loc.portable_signature))
    context['source_state'] = 'current' if context['observation_matches'] else 'changed'
    expected={}
    report={}
    context['ancillary']=inventory.ancillary if inventory else None
    context['unknown_count']=len(inventory.unknown)+inventory.discarded if inventory else None
    try:
        if inventory:
            context['artwork_rows']=embedded_art.inspect_pictures(path)
        # A changed observation can still expose safely read actual tags
        # and pictures, but old asset evidence must not be used to claim a
        # match or construct an authoritative current file policy plan.
        if loc.track_id and loc.asset_id and context['observation_matches'] and loc.role != 'hold' and not context.get('policy_error'):
            if desired_policy and inventory:
                output=loc.relative_path.split('/',1)[0] if loc.role=='share' else loc.role
                candidates,context['cover_status']=artwork.candidates(loc.track.edition,config,remote=False)
                measured=loc.asset.technical.get('local_measurements',{})
                album={}
                if loc.role=='share':
                    recorded_measurements=share_item.get('measurements') or {}
                    if recorded_measurements:measured=recorded_measurements
                    album=share_item.get('album_measurements',{})
                elif loc.track.edition.provenance.get('local_album_measurements'):
                    album=measurements.permanent_album(loc.track.edition,loc.role,config,config['LOCAL_AUDIO_ANALYSIS'],read_only=True)
                measured=measurements.inspection(measured,config['LOCAL_AUDIO_ANALYSIS'])
                plan=output_metadata.plan(loc.track,loc.asset,inventory,output,policy=desired_policy,
                    derivative=loc.role=='share',marker=marker,
                    path=path,candidates=candidates,analysis_mode=config['LOCAL_AUDIO_ANALYSIS'],measured=measured,album=album)
                context['artwork_report']=plan['report'].get('artwork',{})
                context['artwork_matches']=embedded_art.matches(path,plan['pictures'])
                context['measurement_report']=plan['report'].get('measurements',{})
                context['measurement_sections']=measured.get('spectral',{}).get('sections',[])
                expected=plan['tags']
                report=plan['report']
                context['policy_comparison'] = True
                if not context.get('share_marker_unknown'):
                    context['text_matches_policy']=portable_tags.matches(inventory,expected)
            else:
                # Raw originals are deliberately not policy targets; legacy
                # formats can only compare canonical catalog text.
                expected={k:[v] for k,v in metadata.canonical(loc.track,loc.asset).items() if v and k!='lossless_check'}
    except embedded_art.ArtworkPolicyError as exc:
        context['comparison_error']=str(exc)
    except (ValueError,TypeError,KeyError,tag_adapter.TagAdapterError):
        context['comparison_error']='Catalog comparison unavailable; current metadata or output policy could not be interpreted safely.'
    if context.get('comparison_error'):
        expected, report = {}, {}
        for key in ('policy_comparison', 'text_matches_policy', 'artwork_report', 'artwork_matches',
                    'measurement_report', 'measurement_sections'):
            context.pop(key, None)
    rows=[]
    differences=0
    matches=0
    withheld_fields=set(report.get('withheld_fields',[]))
    unsupported_fields=set(report.get('unsupported_fields',[]))
    keys=list(dict.fromkeys([*tag_adapter.NORMALIZED_FIELDS,*sorted(set(actual)|set(expected)|withheld_fields|unsupported_fields)]))
    for field in keys:
        if field.startswith('custom:'):continue
        spec=metadata_fields.FIELDS.get(field)
        label=LABELS.get(field,spec.label if spec else field.replace('_',' ').capitalize())
        category=output_metadata.category(field)
        values=actual.get(field,[])
        desired=expected.get(field,[])
        unsafe=bool(values and not output_metadata.safe_values(field,values)) or bool(desired and not output_metadata.safe_values(field,desired))
        if unsafe:
            rows.append({'label':label,'category':category,'values':['Withheld: potentially private or invalid value'],
                         'expected':[],'compared':False,'status':'Withheld'})
            continue
        if not values and not desired and field not in withheld_fields and field not in unsupported_fields:continue
        compared=bool(expected) and (bool(desired) or bool(context.get('policy_comparison') and values)) and not (field=='lossless_check' and context.get('share_marker_unknown'))
        status=''
        if field in unsupported_fields and not desired:status='Unsupported'
        elif field in withheld_fields and not desired:status='Withheld'
        elif compared:
            status='Matches' if values==desired else 'Missing' if not values else 'Different'
            if status=='Matches':matches+=1
            else:differences+=1
        if field in structured_tags.KEYS:
            values=structured_tags.display(field,values) if values else []
            desired=structured_tags.display(field,desired) if desired else []
        rows.append({'label':label,'category':category,'values':values,'expected':desired,'compared':compared,'status':status,
                     'reason':report.get('field_reasons',{}).get(field)})
    try:
        if checked_path(loc,config)!=path or signature(path.stat())!=signature(before):
            raise ValueError('File changed during inspection')
        if not Location.objects.filter(pk=loc.pk,present=True,generation=loc.generation,asset_id=loc.asset_id,track_id=loc.track_id,root=loc.root,signature=loc.signature).exists():
            raise ValueError('Catalog changed during inspection')
    except (OSError,ValueError):
        recorded.update(source_state='interrupted', error='File or observation changed during inspection; refresh to read it again.')
        return render(request,'native/file_detail.html',recorded)
    context['preview_available'] = bool(context['observation_matches'] and loc.pk in catalog_preview_offers([loc], config))
    context['inspection_available'] = bool(context['observation_matches'] and loc.role != 'hold')
    channels = context['technical'].get('channels')
    context['inspection_channels'] = range(1, channels + 1) if type(channels) is int and 1 <= channels <= 32 else range(1, 2)
    counts=Counter(row['status'] or 'Uncompared' for row in rows)
    context['field_filters']=[(name,counts[name]) for name in
        ('Matches','Different','Missing','Unsupported','Withheld','Uncompared') if counts[name]]
    context.update(rows=rows,comparison=bool(expected),matches=matches,differences=differences,
        compared_count=matches+differences,metadata_report=report)
    return render(request,'native/file_detail.html',context)
