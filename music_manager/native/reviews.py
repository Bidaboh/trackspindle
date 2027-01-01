"""Review source handling and authenticated candidate decisions."""
import hashlib
import json
import os
import stat
import uuid
from types import SimpleNamespace
from urllib.parse import urlencode

from django.db.models import Count
from django.db.models.functions import Substr
from django.core import signing
from django.urls import reverse
from django.contrib.auth.decorators import login_required
from . import acoustid
from django.core.paginator import Paginator
from django.db import transaction
from django.http import QueryDict, FileResponse, HttpResponseForbidden, HttpResponse
from django.shortcuts import render,redirect,get_object_or_404
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_POST, require_safe
from .configuration import effective
from .models import Control, Review, ReviewCandidate, ReviewDecision, Job, Event, Track, Edition, ExternalIdentity, Statistics
from .restore_dispatch import blocked as restore_blocked
from . import identification_policy, processing, identity, local_identity, review_comparison, pcm, retention
from .discovery import signature
from .pagination import page as keyset_page
from .library_browse import library_page, page_size
from .preview import review_candidate

def conflict(message):
    return HttpResponse(message,status=409,content_type='text/plain; charset=utf-8')

def available(review,config,*,verify=None,observe=None):
    try:
        # Every successful source_for branch checks the recorded digest when
        # present. Require it here so a page of selections needs one hash each.
        return processing.source_for(review.job,config,require_digest=True,
                                     verify=verify or processing.verified_source,observe=observe)
    except (OSError,ValueError):
        return None


def staff_current(actor,config=None):
    """Final admission under Control. Keep the account locked through commit."""
    from .restore_dispatch import staff_allowed
    return staff_allowed(actor.pk,config,reconciled=True)


def file_stamp(info):
    return signature(info),info.st_ctime_ns


def source_record(record):
    from .models import Location
    if isinstance(record,Location):
        return (record.role,record.root,record.relative_path,record.generation,record.signature,
                record.portable_signature,record.asset_id,record.track_id,record.present,record.managed)
    return (record.job_id,record.resource_key,record.state,record.destination,record.source,
            record.expected_sha256,record.details,record.updated_at)


def source_case(row):
    job=row.job
    return (version(row,job),row.held_location_id,job.location_id,job.generation,job.signature,
            job.kind,job.step,job.result.get('asset_id'),job.result.get('track_id'),
            (job.result.get('analysis') or {}).get('sha256'))


def observe_source(row,config):
    """Hash through a pinned descriptor before taking any decision locks."""
    from .models import Location
    audit=_SourceAudit(config)
    case=source_case(row)
    def observe(path,expected,record):
        if audit.verify(path,expected):
            return SimpleNamespace(path=path,stamp=audit.stamp,case=case,model=type(record),
                                   pk=record.pk,record=source_record(record))
    try:
        return processing.source_for(row.job,config,require_digest=True,observe=observe)
    except (Location.DoesNotExist,OSError,ValueError,RuntimeError):
        return None


def sources_current(rows,config):
    observations={}
    for row in rows:
        item=observe_source(row,config)
        if not item:return {}
        observations[row.pk]=item
    return observations


def sources_locked(rows,observations):
    """Recheck after the last wait, with the reviews and their jobs locked."""
    from .models import FileOperation,Location
    if not observations or len(rows)!=len(observations) or not all(observations.values()):
        return False
    for model in (Location,FileOperation):
        ids={item.pk for item in observations.values() if item.model is model}
        if not ids:continue
        records={obj.pk:source_record(obj) for obj in model.objects.select_for_update()
                 .filter(pk__in=ids).order_by('pk')}
        if any(records.get(item.pk)!=item.record for item in observations.values() if item.model is model):
            return False
    try:
        for row in rows:
            item=observations.get(row.pk)
            if not item or source_case(row)!=item.case:return False
            with retention.open_directory(item.path.parent) as parent:
                info=os.stat(item.path.name,dir_fd=parent,follow_symlinks=False)
                if not stat.S_ISREG(info.st_mode) or file_stamp(info)!=item.stamp:
                    return False
    except (OSError,ValueError):
        return False
    return True


class _SourceAudit:
    """Pin source bytes for decisions and distinguish absence from uncertainty during a scan."""
    def __init__(self, config):
        self.config = config
        self.roots = {}
        self.missing = set()
        self.issue = ''
        self.candidate = None

    def observe(self, role, recorded, relative):
        self.candidate = None
        try:
            root = retention.role_root(self.config, role)
            if str(root) != recorded:
                raise ValueError
            if root not in self.roots:
                with retention.open_directory(root) as fd:
                    self.roots[root] = os.fstat(fd)
            self.candidate = retention.safe_path(root, relative)
        except (KeyError, TypeError, OSError, ValueError, RuntimeError):
            self.issue = 'Check storage access and restore the recorded review directory in Settings. The source scan will retry.'

    def failed(self, exc):
        if isinstance(exc, processing.SourceChanged):
            return
        if isinstance(exc, FileNotFoundError) and self.candidate:
            self.missing.add(self.candidate)
        elif not self.issue:
            self.issue = 'A review source could not be checked safely. Check file access and storage availability.'

    def verify(self, path, expected):
        # is_file() can hide read errors. A changed digest counts only after a
        # complete read from one stable, ordinary file.
        self.candidate = None  # A disappearance during the read is uncertain.
        if (not isinstance(expected, str) or len(expected) != 64
                or any(ch not in '0123456789abcdef' for ch in expected)):
            raise ValueError('Invalid recorded review digest')
        try:
            before = path.lstat()
        except FileNotFoundError:
            self.missing.add(path)
            return None
        if not stat.S_ISREG(before.st_mode):
            raise ValueError('Unsafe review source')
        with retention.open_directory(path.parent) as parent:
            flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
            with os.fdopen(os.open(path.name, flags, dir_fd=parent), 'rb') as stream:
                stamp = file_stamp(before)
                if file_stamp(os.fstat(stream.fileno())) != stamp:
                    raise ValueError('Review source changed while opening')
                os.set_blocking(stream.fileno(), True)
                digest = hashlib.sha256()
                size = 0
                while chunk := stream.read(1024 * 1024):
                    size += len(chunk)
                    if size > before.st_size:
                        raise ValueError('Review source grew during reading')
                    digest.update(chunk)
                if (size != before.st_size or file_stamp(os.fstat(stream.fileno())) != stamp
                        or path.resolve(strict=True) != path or file_stamp(path.lstat()) != stamp):
                    raise ValueError('Review source changed while reading')
                self.stamp=stamp
        return path if digest.hexdigest() == expected else None

    def uncertainty(self):
        if self.issue:
            return self.issue
        if not self.roots:
            return 'A pending review lacks the recorded file evidence needed to check its source.'
        try:
            for path in self.missing:
                try:
                    path.lstat()
                except FileNotFoundError:
                    continue
                return 'The review source differs from the catalog. Include it in discovery, restore its directory in Settings and allow a fresh scan.'
            for root, observed in self.roots.items():
                with retention.open_directory(root) as fd:
                    if not os.path.samestat(observed, os.fstat(fd)):
                        raise ValueError
                    with os.scandir(fd) as entries:
                        next(entries, None)
        except (OSError, ValueError):
            return 'A review source directory changed or could not be read. Check directory access.'
        return ''


def sweep(config):
    # Leave the persisted flag set on an interrupted/error sweep; the supervisor
    # retries it. No decisions may proceed until the entire sweep completes.
    retry_reason = ''
    for review in Review.objects.filter(state='pending').select_related('job__location','held_location').iterator(chunk_size=200):
        audit = _SourceAudit(config)
        try:
            processing.source_for(review.job, config, require_digest=True, verify=audit.verify, audit=audit)
        except (OSError, ValueError):
            issue = audit.uncertainty()
            if issue:
                retry_reason = retry_reason or issue
                continue
            with transaction.atomic():
                job=Job.objects.select_for_update().get(pk=review.job_id)
                row=Review.objects.select_for_update().get(pk=review.pk)
                if row.state=='pending' and job.state=='review':
                    if (version(row, job) != version(review, review.job)
                            or row.held_location_id != review.held_location_id):
                        retry_reason = retry_reason or 'A pending review changed during its source check. Waiting to check the updated case.'
                        continue
                    from .identity_progress import IdentityProgress, dirty
                    if IdentityProgress.objects.filter(review=row,outcome='Pending').update(
                            status='',outcome='Unavailable',pending_trigger=None):
                        dirty()
                    row.state='source_missing';row.save(update_fields=['state','updated_at'])
                    job.state='blocked';job.step='review_source_missing';job.save(update_fields=['state','step','updated_at'])
                    Event.objects.create(job=job,kind='review_source_missing',message='Review source missing or changed')
    if not retry_reason:
        Control.objects.filter(pk=1).update(review_sweeping=False)
    return retry_reason


def sweep_error(sweeping):
    if not sweeping:
        return ''
    return Statistics.objects.filter(pk='discovery_health').values_list('data__reviews', flat=True).first() or ''

def begin_source_sweep():
    with transaction.atomic():
        control=Control.objects.select_for_update().get(pk=1)
        if control.review_sweeping:
            return False
        control.review_sweeping=True;control.save(update_fields=['review_sweeping','updated_at'])
    return True


def missing(config, request=None):
    if not begin_source_sweep():
        return conflict('Review source scan in progress')
    # Supervisor performs the persisted scan independently of HTTP timeouts.
    return redirect(inbox_url(request) if request is not None else reverse('reviews'))


STATES = {'pending': 'Pending', 'approved': 'Approved', 'resolved': 'Resolved',
          'source_missing': 'Source missing', 'dismissed': 'Dismissed', 'retrying': 'Retrying'}
KINDS = {'': 'All types', 'identity': 'Raw identification', 'quality': 'Quality review',
         'adopt': 'Existing library', 'unknown': 'Review type unavailable'}
BULK_LIMIT = 50


def purpose_expression():
    from django.db.models import Case, When, Value, CharField
    from .diagnostics import CODES
    # Older closed cases have no reliable relationship to the current step.
    return Case(
        When(job__kind='adopt', then=Value('adopt')),
        When(diagnostic__review_evidence__purpose='quality', then=Value('quality')),
        When(diagnostic__review_evidence__purpose='identity', then=Value('identity')),
        When(diagnostic_code='QUALITY_REVIEW', then=Value('quality')),
        When(job__kind='raw', diagnostic_code__in=CODES-{'QUALITY_REVIEW','AUTOMATIC'}, then=Value('identity')),
        When(state='pending', job__state='review', job__step='quality_review', then=Value('quality')),
        When(state='pending', job__state='review', job__step='identity_review', then=Value('identity')),
        default=Value('unknown'), output_field=CharField())


def candidate_revision(row):
    # Appends to an existing pending case serialize on the review lock.
    # Read one indexed entry, even for a history of full-roster searches.
    return row.reviewcandidate_set.order_by('-pk').values_list('pk',flat=True).first() or 0


def inbox_source_condition():
    """Match the selectable catalog observation without opening music files."""
    from django.db.models import F, Q
    return ((Q(job__location__isnull=False) | Q(held_location__isnull=False)) &
            (~Q(job__kind='adopt') | Q(job__location__isnull=False, job__location__present=True,
                job__location__generation=F('job__generation'), job__location__signature=F('job__signature'))))


def original_rank(row, selected):
    from .diagnostics import agreement
    from .review_comparison import RANKING
    keys=('release_id','track_id','provider_link','local_track_id','manual_lookup','method')
    projection=row.reviewcandidate_set.order_by(*RANKING).values_list(*('evidence__'+key for key in keys))
    return agreement(selected,(dict(zip(keys, values)) for values in projection.iterator(chunk_size=256)))


def inbox_query(request):
    try:
        return signing.loads(request.GET.get('inbox', ''), salt='review-inbox', max_age=86400)
    except signing.BadSignature:
        return ''


def inbox_url(request, *, focus=None, recount=False):
    url = reverse('reviews')
    query = inbox_query(request)
    if not query:
        return url
    # Only a query generated by this listing can be restored, never a destination.
    url += '?' + query
    if recount:
        url += '&recount=1'
    if focus:
        url += '#case-' + str(focus)
    return url


def returned_sources():
    """Recover the reviewed filename without exposing the private hold name."""
    from django.db.models import F, TextField
    from django.db.models.fields.json import KeyTextTransform
    from django.db.models.functions import Cast
    from .models import PlacementReturn
    return PlacementReturn.objects.alias(source_id=Cast('location_id', TextField())).filter(
        source_id=KeyTextTransform('source', 'review__job__result__manual_return'),
        location__generation=F('generation'), location__asset_id=F('asset_id'))


def inbox_listing(params):
    state = params.get('state', 'pending')
    if state not in STATES:
        state = 'pending'
    kind = params.get('kind', '')
    if kind not in KINDS:
        kind = ''
    query = params.get('q', '').strip()
    oldest = params.get('order') == 'oldest'
    filters = dict(state=state, kind=kind, q=query, size=page_size(params),
                   order='oldest' if oldest else 'newest')
    qs = Review.objects.filter(state=state).annotate(review_purpose=purpose_expression())
    topic = params.get('topic','')
    if topic in review_comparison.TOPICS and state=='pending':
        filters['topic'] = topic
        qs = qs.alias(review_topic=review_comparison.topic_expression()).filter(review_topic=topic)
    if kind:
        qs = qs.filter(review_purpose=kind)
    if query:
        from django.db.models import Q
        returned = returned_sources().filter(location__relative_path__icontains=query)
        qs = qs.filter(Q(job__location__relative_path__icontains=query) |
                       Q(pk__in=returned.values('review_id')))

    # Folder view only rearranges the current slice. Keep its cursor unchanged.
    order = ('created_at', 'pk') if oldest else ('-created_at', 'pk')
    return filters, qs, order


def review_navigation(request, pk, *, forward_only=False):
    """Replay the signed inbox slice using only IDs and ordering keys."""
    query = inbox_query(request)
    if not query:
        return {}
    params = QueryDict(query)
    filters, qs, order = inbox_listing(params)
    if forward_only and filters['state'] != 'pending':
        return {}
    grouped = params.get('group') == 'folder'

    def read_page(data):
        # The cursor belongs to the list route, without display-only grouping.
        listing = SimpleNamespace(path=reverse('reviews'), GET=data)
        return keyset_page(qs.values('pk', 'created_at'), listing, order,
                           size=filters['size'], numbered=True)

    params = params.copy()
    params.pop('group', None)
    page = read_page(params)
    ids = [row['pk'] for row in page]
    if pk not in ids:
        return {}
    position = ids.index(pk)

    def adjacent(step):
        target = position + step
        token = request.GET['inbox']
        if 0 <= target < len(ids):
            case = ids[target]
        else:
            boundary = page.next_url if step > 0 else page.previous_url
            if not boundary:
                return ''
            other = read_page(QueryDict(boundary[1:]))
            if not other:
                return ''
            case = other.object_list[0 if step > 0 else -1]['pk']
            destination = boundary[1:] + ('&group=folder' if grouped else '')
            token = signing.dumps(destination, salt='review-inbox', compress=True)
        return reverse('review', args=[case]) + '?' + urlencode({'inbox': token, 'adjacent': 1})

    return {'previous_review': '' if forward_only else adjacent(-1),
            'next_review': adjacent(1), 'folder_order': grouped,
            'oldest_first': filters['order'] == 'oldest'}


@login_required
@never_cache
@require_safe
def index(request):
    control = Control.objects.get(pk=1)
    filters, qs, order = inbox_listing(request.GET)
    state, query = filters['state'], filters['q']
    grouped = request.GET.get('group') == 'folder'
    # Only calculate the full breakdown on request. Never load the jobs'
    # analysis blobs or all candidates into the web process.
    ctx_topics = []
    if state=='pending' and request.GET.get('breakdown')=='1':
        base = inbox_listing(dict(filters,topic=''))[1]
        totals = base.annotate(topic_key=review_comparison.topic_expression()).order_by().values(
            'topic_key').annotate(total=Count('pk'))
        for item in totals:
            key = item['topic_key']
            ctx_topics.append((review_comparison.TOPICS[key],item['total'],
                '?'+urlencode(dict(filters,topic=key,group='folder' if grouped else ''))))
        ctx_topics.sort(key=lambda item:(-item[1],item[0]))
    if state=='pending':
        qs = qs.annotate(topic_key=review_comparison.topic_expression())
    qs = qs.annotate(inbox_source_ok=inbox_source_condition()).select_related('job__location', 'held_location').only(
        'state', 'created_at', 'updated_at', 'reason', 'diagnostic_code', 'held_location__present', 'job__state', 'job__kind',
        'job__step', 'job__generation', 'job__signature', 'job__location__root',
        'job__location__relative_path', 'job__location__role', 'job__location__present',
        'job__location__generation', 'job__location__signature')
    ctx = library_page(request, qs, order, filters)
    page = ctx['page']
    cursor = request.GET.get('cursor', '')
    if cursor and len(cursor) <= 4096 and (page.number > 1 or page.next_url):
        filters['cursor'] = cursor
    flat_url = '?' + urlencode(filters)
    folder_url = flat_url + '&group=folder'
    if grouped:
        for attr in ('first_url', 'previous_url', 'next_url'):
            if getattr(page, attr):
                setattr(page, attr, getattr(page, attr) + '&group=folder')
        for item in ctx['nearby']:
            if item['url']:
                item['url'] += '&group=folder'
        ctx['recount_url'] += '&group=folder'
    token = signing.dumps((folder_url if grouped else flat_url)[1:], salt='review-inbox', compress=True)
    from .models import IdentityProgress
    signals={v.review_id:v for v in IdentityProgress.objects.filter(review_id__in=[r.pk for r in page])}
    counts = review_comparison.candidate_counts(
        ReviewCandidate.objects.filter(review_id__in=[row.pk for row in page]))
    bulk = request.user.is_staff and state == 'pending' and not control.review_sweeping
    original_ids = [row.pk for row in page if row.diagnostic_code == 'MANUAL_RETURN']
    originals = {item.review_id:item.location for item in returned_sources().filter(
        review_id__in=original_ids).select_related('location').only(
            'review_id','location__role','location__root','location__relative_path')}
    groups = {}
    eligible = 0
    for row in page:
        job = row.job
        loc = originals.get(row.pk, job.location)
        path = loc.relative_path if loc else ''
        folder, _, filename = path.rpartition('/')
        row.filename = filename or 'Path unavailable'
        row.folder = folder or ('Top level' if path else 'Location unavailable')
        if row.diagnostic_code == 'MANUAL_RETURN' and row.pk not in originals:
            row.filename = 'Returned audio'
            row.folder = 'Protected review copy'
        row.signal=signals.get(row.pk)
        row.topic_label = review_comparison.TOPICS.get(getattr(row,'topic_key',''),'')
        row.candidate_counts = counts.get(row.pk, review_comparison.EMPTY_COUNTS)
        row.category = KINDS[row.review_purpose]
        stale = job.kind == 'adopt' and not row.inbox_source_ok
        row.eligible = bulk and job.state == 'review' and row.inbox_source_ok and row.diagnostic_code != 'MANUAL_RETURN'
        eligible += int(row.eligible)
        if state == 'source_missing' or stale:
            row.source = 'Source missing or changed'
        elif state == 'pending' and row.diagnostic_code == 'MANUAL_RETURN':
            row.source = 'Manual hold · Choose a placement'
        elif row.held_location_id:
            row.source = 'Review hold recorded' if row.held_location.present else 'Hold marked missing'
        elif job.kind == 'adopt':
            row.source = 'Read-only adoption'
        elif loc:
            row.source = loc.role.capitalize() + (' source recorded' if loc.present else ' marked missing')
        else:
            row.source = 'No location recorded'
        key = (loc.role, loc.root, folder) if grouped and loc else None
        if key not in groups:
            groups[key] = dict(folder=row.folder, role=loc.role if loc else '', rows=[])
        groups[key]['rows'].append(row)
    if request.user.is_staff and not control.review_sweeping:
        from .reconsider import inbox_previews
        ctx['previews'] = inbox_previews(filters, [row.pk for row in page if row.eligible])
    if eligible:
        from .diagnostic_views import inbox_export
        ctx['diagnostic_fields'] = inbox_export(request, page, filters)
    ctx.update(filters, topics=review_comparison.TOPICS.items(), breakdown=ctx_topics,
               breakdown_url=flat_url.split('&cursor=')[0]+'&breakdown=1'+('&group=folder' if grouped else ''),
               states=STATES.items(), kinds=KINDS.items(), query=query,
               state_label=STATES[state], grouped=grouped, groups=groups.values(), inbox=token,
               flat_url=flat_url, folder_url=folder_url, eligible=eligible, limit=BULK_LIMIT,
               bulk=bulk, sweeping=control.review_sweeping, sweep_error=sweep_error(control.review_sweeping), section='reviews',
               notice=request.session.pop('review_notice', None))
    return render(request, 'native/reviews.html', ctx)


def playback_identity(review, job):
    return (job.kind=='raw' and job.step=='quality_review' and review.state=='pending'
            and (review.diagnostic_code=='QUALITY_REVIEW' or
                 not review.diagnostic_code and review.reason.startswith('Quality'))
            and bool(job.result.get('track_id') and job.result.get('asset_id')))


def playback_preview(request,review,job,track):
    from .models import AudioAsset
    asset=AudioAsset.objects.only('sha256').get(pk=uuid.UUID(str(job.result['asset_id'])))
    return {'version':version(review,job),'actor':request.user.pk,
            'binding':processing.playback_binding(review,job,asset,track)}


def placement_search_available(review):
    """Only a live identification checkpoint can accept search results."""
    job = review.job
    return (review.state == 'pending' and job.state == 'review'
            and job.step == 'identity_review' and bool(job.result.get('analysis')))


def review_controls(request, review, stale, analysis):
    """Project known restrictions. Source and database checks still run on POST."""
    job = review.job
    sweeping = Control.objects.get(pk=1).review_sweeping
    active = review.state == 'pending' and job.state == 'review' and not (stale or sweeping)
    staff = active and request.user.is_staff
    restoring = staff and restore_blocked()
    decide = staff and not restoring
    quality = review.state == 'pending' and job.step == 'quality_review'
    playback = ticket = ''
    track = None
    if quality and job.result.get('track_id'):
        try:
            track_id = uuid.UUID(str(job.result['track_id']))
        except ValueError:
            track_id = None
        if track_id:
            track = Track.objects.select_related('edition','recording__artist').filter(pk=track_id).first()
    if quality and decide:
        if job.kind == 'adopt':
            playback = 'Existing-library reviews cannot grant playback-only approval.'
        elif not playback_identity(review, job) or not track:
            playback = 'Playback-only approval requires a recorded track and audio asset. Check the identification first.'
        elif not effective()['MEDIA_WRITE_ENABLED']:
            playback = 'Playback-only approval requires media writes, which are disabled.'
        else:
            try:
                ticket=signing.dumps(playback_preview(request,review,job,track),salt='native.playback-review')
            except (ValueError,processing.AudioAsset.DoesNotExist):
                playback='Audio or placement evidence changed. Retry analysis before granting playback.'
    path = job.location.relative_path if job.location else ''
    return dict(filename=path.rpartition('/')[2] or 'Review audio', sweeping=sweeping, sweep_error=sweep_error(sweeping),
                restoring=restoring, can_listen=active, can_decide=decide,
                can_search=decide and bool(analysis) and placement_search_available(review),
                quality_case=review.review_purpose=='quality',
                playback_track=track, playback_block=playback, playback_ticket=ticket,
                can_manual=decide and job.step == 'identity_review' and bool(analysis.get('sha256')))


def recent_local_editions(actor):
    """A personal shortcut from saved decisions, never a proposed identity."""
    decisions = (ReviewDecision.objects.filter(actor=actor).order_by('-pk')
                 .values_list('decision__action', 'decision__candidate__edition_uuid')[:25])
    ids = list(dict.fromkeys(value for action, value in decisions
                             if action == 'approve' and identity.valid_external_id(value)))
    editions = Edition.objects.filter(local_state__in=('draft', 'confirmed'),
                                      album__merged_into=None).only(
        'id', 'local_state', 'title', 'album_artist_credit', 'date').in_bulk(ids)
    return [editions[uuid.UUID(key)] for key in ids if uuid.UUID(key) in editions][:3]


def folder_cases(loc, prefix):
    """Pending direct children of an original source folder, never a shared hold."""
    return (Review.objects.filter(
        state='pending', job__state='review', job__location__role=loc.role,
        job__location__root=loc.root, **retention.folder_prefix(prefix, relation='job__location__'),
    ).alias(leaf=Substr('job__location__relative_path', len(prefix) + 1))
      .exclude(leaf__contains='/').exclude(leaf='').values(
          'pk', 'created_at', 'job__step', 'job__kind', 'job__location__relative_path'))


def album_work(request, review, controls, params):
    """Read related cases and positions only on demand, independent of candidate paging."""
    context = {}
    loc = review.job.location
    if loc and loc.relative_path and not controls['sweeping']:
        folder, slash, _ = loc.relative_path.rpartition('/')
        prefix = folder + slash
        context['source_folder'] = folder or 'Top level'
        if request.GET.get('folder') == '1':
            # Only immediate siblings under the same original root and role.
            # Never group by a shared hold directory or a filename fragment.
            cases = folder_cases(loc, prefix).exclude(pk=review.pk)
            query = params.copy()
            query['folder'] = '1'
            query['siblings_cursor'] = request.GET.get('siblings_cursor', '')[:4096]
            page = keyset_page(cases, request, ('-created_at', 'pk'), size=25,
                               param='siblings_cursor', query_params=query)
            for case in page:
                case['filename'] = case['job__location__relative_path'][len(prefix):]
            context.update(folder_open=True, siblings=page)

    if not controls['can_search']:
        return context
    recent = recent_local_editions(request.user)
    context['recent_editions'] = recent
    chosen = next((edition for edition in recent if str(edition.pk) == request.GET.get('roster')), None)
    if chosen:
        query = params.copy()
        query['roster'] = str(chosen.pk)
        query['tracks_cursor'] = request.GET.get('tracks_cursor', '')[:4096]
        positions = Track.objects.filter(edition=chosen).values('pk', 'disc', 'position', 'title')
        context.update(roster_edition=chosen, positions=keyset_page(
            positions, request, ('disc', 'position'), size=25, param='tracks_cursor', query_params=query))
    return context


@login_required
@never_cache
@require_safe
def detail(request,pk):
    review=get_object_or_404(Review.objects.select_related('job__location','held_location').annotate(
        review_purpose=purpose_expression()),pk=pk)
    navigation = review_navigation(request, pk)
    # A case can leave the filtered page between rendering a link and following it.
    if request.GET.get('adjacent') == '1' and not navigation:
        return redirect(inbox_url(request, recount=True))
    all_records = review.reviewcandidate_set.all()
    choices = all_records
    from .diagnostics import review_inputs
    analysis,local,policy,review_attempt=review_inputs(review)
    recording = None
    if (review.state=='pending' and review.job.step=='identity_review'
            and not review.job.result.get('manual_return')):
        recording = review_comparison.recording_focus(all_records, analysis)
    search_added = Event.objects.filter(job=review.job,kind='review_search',
        data__review=str(review.pk),data__added__gt=0).exists() if review.review_purpose in ('identity','adopt') else False
    lookup=None
    key=request.GET.get('lookup','')
    if key.isascii() and key.isdigit() and len(key)<19:
        lookup=Event.objects.filter(job=review.job,kind='review_search',pk=key,
            data__review=str(review.pk)).first()
        if lookup and lookup.data.get('selected_candidate'):
            choices = choices.filter(pk=lookup.data['selected_candidate'])
        elif lookup and lookup.data.get('added'):
            choices=choices.filter(pk__range=lookup.data['range'])
    # Comparison slots can span filters and pages but never cross reviews.
    params = QueryDict('', mutable=True)
    params['inbox'] = request.GET.get('inbox', '') if inbox_query(request) else ''
    if lookup:
        params['lookup'] = str(lookup.pk)
    for name in ('source', 'year', 'country', 'disc', 'position', 'records', 'page'):
        if request.GET.get(name):
            params[name] = request.GET[name]
    selected = [review_comparison.candidate_id(request.GET.get(name)) for name in ('pick', 'versus')]
    available_picks = review.reviewcandidate_set.in_bulk([key for key in selected if key])
    picks = [available_picks[key] for key in dict.fromkeys(selected) if key in available_picks]
    for name, item in zip(('pick', 'versus'), picks):
        params[name] = str(item.pk)
    # Every search starts a fresh lookup while retaining only this review's
    # validated comparison slots and signed inbox navigation.
    search_params = {name: params[name] for name in ('inbox', 'pick', 'versus') if params.get(name)}
    search_url = reverse('review-decision', args=[pk])
    if search_params:
        search_url += '?' + urlencode(search_params)
    inspect_id = review_comparison.candidate_id(request.GET.get('inspect'))
    inspecting = inspect_id in available_picks
    # Preselect only a supported recording on initial entry. Explicit
    # searches, inspection and comparison slots can still span recordings.
    if recording and recording['available'] and not lookup:
        params['recording'] = 'all' if (request.GET.get('recording')=='all' or
            recording.get('provisional') and request.GET.get('recording')!='suggested') else 'suggested'
    if inspecting:
        choices = review.reviewcandidate_set.filter(pk=inspect_id)
    else:
        if params.get('recording')=='suggested':
            choices = review_comparison.recording_rows(choices, recording['id'])
        choices = review_comparison.matching_records(choices, params)
    limited_lookup = lookup and (lookup.data.get('selected_candidate') or lookup.data.get('added'))
    scoped = inspecting or bool(limited_lookup) or params.get('recording')=='suggested' or any(params.get(k) for k in (
        'source', 'year', 'country', 'disc', 'position', 'records'))
    totals = review_comparison.candidate_counts(all_records).get(review.pk, review_comparison.EMPTY_COUNTS)
    matching = (review_comparison.candidate_counts(choices).get(review.pk, review_comparison.EMPTY_COUNTS)
                if scoped else totals)
    grouped = not inspecting and not params.get('records')
    if grouped:
        choices = review_comparison.grouped_candidates(choices)
    paginator = Paginator(choices.order_by(*review_comparison.RANKING), 50)
    # Reuse this request's aggregate for pagination. Every incomplete record
    # has its own partition, while expanded evidence has one row per record.
    paginator.count = (matching['placements'] + matching['incomplete'] if grouped
                       else matching['records'])
    candidates = paginator.get_page(params.get('page'))
    # Annotate this page with existing catalog editions without changing candidate
    # evidence, ordering or approval rules. Distinct provider editions remain distinct.
    rows=list(candidates.object_list)
    release_ids={c.evidence['release_id'] for c in rows if c.evidence.get('release_id')}
    mapped={}
    for external,entity in ExternalIdentity.objects.filter(provider='musicbrainz',kind='edition',
            external_id__in=release_ids,entity_id__isnull=False).values_list('external_id','entity_id'):
        mapped.setdefault(external,set()).add(entity)
    edition_ids={next(iter(ids)) for ids in mapped.values() if len(ids)==1}
    existing=set(Edition.objects.filter(pk__in=edition_ids).values_list('pk',flat=True))
    group = analysis.get('album_context') or {}
    acoustic, competition = acoustid.saved_summary(analysis, policy)
    competition['rows'] = list(review_comparison.competition_rows(analysis, competition))
    for candidate in rows + picks:
        candidate.supported_recording = recording and recording['id'] in (
            candidate.evidence.get('recording_id'), candidate.evidence.get('evidence_recording_id'),
            (candidate.evidence.get('provider_link') or {}).get('recording_id'))
        review_comparison.explain(candidate,analysis,acoustic['scores'])
        review_comparison.automatic_checks(candidate, analysis, competition)
        candidate.identification_summary = review_comparison.identification_summary(candidate, analysis)
        ids=mapped.get(candidate.evidence.get('release_id'),set())
        if len(ids)==1 and next(iter(ids)) in existing:
            candidate.catalog_edition_id=next(iter(ids))
    # The window count can rule out siblings only in the unfiltered list.
    targets = rows if scoped else [c for c in rows if c.suggestion_count > 1]
    review_comparison.summarize_conflicts(
        review.reviewcandidate_set.all(), targets + picks, analysis, acoustic['scores'])
    discogs_editions = {}
    discogs_ready = False
    disc_lookup = None
    if request.user.is_staff and review.state == 'pending':
        from .provider_keys import status
        from .disc_evidence import gnudb_id
        disc_lookup = gnudb_id(analysis.get('disc_evidence'))
        discogs_ready = status('discogs')[0]
        for candidate in rows:
            rid = candidate.evidence.get('release_id')
            if rid and rid not in discogs_editions:
                discogs_editions[rid] = candidate.visible_text
                candidate.edition_anchor = rid
    candidates.object_list=rows
    loc=review.job.location
    stale=review.job.kind=='adopt' and (not loc or not loc.present or
          loc.generation!=review.job.generation or loc.signature!=review.job.signature)
    from .metadata_fields import safe_display
    path_claims = [dict(hint, value=safe_display(hint['value']) or 'Withheld')
                   for hint in analysis.get('filename', {}).get('claims', [])]
    visible=review_comparison.visible_tags(analysis)
    discogs_artist = identity.first(visible, 'albumartist') or identity.first(visible, 'artist')
    if ' '.join(discogs_artist.split()).casefold() == 'various artists':
        discogs_artist = 'Various'
    from .logfiles import diagnostic
    decisions=review.reviewdecision_set.order_by('-created_at','-pk').values(
        'pk','created_at','decision__action','actor_id')[:25]
    from .identification_stats import context_guidance
    guidance = context_guidance(analysis.get('tags') or {})
    searches=(group.get('local_search') or {}).get('fingerprints') or {}
    if any(v.get('saturated') for v in searches.values()):
        guidance.append('More similar recordings were found than could be compared. These suggestions require review.')
    if lookup and lookup.data.get('notice')==identity.RECORDING_ROWS_NOTICE:
        guidance.append(identity.RECORDING_ROWS_NOTICE)
    for note in (analysis.get('album_context') or {}).get('special') or []:
        if note != 'Work or composer evidence available. Compare movement, performer and conductor separately.' and note not in guidance:
            guidance.append(note)
    from .diagnostics import review_step
    controls = review_controls(request, review, stale, analysis)
    returned = review.job.result.get('manual_return')
    if (request.user.is_staff and not stale and not returned and review.state=='pending'
            and review.job.step=='identity_review'):
        from .extended_editions import for_review
        controls['extension']=for_review(review,visible)
    if review.state == 'pending' and isinstance(returned, dict) and returned.get('review') == str(review.pk):
        previous = all_records.filter(evidence__local_track_id=returned['track']).order_by('pk').first()
        controls.update(manual_return=returned, previous_placement=previous)
        path = returned_sources().filter(review=review).values_list('location__relative_path', flat=True).first()
        controls['filename'] = path.rpartition('/')[2] if path else 'Returned audio'
        if request.user.is_staff:
            note = review.reviewdecision_set.filter(decision__action='return_to_review').values_list(
                'decision__reason', flat=True).first()
            controls['return_note'] = safe_display(note) if note else ''
    try:
        suggested_release = str(uuid.UUID(request.GET.get('suggest_release', '')[:64]))
    except ValueError:
        suggested_release = ''
    return render(request,'native/review.html',{'review':review,'review_step':review_step(review),'suggested_release':suggested_release,'guidance':guidance,'competition':competition,'candidates':candidates,'lookup':lookup,'stale':stale,
        'search_url': search_url, 'candidate_totals': totals, 'matching_counts': matching,
        'recording_focus':recording,
        'review_attempt':review_attempt, 'review_category':KINDS[review.review_purpose],
        'candidate_scope': scoped, 'browse': params, 'search_added':search_added, 'picks': picks, 'inspecting': inspecting,
        'pair_fields': list(review_comparison.pair_fields(*picks)) if len(picks) == 2 else [],
        **navigation, 'inbox':request.GET.get('inbox',''), 'inbox_url':inbox_url(request, focus=pk),
        'gnudb_id':disc_lookup, 'discogs_barcode':identity.first(visible,'barcode') if len(visible.get('barcode',[]))==1 else '',
        'discogs_artist':discogs_artist,'discogs_ready':discogs_ready, 'discogs_slots':('first','second'), 'discogs_editions':discogs_editions,
        'prefill':{k:identity.first(visible,k)
                   for k in ('artist','album','albumartist','title','date','discnumber','tracknumber')},
        'local':review_comparison.local_summary(local),
        'rejected_releases':review_comparison.rejected_releases(local),
        'lookup_rejections':review_comparison.rejected_releases(lookup.data if lookup else None),
        'pcm_reason':diagnostic(pcm.display_reason(analysis)),
        'original_tags':review_comparison.tag_rows(visible),'acoustic':acoustic,
        'decisions':decisions, 'association_notice':(local or {}).get('association_notice'), 'path_claims':path_claims, 'analysis':analysis, 'lossless':(analysis.get('quality') or {}).get('lossless') or {},
        **controls, **album_work(request, review, controls, params), 'section':'reviews'})

@login_required
@require_safe
@never_cache
def preview(request,pk):
    review=get_object_or_404(Review.objects.select_related('job'),pk=pk,state='pending')
    if Control.objects.get(pk=1).review_sweeping:
        return conflict('Review source scan in progress')
    config=effective()
    case=source_case(review)
    def observe(path,expected,record):
        candidate=review_candidate(path,expected)
        if candidate:return candidate,record
    selected=available(review,config,observe=observe)
    if not selected:
        return missing(config)
    source,record=selected
    def recheck():
        current=Review.objects.select_related('job').filter(pk=pk,state='pending').first()
        fresh=type(record).objects.filter(pk=record.pk).first()
        role=record.role if hasattr(record,'role') else record.details['role']
        if (not current or source_case(current)!=case or not fresh or source_record(fresh)!=source_record(record)
                or retention.role_root(effective(),role)!=retention.role_root(config,role)
                or Control.objects.get(pk=1).review_sweeping):
            return conflict('Review or source changed. Reopen the review after any source scan.')
    try:
        with source:
            return source.response(request,config,recheck=recheck)
    except (ValueError,OSError):
        return missing(config)

def review_problem(request, title, reason, *, case=None, provider=False):
    context = dict(section='reviews', title=title, reason=reason, provider=provider,
                   inbox_url=inbox_url(request, recount=True))
    if case:
        token = request.GET.get('inbox', '') if inbox_query(request) else ''
        context['reopen'] = reverse('review', args=[case]) + ('?' + urlencode({'inbox': token}) if token else '')
    return render(request, 'native/review_recovery.html', context, status=409)


@login_required
@require_POST
def decide(request,pk):
    if not request.user.is_staff:
        return HttpResponseForbidden()
    config=effective()
    review = Review.objects.filter(pk=pk, state='pending').first()
    if not review:
        return review_problem(request, 'Review no longer pending', 'Reload the inbox to see current cases. Do not resubmit the earlier decision.')
    if Control.objects.get(pk=1).review_sweeping:
        return review_problem(request, 'Checking pending sources', 'Review decisions and previews are temporarily unavailable. Reopen the inbox after the scan.')
    action=request.POST.get('action')
    advance = action == 'approve_next'
    if advance:
        action = 'approve'
    if action not in ('approve','retry','search','playback_only','local_search','dismiss'):
        return HttpResponseForbidden()
    if action in ('search','local_search'):
        if not placement_search_available(review):
            reason = 'Placement search requires a pending identification review with analysis.'
            if review.job.state=='review' and review.job.step in ('identity_review','quality_review'):
                reason += ' Reopen the review and choose Retry analysis to run identification again.'
            return review_problem(request, 'Placement search unavailable', reason, case=pk)
        if restore_blocked():
            return review_problem(request, 'Placement search unavailable',
                                  'Wait for database restore and library reconciliation to finish.',case=pk)
    observed=observe_source(review,config)
    if not observed:
        return missing(config, request)
    playback_path=observed.path
    # Provider calls happen outside the transaction, and the review is rechecked afterwards.
    if action in ('search','local_search'):
        before=candidate_revision(review)
        try:
            release_id=review_comparison.release_uuid(request.POST.get('release_id','').strip())
            limits={}
            rejected_releases=[]
            notice=''
            for name in ('disc','position'):
                value=request.POST.get(name,'').strip()
                if value:
                    if not value.isdecimal() or int(value)<1:
                        raise ValueError('Disc and track numbers must be positive integers')
                    limits[name]=int(value)
            query={'album':request.POST.get('album','').strip(),'artist':request.POST.get('album_artist','').strip(),'date':request.POST.get('date','').strip(),'recording_title':request.POST.get('recording_title','').strip(),'recording_artist':request.POST.get('recording_artist','').strip()}
            if action == 'search' and request.POST.get('recording_id'):
                query['recording_id'] = identity.valid_id(request.POST['recording_id'].strip())
            selected_track = None
            if action=='local_search':
                track_id=request.POST.get('local_track','').strip()
                if request.POST.get('roster'):
                    selected_track = str(uuid.UUID(track_id))
                    tracks = Track.objects.filter(pk=selected_track, edition_id=uuid.UUID(request.POST['roster']),
                                                  edition__local_state__in=('draft', 'confirmed'),
                                                  edition__album__merged_into=None)
                elif track_id:
                    tracks=Track.objects.filter(pk=uuid.UUID(track_id))
                else:
                    title=request.POST.get('title','').strip()
                    if not title or not query['album']:
                        raise ValueError('Enter both a track title and album title, or a track UUID')
                    tracks=Track.objects.filter(title__icontains=title,edition__title__icontains=query['album'])
                    if query['artist']:
                        tracks=tracks.filter(edition__album_artist_credit__icontains=query['artist'])
                rows=list(tracks.select_related('edition__album_artist','recording__artist').order_by('pk')[:101])
                if selected_track and not rows:
                    raise ValueError('This track is no longer in that local edition. Reopen the review.')
                if len(rows)>100:
                    raise ValueError('More than 100 local placements; narrow the search')
                analysis = review.job.result['analysis']
                mapping = local_identity.mappings(rows)
                options = [local_identity.candidate(track, analysis, 'manual_catalog',mapping=mapping) for track in rows]
                identification_policy.assess_local(options, analysis, config)
                for option in options:
                    option.update(manual_lookup=True, eligible=False)
            else:
                options,_,notice=identity.candidates(config,review.job.result['analysis'],release_id or None, None if release_id else query,rejections=rejected_releases)
                if not options and notice.startswith('Too many'):
                    raise ValueError(notice)
            options=[o for o in options if all(o.get(k)==v for k,v in limits.items())]
            if selected_track and not options:
                raise ValueError('The selected disc or position changed. Reopen the review.')
        except (ValueError,OSError,KeyError,identity.release_pages.DiscoveryError) as exc:
            # Do not echo provider payloads, embedded URLs or arbitrary arguments.
            local_messages = {
                'Disc and track numbers must be positive integers',
                'Enter both a track title and album title, or a track UUID',
                'This track is no longer in that local edition. Reopen the review.',
                'More than 100 local placements; narrow the search',
                'The selected disc or position changed. Reopen the review.',
            }
            message = str(exc)
            if message in local_messages:
                reason = message
            elif message.startswith('Too many'):
                reason = 'Too many possible placements. Narrow your search or specify a release.'
            elif action == 'local_search':
                reason = 'Check the current local edition, track title and position, then search again.'
            else:
                reason = 'Check the release and provider availability before searching again. A failed lookup does not rule out a match.'
            return review_problem(request, 'Release lookup could not finish', reason,
                                  case=pk, provider=action == 'search')
        # Retain changed evidence for a known placement. Check only the
        # relevant track IDs and discard exact repeats, including within a search.
        def evidence_key(evidence):
            return json.dumps(evidence, sort_keys=True, separators=(',', ':'))

        found = {evidence_key(option): option for option in options}
        id_key = 'local_track_id' if action == 'local_search' else 'track_id'
        track_ids = list({option[id_key] for option in options})
        fresh = found.copy()
        selected_candidate = None
        for start in range(0, len(track_ids), 500):
            prior = review.reviewcandidate_set.filter(**{
                'evidence__' + id_key + '__in': track_ids[start:start + 500]
            }).values_list('pk', 'evidence')
            for saved_id, saved in prior.iterator():
                if fresh.pop(evidence_key(saved), None) is not None and selected_track:
                    selected_candidate = saved_id
        with transaction.atomic():
            control=Control.objects.select_for_update().get(pk=1)
            if control.review_sweeping:
                return conflict('Review source scan in progress')
            job=Job.objects.select_for_update().filter(pk=review.job_id,state='review',step='identity_review').first()
            row=Review.objects.select_for_update().filter(pk=pk,job_id=review.job_id,state='pending').first()
            if (not job or not row or version(row,job)!=version(review,review.job)
                    or not staff_current(request.user,config)):
                return conflict('Identification is no longer available. Reopen the review.')
            row.job=job
            if before!=candidate_revision(row):
                return conflict('The available placements changed during this search. Review the updated list.')
            if not sources_locked([row],{row.pk:observed}):
                return missing(config,request)
            added = ReviewCandidate.objects.bulk_create([
                ReviewCandidate(review=row, evidence=option, score=option['score'])
                for option in fresh.values()
            ])
            if selected_track and added:
                selected_candidate = added[0].pk
            event=Event.objects.create(job=row.job,kind='review_search',message='Manual placement lookup',
                data={'actor':request.user.pk,'release':release_id,'query':query,'limits':limits,
                      'review':str(row.pk),'selected_candidate':selected_candidate,'found':len(found),'added':len(added),
                      'rejected_releases':rejected_releases,
                      'notice':notice if rejected_releases or notice==identity.RECORDING_ROWS_NOTICE else '',
                      'range':[added[0].pk,added[-1].pk] if added else []})
        selection = {name: request.GET[name] for name in ('pick', 'versus')
                     if review_comparison.candidate_id(request.GET.get(name))}
        params = urlencode({'lookup': event.pk, 'inbox': request.GET.get('inbox', ''), **selection})
        return redirect(reverse('review', args=[pk]) + '?' + params + '#placements')
    if action=='approve':
        candidate_id=review_comparison.candidate_id(request.POST.get('candidate'))
        if not candidate_id or request.POST.get('confirmed')!=request.POST.get('candidate'):
            return conflict('Confirm the exact edition and track position before approving.')
        before=candidate_revision(review)
        proposal=get_object_or_404(ReviewCandidate,pk=candidate_id,review=review)
        rank=original_rank(review,proposal.evidence)
    # Resolve the successor before approval removes this case from the pending
    # slice. No page reads under decision locks. The destination GET rechecks it.
    successor = review_navigation(request, pk, forward_only=True).get('next_review') if advance else None
    with transaction.atomic():
        control=Control.objects.select_for_update().get(pk=1)
        if control.review_sweeping:
            return conflict('Review source scan in progress')
        job = Job.objects.select_for_update().filter(pk=review.job_id, state='review').first()
        row = Review.objects.select_for_update().filter(pk=pk, job_id=review.job_id, state='pending').first()
        if not job or not row or version(row,job)!=version(review,review.job):
            return conflict('This case changed before the decision was saved. Return to Reviews.')
        row.job=job
        if not staff_current(request.user,config):
            return conflict('Access, settings or restore status changed. Reopen the review.')
        if action in ('retry','dismiss'):
            if job.result.get('manual_return'):
                return conflict('Choose a placement explicitly for a song returned by staff.')
            if not sources_locked([row],{row.pk:observed}):
                return missing(config,request)
            retry_or_dismiss(request.user,row,job,action,request.POST.get('reason','').strip()[:1000])
            return redirect(inbox_url(request, recount=True))
        if action=='approve':
            candidate=get_object_or_404(ReviewCandidate.objects.select_for_update(),
                                        pk=candidate_id,review=row)
            if candidate.evidence!=proposal.evidence or before!=candidate_revision(row):
                return conflict('Placements changed while preparing the decision. Review the updated list.')
            identity.lock_key('native-catalog-identity')
            if candidate.evidence.get('local_track_id'):
                track=get_object_or_404(Track.objects.select_for_update(of=('self','edition','recording')).select_related(
                    'edition__album_artist','recording__artist'),pk=candidate.evidence['local_track_id'])
                fresh = local_identity.candidate(track, job.result['analysis'], 'manual_catalog')
                if not local_identity.current_approval(candidate.evidence,fresh,job.result['analysis']):
                    return conflict('Catalog placement or identifiers changed. Search the catalog again before approving.')
            elif (not identity.review_bound(config, job.result.get('analysis') or {}, candidate.evidence)
                    or not identity.provider_tracks_current([candidate.evidence])):
                return conflict('This suggestion lacks current release evidence. Search for the release again and confirm the new result.')
            if not sources_locked([row],{row.pk:observed}):
                return missing(config,request)
            ReviewDecision.objects.create(review=row,actor=request.user,decision={
                'action':'approve','candidate':candidate.evidence,'candidate_id':candidate.pk,'original_rank':rank})
            row.state='approved'
        elif action=='playback_only':
            if not playback_identity(row, job):
                return conflict('Playback-only approval requires an identified track with a quality review')
            if not config['MEDIA_WRITE_ENABLED']:
                return conflict('Media writes are disabled')
            try:
                identity.lock_key('native-catalog-identity')
                track=(Track.objects.select_for_update(of=('self','edition','recording'))
                       .select_related('edition','recording__artist')
                       .get(pk=uuid.UUID(str(job.result['track_id']))))
                current=playback_preview(request,row,job,track)
                if not sources_locked([row],{row.pk:observed}):
                    return missing(config,request)
                ticket=signing.loads(request.POST.get('playback_ticket',''),salt='native.playback-review',max_age=900)
                if current!=ticket:
                    raise ValueError
            except (signing.BadSignature,ValueError,Track.DoesNotExist,processing.AudioAsset.DoesNotExist):
                return conflict('The playback selection changed or expired. Reload the quality review.')
            binding=current['binding']
            ReviewDecision.objects.create(review=row,actor=request.user,decision={'action':'playback_only','binding':binding})
            row.state='approved'
            job.result={**job.result,'source':str(playback_path),'manual_playback_only':binding}
        row.save(update_fields=['state','updated_at'])
        job.state='queued';job.finished_at=None;job.retry_baseline=job.attempts;job.step='retaining' if action=='playback_only' else 'review_retry';job.available_at=timezone.now()
        job.save(update_fields=['state','finished_at','retry_baseline','step','result','available_at','updated_at'])
        Event.objects.create(job=job,kind='review_decision',message=action,data={'actor':request.user.pk})
    if successor:
        return redirect(successor)
    return redirect(inbox_url(request, recount=True))


@login_required
@never_cache
@require_safe
def related(request, release_id):
    from . import group_approval
    return group_approval.directory(request, str(release_id))


@login_required
@never_cache
@require_POST
def approve_group(request, release_id):
    from . import group_approval
    return group_approval.approve(request, str(release_id))


def retry_or_dismiss(actor, review, job, action, reason='', batch=None, *, reconsider=False):
    """Caller holds the job and review locks. Never approve a placement here."""
    identity_case=job.step=='identity_review'
    data = {'action': action}
    if batch:
        data['batch'] = batch
    if action == 'dismiss':
        data['reason'] = reason
        review.state = 'dismissed'
        job.state, job.step = 'blocked', 'review_dismissed'
        job.save(update_fields=['state','step','updated_at'])
        kind = 'review_dismissed'
        message = 'Administrator closed review without accepting audio. No files removed.'
    elif action == 'retry':
        review.state = 'retrying'
        prior=job.result.get('analysis') or {}
        if job.step=='quality_review':
            data['previous_placement']=processing.reopen_placement(job)
        data['from_engine'] = review.diagnostic_engine
        data['from_code'] = review.diagnostic_code
        if reconsider:
            data['action']='reconsider' if actor else 'automatic_reconsider'
        if prior.get('sha256') and prior.get('disc_evidence'):
            job.result['prior_disc']={'sha256':prior['sha256'],'disc':prior['disc_evidence']}
        job.result = {k:v for k,v in job.result.items() if k not in ('analysis','manual_playback_only','automatic_playback_only','identification_policy')}
        if (reconsider and prior.get('version')==2 and
                (prior.get('album_context') or {}).get('engine') in (36,42,43,44,45,46,47,48,49,50,51,52,53,54,55,56,57,58,59,60,61,62,63,64,65,66,67,68,69,70,71,72,73,74,75,76,77,78,79,80,81,82,83)):
            from .section_audio import measurements
            job.result['analysis']={key:value for key,value in prior.items()
                if key not in ('album_context','acoustid','sections','section_attempts')}
            sections=measurements(prior.get('sections'),(prior.get('technical') or {}).get('duration_ms'))
            if sections:
                job.result['analysis']['sections']=sections
        # Carry only continuation coordinates. Rebuild and fingerprint the
        # list on the next analysis before using them.
        job.result.pop('membership_resume',None)
        resume=(prior.get('album_context') or {}).get('membership_resume')
        if isinstance(resume,dict):
            job.result['membership_resume']=resume
        for key in ('album_wait','provider_retries','waiting_provider','provider_poll','provider_deadline','frontier_retries','frontier_search'):
            job.result.pop(key,None)
        job.state, job.step = 'queued', 'review_retry'
        job.finished_at = None
        job.retry_baseline = job.attempts
        job.available_at = timezone.now()
        job.save(update_fields=['state','finished_at','retry_baseline','step','result','available_at','updated_at'])
        kind, message = 'review_decision', 'Retry analysis'
    else:
        raise ValueError('Unknown review action')
    if identity_case:
        data.update(version=2,after_attempt=job.attempts)
    decision=ReviewDecision.objects.create(review=review, actor=actor, decision=data)
    if identity_case:
        from .identity_progress import review_transition
        review_transition(job,review,decision,dismissed=action=='dismiss')
    review.save(update_fields=['state','updated_at'])
    Event.objects.create(job=job, kind=kind, message=message, data={'actor':actor.pk if actor else None,'batch':batch})


def version(row, job):
    return [str(row.pk), row.updated_at.isoformat(), str(job.pk), job.updated_at.isoformat()]


@login_required
@require_POST
def bulk(request):
    if not request.user.is_staff:
        return HttpResponseForbidden()
    from .confirmations import problem

    def selection_conflict(message):
        return problem(request, message, back=inbox_url(request))

    if Control.objects.get(pk=1).review_sweeping:
        return selection_conflict('Checking pending sources. Wait for the scan to finish.')
    token = request.POST.get('selection')
    salt = 'review-bulk-' + str(request.user.pk)
    try:
        if token:
            selection = signing.loads(token, salt=salt, max_age=900)
            ids = [uuid.UUID(v[0]) for v in selection['versions']]
            action = selection['action']
        else:
            ids = [uuid.UUID(v) for v in request.POST.getlist('review')]
            action = request.POST.get('action')
    except (ValueError, signing.BadSignature):
        return selection_conflict('Selection expired or invalid. Return to Reviews and select the files again.')
    if action not in ('retry','dismiss') or not 1 <= len(ids) <= BULK_LIMIT or len(set(ids)) != len(ids):
        return selection_conflict(f'Select 1 to {BULK_LIMIT} distinct pending reviews on one page and choose retry or dismiss.')
    rows = list(Review.objects.filter(pk__in=ids,state='pending',job__state='review')
                .select_related('job__location','held_location').order_by('job_id'))
    if len({r.job_id for r in rows}) != len(ids):
        return selection_conflict('A selected case changed. Refresh Reviews before continuing.')
    if any(r.job.result.get('manual_return') for r in rows):
        return selection_conflict('Open songs returned by staff individually to confirm a placement.')
    versions = [version(r,r.job) for r in rows]
    if not token:
        token = signing.dumps({'versions':versions,'action':action}, salt=salt, compress=True)
        return render(request,'native/review_confirm.html',{'rows':rows,'selection':token,
                      'action':action,'section':'reviews', 'inbox':request.GET.get('inbox',''),
                      'inbox_url':inbox_url(request)})
    if versions != selection['versions']:
        return selection_conflict('A selected case changed. No decisions were applied.')
    config = effective()
    observations=sources_current(rows,config)
    if not observations:
        return missing(config, request)
    reason = request.POST.get('reason','').strip()[:1000]
    batch = uuid.uuid4().hex
    with transaction.atomic():
        control = Control.objects.select_for_update().get(pk=1)
        if control.review_sweeping or not staff_current(request.user,config):
            return selection_conflict('Access, settings or maintenance state changed. No decisions were applied.')
        jobs = {j.pk:j for j in Job.objects.select_for_update().filter(
            pk__in=[r.job_id for r in rows],state='review').order_by('pk')}
        locked = list(Review.objects.select_for_update().filter(pk__in=ids,state='pending').order_by('job_id'))
        if [version(r,jobs[r.job_id]) for r in locked if r.job_id in jobs] != versions:
            return selection_conflict('A selected case changed. No decisions were applied.')
        for row in locked:
            row.job=jobs[row.job_id]
        if not sources_locked(locked,observations):
            return missing(config,request)
        try:
            signing.loads(token,salt=salt,max_age=900)
        except signing.BadSignature:
            return selection_conflict('Selection expired. No decisions were applied.')
        for row in locked:
            retry_or_dismiss(request.user,row,jobs[row.job_id],action,reason,batch)
    request.session['review_notice'] = {'action': action, 'count': str(len(rows))}
    return redirect(inbox_url(request, recount=True))
