"""Authenticated playback of current catalog and processing observations."""
from pathlib import Path
from django.contrib.auth.decorators import login_required
from django.http import HttpResponse
from django.shortcuts import get_object_or_404
from django.views.decorators.http import require_safe
from django.views.decorators.cache import never_cache
from .configuration import effective, ROLES
from .discovery import AUDIO_SUFFIXES, checked_path, observation_matches
from .models import Job, Location, Review
from . import preview, retention

RAW_REVIEW_STATES = ('pending', 'preparing', 'approved', 'retrying')


def catalog_preview_offers(locations, config):
    """Bounded display hints only; play() rechecks the actual file on demand."""
    allowed = [loc for loc in locations if loc.present and loc.asset_id and loc.role in ROLES
               and loc.root == config[ROLES[loc.role]]]
    raw = [loc.pk for loc in allowed if loc.role == 'raw' and loc.track_id]
    protected = set(Review.objects.filter(job__location_id__in=raw, state__in=RAW_REVIEW_STATES)
                    .values_list('job__location_id', flat=True).distinct()) if raw else set()
    return {loc.pk for loc in allowed if loc.role != 'raw' or (loc.track_id and loc.pk not in protected)}

@login_required
@require_safe
def play(request, pk):
    config = effective()
    loc = get_object_or_404(Location.objects.select_related('asset'), pk=pk,
        present=True, asset__isnull=False, role__in=ROLES)
    if loc.role == 'raw' and (not loc.track_id or Review.objects.filter(job__location_id=pk,
            state__in=RAW_REVIEW_STATES).exists()):
        return HttpResponse('Open the pending review to preview this source.', status=409)
    if request.GET.get('generation') != str(loc.generation) or request.GET.get('asset') != str(loc.asset_id):
        return HttpResponse('Catalog observation changed. Reopen the source.', status=409)
    try:
        path = checked_path(loc, config)
        if not observation_matches(path.stat(), loc.signature, loc.portable_signature) or retention.digest(path) != loc.asset.sha256:
            raise ValueError('Source changed')
        if checked_path(loc,config)!=path or not observation_matches(path.stat(),loc.signature,loc.portable_signature):
            raise ValueError('Source changed during preview check')
        if not Location.objects.filter(pk=pk, present=True, generation=loc.generation, asset_id=loc.asset_id,
                                       role=loc.role, root=loc.root, relative_path=loc.relative_path).exists():
            raise ValueError('Catalog changed')
        return preview.fallback(request, path, config) if request.GET.get('compatible') == '1' else preview.audio(request, path)
    except (OSError, ValueError):
        return HttpResponse('Current audio is unavailable or changed. Reconcile before playback.', status=409)


def current_job_source(job):
    loc = job.location
    return bool(loc and loc.present and loc.role in ROLES and
                loc.generation == job.generation and loc.signature == job.signature and
                Path(loc.relative_path).suffix.casefold() in AUDIO_SUFFIXES)


def job_preview_offer(job):
    """Cheap page/poll hint only. The playback endpoint checks live bytes."""
    if job.kind not in ('raw', 'adopt') or not job.location_id:
        return None
    if Review.objects.filter(job=job, state='pending').exists():
        return 'review'
    return 'original' if current_job_source(job) else None


@login_required
@require_safe
@never_cache
def play_job(request, pk):
    job = get_object_or_404(Job.objects.select_related('location__asset'), pk=pk,
                            kind__in=('raw', 'adopt'), location__isnull=False)
    # Pending reviews retain exactly the existing source/hold/digest and
    # missing-source sweep safeguards. Never use a hold directly from a job.
    pending = Review.objects.filter(job=job, state='pending').order_by('-created_at', '-pk').first()
    if pending:
        from . import reviews
        return reviews.preview(request, pending.pk)
    if not current_job_source(job):
        return HttpResponse('Original job source is no longer current. Reconcile and open the current job.', status=409)
    loc = job.location
    config = effective()
    try:
        path = checked_path(loc, config)
        if not observation_matches(path.stat(), loc.signature, loc.portable_signature):
            raise ValueError('Source changed')
        # A failed early analysis may have no recorded byte digest. In that
        # case allow only the exact discovered observation (generation/size/
        # mtime/inode), not an invented digest or a newer replacement file.
        analysis = job.result.get('analysis') or {}
        expected = analysis.get('sha256') if isinstance(analysis, dict) else None
        if not expected and loc.asset_id:
            expected = loc.asset.sha256
        if expected and retention.digest(path) != expected:
            raise ValueError('Source content changed')
        if checked_path(loc, config) != path or not observation_matches(path.stat(), loc.signature, loc.portable_signature):
            raise ValueError('Source changed during preview check')
        if not Location.objects.filter(pk=loc.pk, present=True, generation=job.generation,
                signature=job.signature, portable_signature=loc.portable_signature,
                role=loc.role, root=loc.root, relative_path=loc.relative_path, asset_id=loc.asset_id).exists():
            raise ValueError('Observation changed')
        # A review may have become pending during the check. Never bypass its
        # source selection/hold and sweep behavior.
        if Review.objects.filter(job=job, state='pending').exists():
            return HttpResponse('Review source changed; reopen processing details.', status=409)
        return preview.fallback(request, path, config) if request.GET.get('compatible') == '1' else preview.audio(request, path)
    except (OSError, ValueError):
        return HttpResponse('Original job audio is unavailable or changed. Reconcile before playback.', status=409)
