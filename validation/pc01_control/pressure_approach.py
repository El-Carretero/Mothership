"""Finite CPT-feedback trial through the production MANUAL engine, without a calibration map."""
from collections import deque
from dataclasses import replace
import math
import sqlite3
import statistics
import time

from mfc_pair_grid import PairGrid
from mfc_pair_scan import CHANNELS, core, atomic_json


class PressureApproach(PairGrid):
    def __init__(self, configs, output, *, targets=(200.,500.), initial=(150.,550.),
                 demo=False, hold_seconds=60., max_duration=1200., baseline_seconds=3.,
                 observer=None, gain=1.5, steps=(100.,200.), max_steps=25):
        if len(targets)!=2 or len(initial)!=2 or len(steps)!=2:
            raise ValueError('Exactly two channels required')
        if any(not math.isfinite(x) or x<=0 for x in (*targets,*steps,gain,hold_seconds)):
            raise ValueError('Positive finite trial parameters required')
        if not 1<=max_steps<=25 or not 0<hold_seconds<=60 or not 0<gain<=1.5:
            raise ValueError('Bounded trial parameters exceeded')
        configs=[replace(c,flow_max=min(c.flow_max,1500.),scan_max_flow=min(c.scan_max_flow,1500.)) for c in configs]
        # Reuse tested connection, tracking, common stability and verified-stop logic.
        super().__init__(configs,output,axis=(0.,1.),demo=demo,max_duration=max_duration,
                         baseline_seconds=baseline_seconds,observer=observer)
        for i,c in enumerate(self.configs[:2]):
            if not c.pressure_min<targets[i]<min(c.high_pressure_limit,c.scan_max_pressure):
                raise ValueError('Target outside the configured pressure protection limits')
            if not 0<=initial[i]<=min(c.flow_max,c.scan_max_flow):
                raise ValueError('Initial flow outside the configured range')
        self.targets=tuple(targets); self.pairs=[tuple(initial)]; self.grid=[0]
        self.gain=gain; self.steps=tuple(steps); self.max_steps=max_steps
        self.hold_seconds=hold_seconds
        self.report.update(mode='bounded_CPT_feedback_manual_steps',targets_mbar=targets,
            flow_limit_sccm=[c.flow_max for c in self.configs[:2]],gain_sccm_per_mbar=gain,
            maximum_flow_step_sccm=steps,hold_requested_seconds=hold_seconds,
            hold_passed=False,hold_start_mono=None,hold_end_mono=None,
            calibrated_map_claim=False,map_scope='No AUTO map used or generated',
            pressure_tolerance_mbar=1.5,approach_band_mbar=.5)
        self.report.pop('grid_axis_sccm',None); self.report.pop('grid_pairs_sccm',None)

    def plateau(self, unused):
        for iteration in range(self.max_steps):
            pair=self.pairs[-1]
            super().plateau(len(self.pairs)-1)
            point=self.report['points'][-1]
            measured=tuple(point['channels'][str(ch)]['pressure_mbar'] for ch in CHANNELS)
            errors=tuple(t-p for t,p in zip(self.targets,measured))
            if all(abs(e)<=.5 for e in errors):
                if self.hold(): return
                # If drift spoiled a hold, measure another stable window before changing flow.
                self.pairs.append(pair)
                continue
            next_pair=[]
            for i,(q,e,c) in enumerate(zip(pair,errors,self.configs[:2])):
                limit=min(c.flow_max,c.scan_max_flow)
                if (q>=limit-.01 and e>.5) or (q<=.01 and e<-.5):
                    raise core.ControlError(f'CH{c.index}: target not reachable at flow boundary {q:g} SCCM; CPT {measured[i]:g} mbar')
                delta=0. if abs(e)<=.5 else max(-self.steps[i],min(self.steps[i],self.gain*e))
                next_pair.append(round(max(0.,min(limit,q+delta)),2))
            if tuple(next_pair)==pair: raise core.ControlError('No bounded flow adjustment available')
            self.pairs.append(tuple(next_pair))
            self.report['next_requested_flows_sccm']=next_pair
            self.progress('adjust_pressure',force=True,targets_mbar=self.targets,measured_mbar=measured,
                          next_flows_sccm=next_pair,iteration=iteration+1)
        raise core.ControlError('Maximum pressure adjustment count reached')

    def hold(self):
        start=time.monotonic(); self.report['hold_start_mono']=start
        rows={ch:[] for ch in CHANNELS}; last={ch:None for ch in CHANNELS}
        while time.monotonic()-start<self.hold_seconds:
            self.guard(active=True)
            views=self.views()
            for i,ch in enumerate(CHANNELS):
                p=self.engine.channels[ch].latest.read(); now=time.monotonic(); c=self.configs[i]
                if p is None or not 0<=now-p.mono<=c.stale_seconds:
                    raise core.ControlError(f'CH{ch}: pressure missing during hold')
                v=views[str(ch)]
                if v.get('flow_acknowledged') is None or abs(v['flow_actual']-v['flow_acknowledged'])>c.flow_tolerance:
                    raise core.ControlError(f'CH{ch}: actual flow did not track during hold')
                if abs(p.value-self.targets[i])>1.5:
                    self.report['hold_restarts']=self.report.get('hold_restarts',0)+1
                    self.progress('hold_drift',force=True,channel=ch,pressure=p.value)
                    return False
                if p.seq!=last[ch]:
                    rows[ch].append(p.value); last[ch]=p.seq
            self.progress('hold',targets_mbar=self.targets,hold_elapsed_s=time.monotonic()-start)
            time.sleep(.05)
        self.report['hold_end_mono']=time.monotonic()
        self.report['hold_completed']=True
        return True

    def run(self):
        result=super().run()
        if result['status']=='completed':
            # Assess every recorded CPT sample after the writer and device handles close.
            try:
                with sqlite3.connect(self.engine.store.db_path) as db:
                    metrics={}
                    for i,ch in enumerate(CHANNELS):
                        rows=db.execute('SELECT mono,value FROM pressure WHERE channel=? AND mono BETWEEN ? AND ? ORDER BY id',
                            (ch,result['hold_start_mono'],result['hold_end_mono'])).fetchall()
                        if len(rows)<2: raise core.ControlError('Insufficient full-rate CPT hold samples')
                        values=[r[1] for r in rows]; gaps=[b[0]-a[0] for a,b in zip(rows,rows[1:])]
                        c=self.configs[i]
                        passed=(max(abs(p-self.targets[i]) for p in values)<=1.5 and max(gaps)<=c.stale_seconds
                            and rows[0][0]-result['hold_start_mono']<=c.stale_seconds
                            and result['hold_end_mono']-rows[-1][0]<=c.stale_seconds)
                        metrics[str(ch)]=dict(n=len(rows),mean_mbar=statistics.mean(values),min_mbar=min(values),
                            max_mbar=max(values),std_mbar=statistics.stdev(values),maximum_rx_gap_seconds=max(gaps),passed=passed)
                    result['hold_metrics']=metrics
                    result['hold_passed']=all(m['passed'] for m in metrics.values())
                    if not result['hold_passed']: result['status']='hold_measurement_failed'
            except Exception as exc:
                result['status']='hold_measurement_failed'; result['errors'].append(str(exc))
        atomic_json(self.output/'summary.json',result)
        atomic_json(self.output/'result.json',result)
        return result
