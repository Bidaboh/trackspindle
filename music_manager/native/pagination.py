"""Signed keyset navigation for large tables; no COUNT or deep OFFSET."""
from django.core import signing
from django.db.models import F, Q
from urllib.parse import urlencode

class Page:
    cursor_mode=True
    def __init__(self,rows,previous,next_url):
        self.object_list=rows
        self.previous_url=previous
        self.next_url=next_url
    def __iter__(self):return iter(self.object_list)
    def __len__(self):return len(self.object_list)

def page(qs,request,order,size=50,param='cursor',nullable=(), *, numbered=False, query_params=None, nulls_last=()):
    params=(request.GET if query_params is None else query_params).copy()
    token=params.pop(param,[''])[-1]
    params.pop('page',None)
    if numbered:
        params.pop('recount',None)
    scope=request.path+'#'+param+'?'+urlencode(sorted((k,v) for k,values in params.lists() if not k.endswith('cursor') for v in values))
    fields=[name.lstrip('-') for name in order]
    reverse=False
    valid=False
    number, skip = 1, 0
    if token:
        try:
            payload=signing.loads(token,salt='native-keyset')
            if payload['scope']==scope and payload['order']==list(order) and len(payload['values'])==len(fields):
                reverse=payload['previous']
                if numbered:
                    number, skip = payload.get('number', 1), payload.get('skip', 0)
                    if type(number) is not int or number < 1 or type(skip) is not int or skip not in (0, 1):
                        raise ValueError('Invalid numbered cursor')
                values=payload['values']
                predicate=Q()
                for i,field in enumerate(fields):
                    prefix=Q(**dict(zip(fields[:i],values[:i])))
                    # Explicit NULLS LAST applies in the forward display order.
                    # Reverse browsing must reverse null placement, too.
                    descending=order[i].startswith('-') != reverse
                    nulls_after = not reverse if field in nulls_last else not descending
                    value=values[i]
                    if value is None:
                        if field not in nullable:raise ValueError('Unexpected null cursor value')
                        if not nulls_after:
                            predicate|=prefix & Q(**{field+'__isnull':False})
                    else:
                        lookup='lt' if descending else 'gt'
                        comparison=Q(**{field+'__'+lookup:value})
                        if field in nullable and nulls_after:
                            comparison|=Q(**{field+'__isnull':True})
                        predicate|=prefix & comparison
                # If no values follow a cursor (e.g. an only nullable final
                # ordering key), return no rows rather than an empty Q filter.
                qs=qs.filter(predicate) if predicate else qs.none()
                valid=True
        except (signing.BadSignature,KeyError,TypeError,ValueError):
            reverse, valid, number, skip = False, False, 1, 0
    sort=[]
    for name in order:
        field=name.lstrip('-')
        descending=name.startswith('-') != reverse
        if field in nulls_last:
            placement={'nulls_first': True} if reverse else {'nulls_last': True}
            sort.append(F(field).desc(**placement) if descending else F(field).asc(**placement))
        else:
            sort.append(('-' if descending else '') + field)
    # A numbered jump may skip exactly one adjacent page after a signed
    # anchor. Never accept an arbitrary OFFSET from the client.
    offset = skip * size
    rows=list(qs.order_by(*sort)[offset:offset+size+1])
    more=len(rows)>size
    rows=rows[:size]
    if reverse:rows.reverse()
    def link(row,previous,jump=1):
        if row is None:return ''
        values=[row[field] if isinstance(row,dict) else getattr(row,field) for field in fields]
        values=[str(value) if value is not None else None for value in values]
        payload={'scope':scope,'order':list(order),'values':values,'previous':previous}
        if numbered:
            payload.update(number=number-jump if previous else number+jump, skip=jump-1)
        value=signing.dumps(payload,salt='native-keyset',compress=True)
        query=params.copy();query[param]=value
        return '?'+query.urlencode()
    result=Page(rows,link(rows[0],True) if rows and (more if reverse else valid) and (not numbered or number>1) else '',
        link(rows[-1],False) if rows and (valid if reverse else more) else '')
    if numbered:
        result.number=number
        result.first_url='?'+params.urlencode()
        result.nearby=[]
        if result.previous_url:
            if number>2:result.nearby.append((number-2,link(rows[0],True,2)))
            result.nearby.append((number-1,result.previous_url))
        result.nearby.append((number,''))
        if result.next_url:
            result.nearby.append((number+1,result.next_url))
            result.nearby.append((number+2,link(rows[-1],False,2)))
    return result
