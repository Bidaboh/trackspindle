"""Short authenticated adaptive delta requests; no long-lived connection or transaction."""
import hashlib
import json
import re
from base64 import urlsafe_b64encode
from django.http import JsonResponse
from django.core import signing
from urllib.parse import parse_qs, urlsplit
from django.template.loader import render_to_string

def requested(request):
    return request.headers.get('X-Trackloom-Live') == '1'


def _digest(data):
    # 80 bits, as for the regular per-fragment advisory revision.
    return urlsafe_b64encode(hashlib.sha256(data).digest()[:10]).decode('ascii').rstrip('=')


def _compact(revisions, previous, changed):
    """At most 280 fixed-width groups plus a digest of ordered membership.

    A normal 200-row page still has individual row revisions. Additional
    pinned workers can increase the span, never the request header limit.
    """
    keys = list(revisions)
    prefix = 'g1.' + _digest(json.dumps(keys, separators=(',', ':')).encode()) + '.'
    span = (len(keys) + 279) // 280
    groups = []
    for start in range(0, len(keys), span):
        batch = keys[start:start+span]
        groups.append(_digest(''.join(revisions[key] for key in batch).encode('ascii')))
    current = prefix + ''.join(groups)
    # Only compare groups when identity, order and format all match.
    if previous.startswith(prefix) and len(previous) == len(current):
        for index, digest in enumerate(groups):
            offset = len(prefix) + index * len(digest)
            if previous[offset:offset+len(digest)] == digest:
                for key in keys[index*span:(index+1)*span]:
                    changed.pop(key, None)
    return current


def response(request, fragments, *, navigation=None):
    # The client's known revision map is advisory only, never used as query input.
    raw = request.headers.get('X-Trackloom-Revisions', '')
    if len(raw) > 4096 or not raw.isascii():
        raw = ''
    try:
        known = json.loads(raw) if raw.startswith('{') else {}
        if not isinstance(known, dict): known = {}
    except (ValueError, TypeError, RecursionError):
        known = {}
    changed = {}
    revisions = {}
    for key, template, context, wrapper in fragments:
        html = render_to_string(template, context, request=request) if template else context
        if wrapper: html = wrapper.format(html)
        # Django's masked CSRF token varies per render; don't replace a stable form for that alone.
        normalized = re.sub(r'name="csrfmiddlewaretoken" value="[^"]+"', 'name="csrfmiddlewaretoken"', html)
        if key=='pager':
            links=[]
            urls=[context['page'].previous_url,context['page'].next_url]
            if context.get('numbered_pager'):
                urls += [item['url'] for item in context['nearby']]
            for url in urls:
                params=parse_qs(urlsplit(url).query)
                token=params.pop('cursor',[''])[0]
                links.append([params,signing.loads(token,salt='native-keyset') if token else None])
            normalized=json.dumps(links,sort_keys=True)
            if context.get('numbered_pager'):
                # Include count and page indicators while ignoring timestamped
                # signatures in otherwise unchanged numerical links.
                indicators = {'number':context['page'].number, 'count':context['sample'],
                              'nearby':[item['number'] for item in context['nearby']],
                              'visible':len(context['page'])}
                if 'recovery_groups' in context:
                    indicators['groups'] = [(group['label'],group['count'],str(group['first']))
                                            for group in context['recovery_groups']]
                    indicators['pinned'] = len(context['running'])
                normalized += json.dumps(indicators,default=str,sort_keys=True)
        revision = hashlib.sha256(normalized.encode()).hexdigest()[:20]
        revisions[key] = revision
        if known.get(key) != revision: changed[key] = html
    payload = {'revisions':revisions,'order':list(revisions),'changed':changed}
    if revisions and (raw.startswith('g1.') or len(json.dumps(revisions,separators=(',',':'))) > 4096):
        payload['compact'] = _compact(revisions, raw, changed)
    if navigation is not None:
        payload['navigation'] = navigation
    result = JsonResponse(payload)
    result['Cache-Control']='private, no-store'
    return result
