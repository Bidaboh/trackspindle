"""Signed keyset navigation for large tables; no COUNT or deep OFFSET."""
from django.core import signing
from django.db.models import Q
from urllib.parse import urlencode

class Page:
    cursor_mode=True
    def __init__(self,rows,previous,next_url):
        self.object_list=rows
        self.previous_url=previous
        self.next_url=next_url
    def __iter__(self):return iter(self.object_list)
    def __len__(self):return len(self.object_list)

def page(qs,request,order,size=50,param='cursor',nullable=()):
    params=request.GET.copy()
    token=params.pop(param,[''])[-1]
    params.pop('page',None)
    scope=request.path+'#'+param+'?'+urlencode(sorted((k,v) for k,values in params.lists() if not k.endswith('cursor') for v in values))
    fields=[name.lstrip('-') for name in order]
    reverse=False
    valid=False
    if token:
        try:
            payload=signing.loads(token,salt='native-keyset')
            if payload['scope']==scope and payload['order']==list(order) and len(payload['values'])==len(fields):
                reverse=payload['previous']
                values=payload['values']
                predicate=Q()
                for i,field in enumerate(fields):
                    prefix=Q(**dict(zip(fields[:i],values[:i])))
                    # PostgreSQL defaults: DESC NULLS FIRST, ASC NULLS LAST.
                    # Reversing the order also reverses null placement.
                    descending=order[i].startswith('-') != reverse
                    value=values[i]
                    if value is None:
                        if field not in nullable:raise ValueError('Unexpected null cursor value')
                        if descending:
                            predicate|=prefix & Q(**{field+'__isnull':False})
                    else:
                        lookup='lt' if descending else 'gt'
                        comparison=Q(**{field+'__'+lookup:value})
                        if field in nullable and not descending:
                            comparison|=Q(**{field+'__isnull':True})
                        predicate|=prefix & comparison
                # If no values follow a cursor (e.g. an only nullable final
                # ordering key), return no rows rather than an empty Q filter.
                qs=qs.filter(predicate) if predicate else qs.none()
                valid=True
        except (signing.BadSignature,KeyError,TypeError,ValueError):
            pass
    sort=[('-'+name if not name.startswith('-') else name[1:]) for name in order] if reverse else order
    rows=list(qs.order_by(*sort)[:size+1])
    more=len(rows)>size
    rows=rows[:size]
    if reverse:rows.reverse()
    def link(row,previous):
        if row is None:return ''
        values=[row[field] if isinstance(row,dict) else getattr(row,field) for field in fields]
        values=[str(value) if value is not None else None for value in values]
        value=signing.dumps({'scope':scope,'order':list(order),'values':values,'previous':previous},salt='native-keyset',compress=True)
        query=params.copy();query[param]=value
        return '?'+query.urlencode()
    return Page(rows,link(rows[0],True) if rows and (more if reverse else valid) else '',
        link(rows[-1],False) if rows and (valid if reverse else more) else '')
