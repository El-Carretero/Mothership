"""Bounded unequal-pressure AUTO test seeded inside a measured two-flow grid.

No extrapolation is used to choose feedforward. Conditional one-dimensional
maps are provisional local seeds, not independently calibrated pressure maps.
"""
from __future__ import annotations

import argparse
from collections import deque
from dataclasses import asdict, replace
import json
import hashlib
import math
from pathlib import Path
import statistics
import time
import traceback
import uuid

from mfc_pair_hold import PairHold
from mfc_pair_scan import CHANNELS, PairScan, atomic_json, core, utc


class PressureGrid:
    """Complete rectangular grid with bilinear forward and bounded inverse maps."""
    def __init__(self, points):
        self.values = {}
        for point in points:
            q = (float(point['flow1_sccm']), float(point['flow2_sccm']))
            p = tuple(float(point['channels'][str(ch)]['pressure_mbar']) for ch in CHANNELS)
            if not all(math.isfinite(x) and x >= 0 for x in q+p):
                raise ValueError('Grid values must be finite and nonnegative')
            if q in self.values:
                raise ValueError('Duplicate flow pair in grid')
            self.values[q] = p
        self.axes = [sorted({q[i] for q in self.values}) for i in (0, 1)]
        if any(len(axis) < 3 for axis in self.axes):
            raise ValueError('At least three measured levels per MFC are required')
        if any((x, y) not in self.values for x in self.axes[0] for y in self.axes[1]):
            raise ValueError('Incomplete two-flow grid')

    def coefficients(self, i, j):
        x0, x1 = self.axes[0][i:i+2]
        y0, y1 = self.axes[1][j:j+2]
        a = self.values[x0,y0]
        b = tuple(v-a[k] for k,v in enumerate(self.values[x1,y0]))
        c = tuple(v-a[k] for k,v in enumerate(self.values[x0,y1]))
        d = tuple(v-a[k]-b[k]-c[k] for k,v in enumerate(self.values[x1,y1]))
        return a,b,c,d

    @staticmethod
    def evaluate_cell(coefficients, u, v):
        a,b,c,d = coefficients
        return tuple(a[k]+b[k]*u+c[k]*v+d[k]*u*v for k in (0,1))

    def evaluate(self, q1, q2):
        qs = (float(q1), float(q2))
        if not all(math.isfinite(q) and axis[0] <= q <= axis[-1]
                   for q,axis in zip(qs,self.axes)):
            raise ValueError('Flow pair is outside the measured grid; no extrapolation')
        indices = [next(i for i in range(len(axis)-1) if axis[i] <= q <= axis[i+1])
                   for q,axis in zip(qs,self.axes)]
        i,j = indices
        u = (q1-self.axes[0][i])/(self.axes[0][i+1]-self.axes[0][i])
        v = (q2-self.axes[1][j])/(self.axes[1][j+1]-self.axes[1][j])
        return self.evaluate_cell(self.coefficients(i,j),u,v)

    def inverse(self, targets):
        targets = tuple(map(float,targets))
        if len(targets) != 2 or not all(math.isfinite(p) and p >= 0 for p in targets):
            raise ValueError('Two finite nonnegative targets required')
        candidates = []
        for i in range(len(self.axes[0])-1):
            for j in range(len(self.axes[1])-1):
                cf = self.coefficients(i,j)
                a,b,c,d = cf
                dets = [(b[0]+d[0]*v)*(c[1]+d[1]*u)-(c[0]+d[0]*u)*(b[1]+d[1]*v)
                        for u,v in ((0,0),(0,1),(1,0),(1,1))]
                if min(abs(x) for x in dets) < 1e-9 or min(dets)*max(dets) <= 0:
                    continue  # Singular/folded cells cannot establish unique reachability.
                corners = [self.evaluate_cell(cf,u,v) for u,v in ((0,0),(0,1),(1,0),(1,1))]
                if any(not min(p[k] for p in corners)-1e-8 <= targets[k] <= max(p[k] for p in corners)+1e-8
                       for k in (0,1)):
                    continue
                for u,v in ((.5,.5),(.2,.2),(.2,.8),(.8,.2),(.8,.8)):
                    for _ in range(35):
                        current = self.evaluate_cell(cf,u,v)
                        e0,e1 = current[0]-targets[0],current[1]-targets[1]
                        if max(abs(e0),abs(e1)) < 1e-7:
                            break
                        du0,du1 = b[0]+d[0]*v,b[1]+d[1]*v
                        dv0,dv1 = c[0]+d[0]*u,c[1]+d[1]*u
                        det = du0*dv1-dv0*du1
                        if abs(det) < 1e-12:
                            break
                        su,sv = (e0*dv1-dv0*e1)/det,(du0*e1-e0*du1)/det
                        scale = min(1., .5/max(abs(su),abs(sv),1e-12))
                        u,v = u-scale*su,v-scale*sv
                        if not all(math.isfinite(t) and -2 <= t <= 3 for t in (u,v)):
                            break
                    if not (-1e-8 <= u <= 1+1e-8 and -1e-8 <= v <= 1+1e-8):
                        continue
                    u,v = max(0.,min(1.,u)),max(0.,min(1.,v))
                    residual = max(abs(x-y) for x,y in zip(self.evaluate_cell(cf,u,v),targets))
                    if residual >= .1:
                        continue
                    q = (self.axes[0][i]+u*(self.axes[0][i+1]-self.axes[0][i]),
                         self.axes[1][j]+v*(self.axes[1][j+1]-self.axes[1][j]))
                    if not any(max(abs(x-y) for x,y in zip(q,r['flows_sccm'])) < 1e-5 for r in candidates):
                        candidates.append(dict(flows_sccm=q,cell=[i,j],uv=[u,v],residual_mbar=residual))
        if not candidates:
            raise ValueError('Target pair is outside the invertible measured pressure cells; no extrapolation')
        if len(candidates) != 1:
            raise ValueError('Ambiguous target pair: multiple measured flow solutions')
        return candidates[0]


class UnequalPressureHold(PairHold):
    def __init__(self, configs, output, grid_points, *, targets=(400.,550.), demo=False,
                 max_duration=600., baseline_seconds=3., seed_timeout=60., settle_timeout=180.,
                 window_seconds=5., stable_seconds=5., hold_seconds=60.,
                 error_tolerance=1.5, std_limit=.6, slope_limit=.3, observer=None):
        targets = tuple(map(float,targets))
        nums = targets+(max_duration,seed_timeout,settle_timeout,window_seconds,stable_seconds,
                        hold_seconds,error_tolerance,std_limit,slope_limit)
        if len(targets) != 2 or any(not math.isfinite(x) or x <= 0 for x in nums):
            raise ValueError('Positive finite parameters and two targets required')
        if max_duration>600 or seed_timeout>60 or settle_timeout>180 or hold_seconds>60 or window_seconds<1:
            raise ValueError('Bounded limits: overall600, seed60, settle180, hold60; window>=1 seconds')
        self.model = PressureGrid(grid_points)
        inverse = self.model.inverse(targets)
        self.feedforward = dict(zip(CHANNELS,inverse['flows_sccm']))
        self.targets = dict(zip(CHANNELS,targets))
        self.target = None
        tag = f'provisional conditional grid hold:{Path(output).name}:{uuid.uuid4().hex}'
        capped = []
        for c in configs:
            trim = min(c.trim_limit,50.)
            if c.index in CHANNELS:
                axis = self.model.axes[c.index-1]
                q = self.feedforward[c.index]
                if axis[-1] > min(c.flow_max,1500.):
                    raise ValueError('Source grid exceeds the permitted flow range')
                trim = min(trim,max(0.,q-axis[0]),max(0.,axis[-1]-q))
                if not c.pressure_min <= self.targets[c.index] < min(c.high_pressure_limit,900.):
                    raise ValueError('Target reaches or exceeds the pressure trip')
            capped.append(replace(c,flow_max=min(c.flow_max,1500.),scan_max_flow=min(c.scan_max_flow,1500.),
                          high_pressure_limit=min(c.high_pressure_limit,900.),scan_max_pressure=min(c.scan_max_pressure,900.),
                          trim_limit=trim,setup_tag=tag).validate())
        PairScan.__init__(self,capped,output,[0.],demo=demo,max_duration=max_duration,
                          baseline_seconds=baseline_seconds,observer=observer)
        self.seed_timeout,self.settle_timeout = seed_timeout,settle_timeout
        self.window,self.stable_seconds,self.hold_seconds = window_seconds,stable_seconds,hold_seconds
        self.error_tolerance,self.std_limit,self.slope_limit = error_tolerance,std_limit,slope_limit
        self.maps = {}
        for cfg in self.configs[:2]:
            ch = cfg.index
            conditional = []
            for q in self.model.axes[ch-1]:
                qs = [self.feedforward[1],self.feedforward[2]]; qs[ch-1] = q
                conditional.append(dict(flow=q,pressure_mbar=self.model.evaluate(*qs)[ch-1],stable=True))
            self.maps[ch] = core.EquilibriumMap.build(conditional,cfg,demo,'provisional_conditional_grid_seed')
            if abs(self.maps[ch].interpolate(self.targets[ch])[0]-self.feedforward[ch])>.01:
                raise ValueError('Conditional map and bounded inverse disagree')
        self.histories = {ch:deque(maxlen=20000) for ch in CHANNELS}
        self.last_seq = {ch:None for ch in CHANNELS}
        self.hold_values = {ch:[] for ch in CHANNELS}
        self.last_observed = None; self.observations_file = None; self.next_flush = 0.
        self.report.update(mode='unequal_pressure_AUTO_hold',target_mbar=None,targets_mbar=self.targets,
            calibrated_map_claim=False,map_scope='Conditional seed P1(Q1,Q2_seed),P2(Q1_seed,Q2); no independent calibration',
            map_source='provisional_conditional_grid_seed',feedforward_sccm=self.feedforward,inverse_solution=inverse,
            seed_timeout_seconds=seed_timeout,settle_timeout_seconds=settle_timeout,
            stability_window_seconds=window_seconds,stable_required_seconds=stable_seconds,
            hold_requested_seconds=hold_seconds,hold_start_mono=None,hold_end_mono=None,hold_completed=False,
            hold_metrics={},trim_saturation_seconds={str(ch):0. for ch in CHANNELS},
            acceptance=dict(error_mbar=error_tolerance,settle_std_mbar=std_limit,settle_slope_mbar_s=slope_limit,
                scope='Fixed hold: all unique latest CPT observations within target tolerance, fresh continuous measurements and flow tracking; rolling SD/slope reported only'),
            grid_points=grid_points)

    def apply_targets(self,mode,phase,manual,*,active=True):
        futures=[]; rows=[]
        for ch in CHANNELS:
            payload=dict(mode=mode,target=self.targets[ch],manual=manual[ch])
            rows.append(dict(channel=ch,action='apply',payload=payload,submitted_mono=time.monotonic(),submitted_utc=utc()))
            futures.append(self.engine.request('apply',ch,**payload))
        self.report['requests'].extend(rows)
        self.engine.event('INFO',None,'Unequal target request',dict(phase=phase,requests=rows))
        self.wait_requests(futures,phase,active=active)

    def observe(self,phase):
        self.guard(active=True)
        now=time.monotonic(); views=self.views()
        row=dict(mono=now,utc=utc(),phase=phase,channels={})
        elapsed=0. if self.last_observed is None else now-self.last_observed
        self.last_observed=now
        for cfg in self.configs[:2]:
            ch=cfg.index; p=self.engine.channels[ch].latest.read(); stamp=time.monotonic(); v=views[str(ch)]
            if p is None or not 0<=stamp-p.mono<=cfg.stale_seconds or v.get('flow_actual') is None:
                raise core.ControlError(f'CH{ch}: fresh pressure and flow required')
            unique=p.seq!=self.last_seq[ch]
            if unique:
                self.last_seq[ch]=p.seq; self.histories[ch].append((p.mono,p.value))
            trim=v.get('trim',0.) or 0.
            if v.get('mode')=='AUTO' and cfg.trim_limit>0 and abs(trim)>=cfg.trim_limit-.05:
                self.report['trim_saturation_seconds'][str(ch)]+=elapsed
            value=dict(pressure_mono=p.mono,pressure_seq=p.seq,pressure_mbar=p.value,target_mbar=self.targets[ch],
                error_mbar=p.value-self.targets[ch],pressure_age=stamp-p.mono,flow_age=v.get('flow_age'),
                flow_actual=v['flow_actual'],flow_acknowledged=v.get('flow_acknowledged'),mode=v.get('mode'),
                trim=trim,auto_state=v.get('auto_state'),rolling_stats=core.window_stats(self.histories[ch],stamp,self.window))
            row['channels'][str(ch)]=value
            if phase=='hold' and unique and p.mono>=self.report['hold_start_mono']:
                self.hold_values[ch].append(dict(value))
        self.observations_file.write(json.dumps(row)+'\n')
        if now>=self.next_flush:
            self.observations_file.flush(); self.next_flush=now+1
        self.progress(phase,targets_mbar=self.targets)
        return row

    def seed_settle(self):
        self.apply_targets('MANUAL','seed_apply',self.feedforward)
        deadline=time.monotonic()+self.seed_timeout
        entered=stable=None; self.clear_history()
        while time.monotonic()<deadline:
            row=self.observe('seed_settling'); now=row['mono']
            if not self.tracking(row,self.feedforward):
                entered=stable=None; self.clear_history()
            elif entered is None:
                entered=now; self.clear_history()
            good=entered is not None and now-entered>=self.window
            for cfg in self.configs[:2]:
                s=row['channels'][str(cfg.index)]['rolling_stats']
                good=good and s is not None and s['duration']>=.9*self.window and s['std']<=cfg.scan_std and \
                     abs(s['slope'])<=cfg.scan_slope and abs(s['mean_delta'])<=cfg.scan_mean_delta
            stable=(now if stable is None else stable) if good else None
            if stable is not None and now-stable>=min(3.,self.stable_seconds):
                self.report['seed_settled']=row; self.progress('seed_settled',force=True); return
            time.sleep(.05)
        raise core.ControlError('Conditional seed did not settle within the bounded deadline')

    def auto_settle(self):
        started=time.monotonic()
        self.apply_targets('AUTO','switch_AUTO',{ch:0. for ch in CHANNELS})
        while not all(v.get('mode')=='AUTO' for v in self.views().values()):
            self.guard(active=True)
            if time.monotonic()-started>10: raise core.ControlError('AUTO mode publication timeout')
            time.sleep(.05)
        self.report['auto_started_mono']=time.monotonic(); self.clear_history(); stable=None
        while time.monotonic()-started<self.settle_timeout:
            row=self.observe('auto_settling'); now=row['mono']; good=self.tracking(row)
            for ch in CHANNELS:
                s=row['channels'][str(ch)]['rolling_stats']
                recent=[p for t,p in self.histories[ch] if t>=now-self.window]
                good=good and s is not None and s['duration']>=.9*self.window and s['std']<=self.std_limit and \
                     abs(s['slope'])<=self.slope_limit and all(abs(p-self.targets[ch])<=self.error_tolerance for p in recent)
            stable=(now if stable is None else stable) if good else None
            if stable is not None and now-stable>=self.stable_seconds:
                self.report['auto_settled']=row; self.report['auto_stable_since_mono']=stable
                self.progress('auto_settled',force=True); return
            time.sleep(.05)
        raise core.ControlError('Unequal AUTO targets did not settle; limits unchanged')

    def hold_metrics(self):
        passed=self.report['hold_completed']
        for cfg in self.configs[:2]:
            ch=cfg.index; rows=self.hold_values[ch]; values=[r['pressure_mbar'] for r in rows]
            if len(rows)<2:
                self.report['hold_metrics'][str(ch)]=dict(n=len(rows),passed=False); passed=False; continue
            errors=[p-self.targets[ch] for p in values]
            rolling=[r['rolling_stats'] for r in rows if r['rolling_stats']]
            first=rows[0]['pressure_mono']-self.report['hold_start_mono']
            last=self.report['hold_end_mono']-rows[-1]['pressure_mono']
            gap=max(b['pressure_mono']-a['pressure_mono'] for a,b in zip(rows,rows[1:]))
            m=dict(n=len(rows),target_mbar=self.targets[ch],mean_mbar=statistics.mean(values),std_mbar=statistics.stdev(values),
                min_mbar=min(values),max_mbar=max(values),max_abs_error_mbar=max(map(abs,errors)),
                outside_tolerance_count=sum(abs(e)>self.error_tolerance for e in errors),bias_mbar=statistics.mean(errors),
                worst_rolling_std_mbar=max((s['std'] for s in rolling),default=None),
                worst_rolling_abs_slope_mbar_s=max((abs(s['slope']) for s in rolling),default=None),
                missing_rolling_window_count=len(rows)-len(rolling),first_sample_gap_seconds=first,last_sample_gap_seconds=last,
                largest_sample_gap_seconds=gap,max_abs_trim_sccm=max(abs(r['trim']) for r in rows),pressure_latest_only=True,
                flow_tracking_violation_count=sum(r['flow_acknowledged'] is None or
                    abs(r['flow_actual']-r['flow_acknowledged'])>cfg.flow_tolerance for r in rows))
            m['passed']=len(rows)>=5 and 0<=first<=cfg.stale_seconds and 0<=last<=cfg.stale_seconds and \
                gap<=cfg.stale_seconds and m['outside_tolerance_count']==0 and m['flow_tracking_violation_count']==0
            self.report['hold_metrics'][str(ch)]=m; passed=passed and m['passed']
        self.report['hold_passed']=bool(passed)

    def run(self):
        self.output.mkdir(parents=True,exist_ok=False); self.started=time.monotonic()
        try:
            if not self.demo: self.lock=core.InstanceLock(core.user_data_dir()/'laboratory.lock')
            core.save_configs(self.output/'settings.json',self.configs)
            repo=core.MapRepository(self.output)
            self.report['provisional_map_files']={str(ch):str(repo.save(self.maps[ch],self.configs[ch-1],
                dict(status='provisional_conditional_seed_only',independently_validated=False,
                     source_grid=True,conditioned_other_flow_sccm=self.feedforward[3-ch]))) for ch in CHANNELS}
            self.observations_file=(self.output/'observations.jsonl').open('w',encoding='utf-8')
            self.engine=core.Engine(self.configs,self.output,demo=self.demo)
            self.report['session_directory']=str(self.engine.store.directory)
            self.paired_request('connect','connecting'); self.wait_state('IDLE','connecting',timeout=30); self.baseline()
            self.apply_targets('MANUAL','prepare_zero',{ch:0. for ch in CHANNELS},active=False)
            self.paired_request('start','starting'); self.wait_state('RUNNING','starting',timeout=15)
            self.seed_settle(); self.auto_settle(); self.hold()
            self.report['status']='completed' if self.report['hold_passed'] else 'failed_hold'
        except BaseException as exc:
            self.report['status']='aborted'; self.report['errors'].append(f'{type(exc).__name__}: {exc}')
            self.report['traceback']=traceback.format_exc()
        finally:
            self.finish()
            if self.report['stop_errors']: self.report['status']='stop_unconfirmed'
            self.report['finished_utc']=utc(); self.report['elapsed_s']=time.monotonic()-self.started
            try:
                if self.observations_file: self.observations_file.close()
                atomic_json(self.output/'summary.json',self.report)
                atomic_json(self.output/'progress.json',dict(status=self.report['status'],targets_mbar=self.targets,
                    hold_completed=self.report['hold_completed'],hold_passed=self.report.get('hold_passed',False),
                    errors=self.report['errors'],stop_errors=self.report['stop_errors'],final_channels=self.report.get('final_channels',{})))
            finally:
                if self.lock and (self.engine is None or self.engine.closed.is_set()): self.lock.close()
        print(json.dumps(dict(status=self.report['status'],output=str(self.output),hold_passed=self.report.get('hold_passed',False),
                             errors=self.report['errors'],stop_errors=self.report['stop_errors'])),flush=True)
        return self.report


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config',type=Path,required=True)
    parser.add_argument('--grid-points',type=Path,required=True)
    parser.add_argument('--output',type=Path,required=True)
    parser.add_argument('--targets',required=True,help='P1,P2 in mbar')
    parser.add_argument('--demo',action='store_true')
    args=parser.parse_args()
    if args.config.resolve().parent != args.grid_points.resolve().parent:
        raise ValueError('Use settings.json and grid_points.json from the same completed grid run')
    source=json.loads((args.grid_points.parent/'summary.json').read_text(encoding='utf-8-sig'))
    points=json.loads(args.grid_points.read_text(encoding='utf-8-sig'))
    configs=core.load_configs(args.config)
    if source.get('status')!='completed' or source.get('demo') is not args.demo or source.get('points')!=points:
        raise ValueError('Source grid must be complete and match its accepted points and hardware/demo mode')
    recorded=[core.ChannelConfig(**c).validate() for c in source['settings']]
    if [c.signature(args.demo) for c in configs] != [c.signature(args.demo) for c in recorded]:
        raise ValueError('Source grid identities/units/configuration do not match settings')
    if [asdict(c) for c in configs] != [asdict(c) for c in recorded]:
        raise ValueError('Source grid settings, including guards and controller tuning, were changed')
    if any(c.flow_unit.upper()!='SCCM' for c in configs[:2]):
        raise ValueError('This test requires SCCM flow units')
    run=UnequalPressureHold(configs,args.output,points,
        targets=tuple(map(float,args.targets.split(','))),demo=args.demo)
    run.report['source_grid_run']=str(args.grid_points.resolve().parent)
    run.report['source_grid_sha256']=hashlib.sha256(args.grid_points.read_bytes()).hexdigest()
    result=run.run()
    return 0 if result['status']=='completed' else 1


if __name__=='__main__':
    raise SystemExit(main())
