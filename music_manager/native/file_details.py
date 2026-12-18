"""On-demand read-only inspection of actual embedded tags at one catalog location."""
from django.contrib.auth.decorators import login_required
from django.core.paginator import Paginator
from django.shortcuts import get_object_or_404, render
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_safe
from mutagen import MutagenError
from . import metadata, tag_adapter, metadata_fields, metadata_facts, metadata_policy, portable_tags, output_metadata, embedded_art, artwork, measurements, structured_tags
from .configuration import effective, ROLES
from .discovery import checked_path, observation_matches, signature
from .models import AudioAsset, Location, Publication, Review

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

@login_required
@require_safe
@never_cache
def detail(request, pk):
    loc=get_object_or_404(Location.objects.filter(role__in=(*ROLES, 'hold')).select_related(
        'asset','track__edition__album_artist','track__recording__artist'),pk=pk)
    context={'location':loc,'section':'catalog','rows':[], 'read_ok':False}
    if loc.role == 'hold':
        # Holds may be retained after a review resolves and may subsequently
        # be reused by another review. Preserve the original history and
        # route audio/identity actions through Review's source checks.
        related = Review.objects.filter(held_location_id=loc.pk).select_related('job__location').order_by('-created_at','pk')
        context['hold_reviews'] = Paginator(related, 25).get_page(request.GET.get('review_page'))
    if not loc.present:
        context['error']=('This protected review location is unavailable in the catalog. Open the associated review to inspect the source status.'
                          if loc.role == 'hold' else 'This location is unavailable in the catalog. It may be missing, excluded, or retired. Check the directory and scan again if the file has returned.')
        return render(request,'native/file_detail.html',context)
    try:
        config=effective()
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
        context['error']='Could not read current embedded tags safely. The file may be missing, changed or unsupported.'
        return render(request,'native/file_detail.html',context)
    context.update(read_ok=True, family=family, inspected_at=timezone.now(),
        observation_matches=observation_matches(before,loc.signature,loc.portable_signature))
    expected={}
    report={}
    desired_policy=None
    context['lossless_evidence']=loc.asset.quality.get('lossless',{}) if loc.asset_id and loc.role!='share' else {}
    context['ancillary']=inventory.ancillary if inventory else None
    context['unknown_count']=len(inventory.unknown)+inventory.discarded if inventory else None
    try:
        if inventory:
            context['artwork_rows']=embedded_art.inspect_pictures(path)
        desired_policy=metadata_policy.for_location(loc)
        if loc.track_id:
            context['fact_rows']=metadata_facts.inspection_rows(loc.track,loc.asset,desired_policy)
        if desired_policy:
            context['policy_categories']=[metadata_policy.CATEGORIES[k] for k in desired_policy['categories']]
            context['policy_inheritance']=metadata_policy.INHERITANCE[desired_policy['inheritance']]
        if loc.track_id and loc.asset_id:
            if desired_policy and inventory:
                output=loc.relative_path.split('/',1)[0] if loc.role=='share' else loc.role
                candidates,context['cover_status']=artwork.candidates(loc.track.edition,config,remote=False)
                measured=loc.asset.technical.get('local_measurements',{})
                album={}
                marker=None
                if loc.role=='share':
                    item,marker,source_lossless=share_evidence(loc,output)
                    recorded=item.get('measurements') or {}
                    if recorded:measured=recorded
                    album=item.get('album_measurements',{})
                    context['source_lossless']=source_lossless
                    context['share_marker_unknown']=marker is None
                elif context['observation_matches'] and loc.track.edition.provenance.get('local_album_measurements'):
                    album=measurements.permanent_album(loc.track.edition,loc.role,config,config['LOCAL_AUDIO_ANALYSIS'],read_only=True)
                if not context['observation_matches']:
                    measured={'mode':config['LOCAL_AUDIO_ANALYSIS'],'values':{},
                              'status':'File changed since the last observation. Recorded measurements withheld.'}
                    album={}
                else:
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
                if not context.get('share_marker_unknown'):
                    context['text_matches_policy']=portable_tags.matches(inventory,expected)
            else:
                # Raw originals are deliberately not policy targets.
                expected={k:[v] for k,v in metadata.canonical(loc.track,loc.asset).items() if v and k!='lossless_check'}
    except embedded_art.ArtworkPolicyError as exc:
        context['comparison_error']=str(exc)
    except (ValueError,TypeError,KeyError,tag_adapter.TagAdapterError):
        context['comparison_error']='Catalog comparison unavailable; current metadata or output policy could not be interpreted safely.'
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
        compared=bool(expected) and (bool(desired) or bool(desired_policy and values)) and not (field=='lossless_check' and context.get('share_marker_unknown'))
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
        if not Location.objects.filter(pk=loc.pk,present=True,generation=loc.generation,asset_id=loc.asset_id,track_id=loc.track_id).exists():
            raise ValueError('Catalog changed during inspection')
    except (OSError,ValueError):
        return render(request,'native/file_detail.html',{'location':loc,'section':'catalog','read_ok':False,
            'hold_reviews':context.get('hold_reviews'),
            'error':'File or observation changed during inspection; refresh to read it again.'})
    from collections import Counter
    counts=Counter(row['status'] or 'Uncompared' for row in rows)
    context['field_filters']=[(name,counts[name]) for name in
        ('Matches','Different','Missing','Unsupported','Withheld','Uncompared') if counts[name]]
    context.update(rows=rows,comparison=bool(expected),matches=matches,differences=differences,metadata_report=report)
    return render(request,'native/file_detail.html',context)
