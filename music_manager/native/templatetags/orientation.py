"""Read-only destinations. Never derive a return URL from a next parameter."""
from urllib.parse import unquote, urlencode

from django import template
from django.urls import reverse
from django.utils.crypto import salted_hmac

register = template.Library()


def page_generation(user, session_key):
    """A comparison marker only. The cookie and current permissions still authorize."""
    if not session_key or not user.is_authenticated or not user.is_active:
        return ''
    return salted_hmac('trackspindle.live.page.v1',
        f'{user.pk}:{user.is_staff}:{user.is_superuser}:{session_key}', algorithm='sha256').hexdigest()


@register.simple_tag(takes_context=True)
def live_page(context):
    request = context.get('request')
    return page_generation(request.user, request.session.session_key) if request else ''


# Route name, existing section key and display label.
SECTIONS = {
    'dashboard': ('dashboard', 'Dashboard'),
    'workers': ('workers', 'Worker Manager'),
    'queue': ('queue', 'Queue'),
    'metadata-requests': ('metadata_requests', 'Metadata Requests'),
    'catalog': ('catalog', 'Audio Catalog'),
    'artists': ('artists', 'Artists'),
    'albums': ('albums', 'Albums'),
    'duplicates': ('duplicates', 'Duplicates'),
    'profiles': ('publication', 'Publication Profiles'),
    'statistics': ('statistics', 'Statistics'),
    'reviews': ('reviews', 'Reviews'),
    'database': ('database', 'Database'),
    'system': ('system', 'System'),
    'settings': ('settings', 'Settings'),
    'about': ('about', 'About'),
    'accounts': ('accounts', 'Accounts'),
}

DETAILS = {
    'job': ('queue', 'Processing Details'),
    'queue-retry-history': ('queue', 'Retry history'),
    'queue-retry-request': ('queue', 'Retry request'),
    'metadata-request': ('metadata-requests', 'Metadata Request Details'),
    'metadata-request-new': ('metadata-requests', 'New metadata request'),
    'metadata-request-scope': ('metadata-requests', 'New metadata request'),
    'metadata-facts': ('metadata-requests', 'Catalog Metadata Evidence'),
    'permanent': ('catalog', 'Library reconciliation'),
    'permanent-matches': ('catalog', 'Possible matches'),
    'file-detail': ('catalog', 'File Details'),
    'review': ('reviews', 'Review Audio'),
    'review-group': ('reviews', 'Group Approval'),
    'manual-placement': ('reviews', 'Manual Identification'),
    'artist': ('artists', 'Artist Details'),
    'artist-merge': ('artists', 'Merge artists'),
    'album-groups': ('albums', 'Album groups'),
    'album-group': ('albums', 'Album group details'),
    'album-group-merge': ('albums', 'Merge album groups'),
    'album': ('albums', 'Album Details'),
    'publication-sources': ('albums', 'Publication sources'),
    'artwork-review': ('albums', 'Artwork review'),
    'local-links': ('albums', 'Recording Links'),
    'local-tracklist': ('albums', 'Local tracklist'),
    'local-new': ('albums', 'Start Local Edition'),
    'local-copy': ('albums', 'Copy edition'),
    'local-import': ('albums', 'Import tracks'),
    'duplicate': ('duplicates', 'Compare Sources'),
    'naming-settings': ('settings', 'Directory Naming and Organization'),
    'change-password': ('accounts', 'Change password'),
    'system-bulk-cleanup': ('system', 'Bulk cleanup'),
    'erase': ('database', 'Reset & erase'),
}

RELATED = {
    'dashboard': ('workers', 'queue', 'reviews'),
    'workers': ('queue', 'metadata-requests', 'system'),
    'queue': ('workers', 'queue-retry-history'),
    'metadata-requests': ('queue', 'workers'),
    'catalog': ('permanent', 'duplicates'),
    'artists': ('albums', 'catalog'),
    'albums': ('album-groups', 'profiles', 'artists'),
    'duplicates': ('catalog', 'albums'),
    'profiles': ('albums',),
    'statistics': ('catalog', 'albums', 'workers'),
    'reviews': ('catalog', 'queue'),
    'database': ('system',),
    'system': ('workers', 'database'),
    'settings': ('workers', 'profiles'),
    'accounts': ('settings',),
    'about': ('settings',),
}

# Only existing read-only filters. Never copy arbitrary query strings, action
# tickets, notices, paths, account searches or form fields into the trail.
FILTERS = frozenset("""
    alias_cursor mapping_cursor merged_cursor siblings_cursor tracks_cursor review_cursor
    outcome item_kind task_outcome task_kind slot job start inspect state kind size sort order cursor tab group role view mode preference
    track show disc year country source position pick versus records page
    lookup roster folder draft profile candidate location album artist
    choose scope status direction identity association format quality retained
    edition release publication root codec available filter type missing
    present directory ownership evidence appearance compare match origin completion outcomes linked provider category verdict reason asset version limit
""".split())


def return_path(request, route, context):
    values = []
    for key, items in request.GET.lists():
        if key not in FILTERS and not (key == 'q' and route in {
                'queue', 'reviews', 'artists', 'albums', 'album-groups', 'artist', 'album-group', 'album',
                'catalog', 'duplicates', 'metadata-requests', 'permanent', 'review-group', 'manual-placement'}):
            continue
        for value in items:
            if len(value) > 4096 or ('/' in value or '\\' in value or '://' in value):
                return ''
            values.append((key, value))
    if route in ('review', 'manual-placement', 'review-group') and request.GET.get('inbox'):
        from music_manager.native.reviews import inbox_query
        query = inbox_query(request)
        if query:
            if '/' in unquote(query) or '\\' in unquote(query):
                return ''
            values.append(('inbox', request.GET['inbox']))
    # Reuse only canonical parameters reconstructed by the owning view.
    # These are part of the cursor scope for nested catalog workspaces.
    nested = {}
    if route in ('artist', 'metadata-request'):
        nested['back'] = context.get('back')
    elif route == 'album-group':
        nested['group_back'] = context.get('group_back')
    elif route == 'album':
        nested.update(context.get('navigation') or {})
    elif route == 'duplicate':
        filters = context.get('filters') or {}
        nested = {key: filters.get(key) for key in ('back', 'versions_back')}
    elif route == 'job':
        nested['queue_return'] = context.get('queue_return')
    for key, value in nested.items():
        if value and key in request.GET:
            decoded = unquote(unquote(str(value)))
            if '/' in decoded or '\\' in decoded:
                return ''
            values.append((key, value))
    query = urlencode(values)
    return request.path + ('?' + query if query else '')


@register.simple_tag(takes_context=True)
def orientation(context):
    request = context.get('request')
    if not request or not request.user.is_authenticated or not request.resolver_match:
        return None
    route = request.resolver_match.url_name
    if route not in SECTIONS and route not in DETAILS:
        return None
    parent, title = DETAILS.get(route, (route, ''))
    section, label = SECTIONS[parent]
    info = dict(section=section, label=label, title=title, route=route,
                home=reverse(parent), related=[], parent=parent)
    if request.method != 'GET' or route in ('change-password', 'system-bulk-cleanup', 'erase'):
        return info
    info['scope'] = salted_hmac('trackspindle.navigation',
        f'{request.user.pk}:{request.user.is_staff}:{request.session.session_key}').hexdigest()
    info['source'] = return_path(request, route, context)
    info['page'] = getattr(context.get('page'), 'number', None)
    if route in ('review', 'manual-placement', 'review-group') and request.GET.get('inbox'):
        from music_manager.native.reviews import inbox_query
        info['expired'] = not inbox_query(request)
    for other in RELATED[parent]:
        if other == route or (other in ('metadata-requests', 'system', 'database', 'queue-retry-history')
                              and not request.user.is_staff):
            continue
        name = (SECTIONS.get(other) or DETAILS[other])[1]
        info['related'].append((reverse(other), name))
    if route == 'settings':
        info['related'].extend([('#appearance-worker', 'Browser preferences'),
                                ('#naming', 'Directory & file naming'),
                                ('#outputs', 'Metadata & artwork')])
        if context.get('credentials'):
            info['related'].append(('#credentials', 'Provider credentials'))
    if route == 'database':
        info['related'].extend([('?tab=archives', 'Backup archives'),
                                ('?tab=history', 'Backup and restore history'),
                                ('?tab=storage#safety-copies', 'Pre-restore safety copies'),
                                (reverse('settings') + '#setting-BACKUP_INTERVAL_HOURS', 'Backup schedule')])
    return info
