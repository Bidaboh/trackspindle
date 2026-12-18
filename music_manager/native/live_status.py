"""Short authenticated adaptive delta requests; no long-lived connection or transaction."""
import hashlib
import json
import re
from django.http import JsonResponse
from django.core import signing
from urllib.parse import parse_qs, urlsplit
from django.template.loader import render_to_string

def requested(request):
    return request.headers.get('X-Trackloom-Live') == '1'

def response(request, fragments):
    # The client's known revision map is advisory only, never used as query input.
    try:
        known = json.loads(request.headers.get('X-Trackloom-Revisions', '{}'))
        if not isinstance(known, dict): known = {}
    except (ValueError, TypeError):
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
            for url in (context['page'].previous_url,context['page'].next_url):
                params=parse_qs(urlsplit(url).query)
                token=params.pop('cursor',[''])[0]
                links.append([params,signing.loads(token,salt='native-keyset') if token else None])
            normalized=json.dumps(links,sort_keys=True)
        revision = hashlib.sha256(normalized.encode()).hexdigest()[:20]
        revisions[key] = revision
        if known.get(key) != revision: changed[key] = html
    result=JsonResponse({'revisions':revisions,'order':list(revisions),'changed':changed})
    result['Cache-Control']='private, no-store'
    return result
