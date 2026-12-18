"""Read-only playback of a specific current catalog observation, never a review hold."""
from django.contrib.auth.decorators import login_required
from django.http import HttpResponse
from django.shortcuts import get_object_or_404
from django.views.decorators.http import require_safe
from .configuration import effective, ROLES
from .discovery import checked_path, observation_matches
from .models import Location, Review
from . import preview, retention

@login_required
@require_safe
def play(request, pk):
    config = effective()
    loc = get_object_or_404(Location.objects.select_related('asset'), pk=pk,
        present=True, asset__isnull=False, role__in=ROLES)
    if loc.role == 'raw' and (not loc.track_id or Review.objects.filter(job__location_id=pk,
            state__in=['pending','preparing','approved','retrying']).exists()):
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
