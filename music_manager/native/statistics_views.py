"""All descriptive library statistics read the paced snapshot, never live full scans."""
from django.contrib.auth.decorators import login_required
from django.shortcuts import render
from django.utils.dateparse import parse_datetime
from .models import Statistics, ProviderLimit
from .providers import NAMES
from .configuration import effective

TABS = [('library','Library'),('quality','Quality & availability'),('processing','Processing & reviews'),
        ('publication','Publication'),('storage','Storage & resources'),('providers','Providers')]

def bars(rows, label, count='count'):
    maximum=max((row.get(count,0) for row in rows),default=0)
    return [{'label':row[label],'count':row.get(count,0),'width':round(100*row.get(count,0)/maximum,2) if maximum else 0} for row in rows]

@login_required
def index(request):
    readings=Statistics.objects.in_bulk(['library','library_health','library_last_error','worker_storage'])
    snapshot=readings.get('library')
    data=snapshot.data if snapshot else {}
    tab=request.GET.get('tab','library')
    if tab not in dict(TABS):tab='library'
    graphs=[]
    if tab=='library':
        graphs=[('Present location records','Includes separate paths and roles, not unique tracks or currently verified bytes.',bars(data.get('locations',[]),'role'))]
    elif tab=='quality':
        graphs=[('Recorded asset scan evidence','Denominator: all observed audio assets, including historical and derivative assets; not track completion or proof of source authenticity.',bars(data.get('quality',[]),'label')),
                ('Present locations by role','Location counts are not distinct placements; recorded presence is not live byte verification.',bars(data.get('locations',[]),'role'))]
    elif tab=='processing':
        graphs=[('Job states','All recorded jobs, including historical attempts represented by their current job state.',bars(data.get('jobs',[]),'state')),
                ('Review states','All recorded review cases including resolved history.',bars(data.get('reviews',[]),'state')),
                ('Latest job finish date (UTC)','Last recorded finish per job over 14 UTC dates, not all attempts or a throughput measurement. Today is partial.',bars(data.get('finish_days',[]),'label'))]
    elif tab=='publication':
        rows=[{**v,'label':v['profile_id']+' · '+v['state']} for v in data.get('publications',[])]
        graphs=[('Edition-profile records','Each edition/profile state is one record; an edition can have multiple profiles.',bars(rows,'label'))]
    elif tab=='providers':
        graphs=[('Cached responses','Recorded cache entries, including expired entries awaiting cleanup.',bars(data.get('cache',[]),'provider'))]
    providers=[]
    if tab=='providers' and request.user.is_staff:
        limits=ProviderLimit.objects.in_bulk()
        providers=[{'name':name,'requests':limits[key].health.get('requests',0) if key in limits else None} for key,name in NAMES.items()]
    config=effective()
    return render(request,'native/statistics.html',{'section':'statistics','tab':tab,'tabs':TABS,'stats':data,
        'snapshot':snapshot,'health':readings.get('library_health'),'error':readings.get('library_last_error'),
        'worker_storage':readings.get('worker_storage') if request.user.is_staff else None,'graphs':graphs,
        'providers':providers,'staff':request.user.is_staff,'refresh_interval':config['STATISTICS_REFRESH_SECONDS'],
        'cache_time':parse_datetime(data.get('cache_counted_at') or '')})
