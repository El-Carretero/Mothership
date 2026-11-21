"""Camera-start event, then a finite burst on the configured valve outputs.

Equal paired delays request zero pulse width on inactive front-panel outputs.
This command configuration requires electrical validation on the real DG645;
readback alone does not certify absence of an analog transient.
No prescaling is assumed to work in single-shot mode. BURT affects T0 only.
"""
from copy import deepcopy
import math,time
from dualcam.dg645 import DEFAULT_TIMING, DG645, DG645Error, output_roles


def synchronize_valve_timing(timing):
    """Use AB's delay and width for CD when CD is configured as a valve."""
    if output_roles(timing).get("CD") != "valve2":
        return timing
    return dict(
        timing,
        valve2_delay_ms=timing.get("valve_delay_ms", DEFAULT_TIMING["valve_delay_ms"]),
        valve2_width_ms=timing.get("valve_width_ms", DEFAULT_TIMING["valve_width_ms"]),
    )


class SeparatedDG(DG645):
    def __init__(self,*args,trial_count=50,period_s=2.1,**kwargs):
        if type(trial_count) is not int or not 1<=trial_count<=100:raise ValueError("trial_count must be 1..100")
        if not math.isfinite(period_s) or period_s<1.2:raise ValueError("period_s must be >=1.2")
        super().__init__(*args,**kwargs);self.stage=None;self.burst_expected=None
        self.trial_count=trial_count;self.period_s=float(period_s);self.first_open_s=None;self.last_close_s=None
        self.camera_trigger=None;self.valve_trigger=None
        self.inactive_outputs = ()

    def snapshot(self):
        s=super().snapshot()
        s['burst']={'count':self._int_query('BURC?',1,4294967295),
                    'period_s':self._float_query('BURP?',1e-7,2000),
                    'delay_s':self._float_query('BURD?',0,2000),
                    't0_first_only':self._int_query('BURT?',0,1)}
        status=self._status()
        if self._has_error(status):raise DG645Error('Burst snapshot error: '+str(status))
        return s

    def _verify(self,s):
        compatible=deepcopy(s)
        if self.burst_expected is not None:
            if s['modes']['BURM']!=1:raise DG645Error('Valve burst mode changed')
            compatible['modes']['BURM']=0
            for k,v in self.burst_expected.items():
                if not math.isclose(s['burst'][k],v,rel_tol=0,abs_tol=5e-12):
                    raise DG645Error('Valve burst readback mismatch: '+k)
        super()._verify(compatible)
        for first, second in self.inactive_outputs:
            if s['absolute_delays_s'][first]!=s['absolute_delays_s'][second]:
                raise DG645Error('Inactive output has nonzero pulse width: '+first+second)

    def _configure_stage(self, timing, stage, active_outputs):
        self.stage = None
        self.burst_expected = None
        self.inactive_outputs = ()
        super().configure(synchronize_valve_timing(timing))
        self._armed_once = False
        self.inactive_outputs = tuple(
            output for output in ("AB", "CD", "EF", "GH")
            if output not in active_outputs
        )
        from dualcam.dg645 import CHANNELS
        for output in self.inactive_outputs:
            for ch in output:
                self._checked(f"DLAY {CHANNELS[ch]},0,0")
                self._expected["delays"][ch] = 0.0
        self.stage = stage

    def configure_camera_start(self,timing):
        if self.camera_trigger is not None:raise DG645Error('Camera start cannot be repeated')
        cameras = tuple(output for output, role in output_roles(timing).items()
                        if role == "camera")
        self._configure_stage(timing, "camera_start", cameras)
        s=self.snapshot();self._verify(s);self._armed_once=True
        return s

    def configure_valves(self,timing):
        if self.camera_trigger is None:raise DG645Error('Camera start must complete first')
        if self.valve_trigger is not None:raise DG645Error('Valve burst cannot be repeated')
        outputs = output_roles(timing)
        if outputs.get("AB") != "valve":
            raise DG645Error("Temporal requires the pulse valve on AB")
        valves = tuple(output for output, role in outputs.items()
                       if role in ("valve", "valve2"))
        self._configure_stage(timing, "valves", valves)
        configured = self._expected["timing"]
        self.first_open_s = configured["valve_delay_ms"] / 1000
        self.last_close_s = (self.first_open_s + (self.trial_count - 1) * self.period_s
                             + configured["valve_width_ms"] / 1000)
        for command in (f'BURC {self.trial_count}',f'BURP {self.period_s:.12f}','BURD 0','BURT 1','BURM 1'):
            self._checked(command)
        self.burst_expected=dict(count=self.trial_count,period_s=self.period_s,delay_s=0.,t0_first_only=1)
        s=self.snapshot();self._verify(s);self._armed_once=True
        return s

    def fire_once(self,before_trigger=None):
        if self.stage not in ('camera_start','valves'):raise DG645Error('No separated event configured')
        if getattr(self,'camera_trigger' if self.stage=='camera_start' else 'valve_trigger') is not None:
            raise DG645Error('Event already attempted; no retry')
        # Store the attempt even if transmission or acknowledgment fails.
        try:result=super().fire_once(before_trigger)
        finally:
            if self.last_trigger is not None and self.last_trigger.get('stage') is None:
                self.last_trigger['stage']=self.stage
                setattr(self,'camera_trigger' if self.stage=='camera_start' else 'valve_trigger',deepcopy(self.last_trigger))
        result['stage']=self.stage
        if self.stage=='valves':
            self._earliest_idle=result['acknowledged_monotonic']+self.last_close_s
            result.update(configured_valve_pulses=self.trial_count,period_s=self.period_s,first_open_s=self.first_open_s,last_close_s=self.last_close_s)
            self.valve_trigger=deepcopy(result)
        return result

    def wait_idle(self,timeout,stop_event=None):
        r=super().wait_idle(timeout,stop_event)
        if self.stage=='valves' and self.valve_trigger and not r['insr']&8:
            raise DG645Error('END_OF_BURST was not observed')
        return r

    def disarm_idle(self):
        if self._int_query('*STB?')&6:raise DG645Error('DG is still busy')
        self._checked('BURM 0');self._armed_once=False
