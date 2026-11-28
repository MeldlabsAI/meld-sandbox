#!/usr/bin/env python3
"""Measure create, ready and first-command latency against a runner API."""
import argparse, json, statistics, time, urllib.request

p=argparse.ArgumentParser();p.add_argument('--url',required=True);p.add_argument('-n',type=int,default=20);p.add_argument('--backend');p.add_argument('--disk',type=float,default=2);a=p.parse_args()
headers={'Authorization':'Bearer dev-runner-token','Content-Type':'application/json'}
def call(method,path,data=None):
 req=urllib.request.Request(a.url+path,method=method,headers=headers,data=json.dumps(data).encode() if data is not None else None)
 with urllib.request.urlopen(req,timeout=60) as r:return json.load(r)
def pct(v,p):return sorted(v)[min(len(v)-1,round((len(v)-1)*p))]
values={'create':[],'ready':[],'first_command':[],'total':[]}
for i in range(a.n):
 sid=f'bench_{int(time.time()*1e6)}_{i}';spec={'cpu':1,'memory':0.25,'disk':a.disk,'network_block_all':True}
 if a.backend:spec['backend']=a.backend
 total=time.perf_counter();t=time.perf_counter();call('PUT',f'/sandboxes/{sid}',spec);values['create'].append((time.perf_counter()-t)*1000)
 t=time.perf_counter();call('POST',f'/sandboxes/{sid}/actions/start');values['ready'].append((time.perf_counter()-t)*1000)
 t=time.perf_counter();r=call('POST',f'/sandboxes/{sid}/toolbox/process/execute',{'command':'true','timeout':5});values['first_command'].append((time.perf_counter()-t)*1000);assert r['exit_code']==0
 values['total'].append((time.perf_counter()-total)*1000);call('DELETE',f'/sandboxes/{sid}')
for k,v in values.items():print(f'{k:14} mean={statistics.mean(v):8.2f}ms p50={statistics.median(v):8.2f}ms p95={pct(v,.95):8.2f}ms min={min(v):8.2f}ms max={max(v):8.2f}ms')
