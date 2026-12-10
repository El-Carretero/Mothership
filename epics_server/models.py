from typing import Literal
from uuid import UUID
from hashlib import sha256
import json
from pydantic import BaseModel, ConfigDict, Field, model_validator
from temporal_v162.run_scan import make_plan


class StrictModel(BaseModel):
    model_config = ConfigDict(extra='forbid', allow_inf_nan=False, frozen=True)


class Recipe(StrictModel):
    name: str = Field(default='모의 압력·지연 스캔', min_length=1, max_length=80)
    pressure_targets_mbar: tuple[tuple[float, float], ...] = ((2., 2.),)
    pressure_control: bool = True
    settle_seconds: float = Field(default=.3, ge=.1, le=600)
    recover_seconds: float = Field(default=.3, ge=.1, le=600)
    pressure_timeout_s: float = Field(default=45., ge=1, le=3600)
    reference_seconds: float = Field(default=.25, ge=.1, le=120)
    cycles: int = Field(default=1, ge=1, le=33, strict=True)
    trials: int = Field(default=1, ge=1, le=50, strict=True)
    start_ms: float = Field(default=0., ge=0, le=16)
    step_ms: float = Field(default=.5, gt=0, le=16)

    @model_validator(mode='after')
    def validate_plan(self):
        if not 1 <= len(self.pressure_targets_mbar) <= 20:
            raise ValueError('1..20 pressure pairs required')
        if any(not 0 <= p <= 200 for pair in self.pressure_targets_mbar for p in pair):
            raise ValueError('Simulation map supports 0..200 mbar')
        if not self.pressure_control and len(self.pressure_targets_mbar) != 1:
            raise ValueError('Independent capture accepts one pressure placeholder only')
        if self.pressure_timeout_s <= max(self.settle_seconds, self.recover_seconds):
            raise ValueError('Pressure timeout must exceed hold durations')
        self.plan()
        return self

    def plan(self):
        return make_plan(self.cycles, self.trials, self.start_ms, self.step_ms, self.reference_seconds)

    def revision(self):
        return sha256(self.model_dump_json().encode()).hexdigest()


class ChannelSettings(StrictModel):
    mode: Literal['MANUAL', 'AUTO'] = 'MANUAL'
    target: float = Field(default=2., ge=0, le=200)
    manual: float = Field(default=0., ge=0, le=1000)


class Command(StrictModel):
    id: UUID
    client: UUID
    action: Literal['claim', 'renew', 'release', 'connect', 'disconnect', 'apply',
                    'start', 'scan', 'stop', 'clear_fault', 'run', 'analyze', 'fault']
    channel: Literal[1, 2] | None = None
    settings: ChannelSettings | None = None
    recipe: Recipe | None = None
    run_id: UUID | None = None
    fault: Literal['', 'pressure loss', 'high pressure', 'MFC timeout', 'bad reply',
                   'camera loss', 'disk failure', 'trigger uncertain'] | None = None

    @model_validator(mode='after')
    def payload(self):
        required = {
            'connect': {'channel'}, 'disconnect': {'channel'}, 'apply': {'channel', 'settings'},
            'start': {'channel'}, 'scan': {'channel'}, 'clear_fault': {'channel'},
            'run': {'recipe'}, 'analyze': {'run_id'}, 'fault': {'channel', 'fault'},
        }.get(self.action, set())
        provided = {k for k in ('channel', 'settings', 'recipe', 'run_id', 'fault') if getattr(self, k) is not None}
        if provided != required:
            raise ValueError(f'{self.action} payload must contain exactly {sorted(required)}')
        return self


def clean(value):
    """JSON telemetry must never contain NaN/Infinity."""
    import math
    if isinstance(value, float) and not math.isfinite(value): return None
    if isinstance(value, dict): return {str(k): clean(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)): return [clean(v) for v in value]
    return value


def encode(value):
    return json.dumps(clean(value), ensure_ascii=True, allow_nan=False, separators=(',', ':'))
