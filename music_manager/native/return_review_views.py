"""Staff review of the impact of reopening an accepted placement."""
from uuid import UUID

from django.contrib.auth.decorators import login_required
from django.core import signing
from django.core.exceptions import ObjectDoesNotExist
from django.http import HttpResponseForbidden
from django.shortcuts import redirect, render
from django.urls import reverse
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods

from . import return_review
from .confirmations import problem
from .metadata_fields import safe_display


@login_required
@never_cache
@require_http_methods(['GET', 'POST'])
def send_back(request, pk):
    if not request.user.is_staff:
        return HttpResponseForbidden()
    back = reverse('catalog') + '?track=' + str(pk)
    # Bind the requested file (including a request without an explicit file),
    # scope and server-computed impact to this staff session and track.
    salt = f'native.return-review.{request.user.pk}.{request.session.session_key}.{pk}'
    params = request.POST if request.method == 'POST' else request.GET
    try:
        scope = params.get('scope', 'placement')
        location = UUID(params['location']) if params.get('location') else None
        if (scope not in ('placement', 'identification') or
                any(len(params.getlist(k)) > 1 for k in ('scope', 'location', 'ticket', 'reason', 'confirm'))):
            raise ValueError
    except ValueError:
        return problem(request, 'Choose a single file and review scope.', status=400, back=back)
    args = dict(track_id=pk, location_id=location, scope=scope, actor=request.user)
    selection = [scope, str(location or '')]
    try:
        if request.method == 'POST':
            reviewed = signing.loads(params.get('ticket', ''), salt=salt, max_age=900)
            if reviewed[:2] != selection or params.get('confirm') != 'return':
                raise signing.BadSignature
            reason = params.get('reason', '').strip()
            if len(reason) > 1000:
                return problem(request, 'Limit the review note to 1,000 characters.', status=400, back=back)
            if '\x00' in reason:
                return problem(request, 'Remove the invalid character in the review note.', status=400, back=back)
            review = return_review.confirm(**args, revision=reviewed[2], reason=reason)
            return redirect('review', pk=review.pk)

        plan = return_review.preview(**args)
        blocked = any(album['blocked'] for album in plan['albums'])
        by_edition = {}
        for row in plan['albums']:
            edition = row['edition']
            by_edition[edition.pk] = row
            row['title'] = safe_display(edition.title)
            row['artist'] = safe_display(edition.album_artist_credit or
                                         (edition.album_artist.name if edition.album_artist else ''))
            row['date'] = safe_display(edition.date)
            row['country'] = safe_display(edition.country)
            row['placements'] = []
        by_track = {}
        for track in plan['placements']:
            by_track[track.pk] = track
            track.return_title = safe_display(track.title)
            track.return_locations = []
            by_edition[track.edition_id]['placements'].append(track)
        for loc in plan['locations']:
            by_track[loc.track_id].return_locations.append(loc)
        return render(request, 'native/return_review.html', {
            'section': 'reviews', 'plan': plan, 'scope': scope, 'location': location,
            'title': safe_display(plan['track'].title), 'blocked': blocked,
            'ticket': '' if blocked else signing.dumps([*selection, plan['revision']], salt=salt),
        })
    except signing.BadSignature:
        return problem(request, 'This preview expired or the selection changed. Review the impact again.', back=back)
    except return_review.ReturnReviewError as exc:
        return problem(request, str(exc), back=back)
    except ObjectDoesNotExist:
        return problem(request, 'The track or source is no longer available. Check its locations.', back=back)
