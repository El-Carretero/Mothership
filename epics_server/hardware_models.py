"""Explicit, bounded hardware commands. Simulation models remain separate."""
import hashlib
import hmac
import json
from pathlib import Path
from typing import Literal
from uuid import UUID
from pydantic import Field, model_validator
from .models import StrictModel


class HardwareSettings(StrictModel):
    mode: Literal['MANUAL', 'AUTO'] = 'MANUAL'
    target: float = Field(default=0, ge=0, le=1000)
    manual: float = Field(default=0, ge=0, le=1500)


class HardwareShot(StrictModel):
    name: str = Field(default='단일 촬영', min_length=1, max_length=80)
    targets_mbar: tuple[float, float] = (200., 500.)
    fps: float = Field(default=50., ge=1, le=50)
    duration_s: float = Field(default=1., ge=.1, le=10)
    valve_delay_ms: float = Field(default=50., ge=0, le=1000)
    valve2_delay_ms: float = Field(default=50., ge=0, le=1000)
    valve_width_ms: float = Field(default=100., ge=.01, le=100)
    valve2_width_ms: float = Field(default=100., ge=.01, le=100)

    @model_validator(mode='after')
    def finite_targets(self):
        if any(not 0 <= value <= 1000 for value in self.targets_mbar):
            raise ValueError('Finite nonnegative pressure targets required')
        return self


class HardwareCommand(StrictModel):
    id: UUID
    client: UUID
    action: Literal['claim','renew','release','arm','disarm','apply','start','scan',
                    'clear_fault','stop','stop_channel','configure_dg','trigger','capture']
    channel: Literal[1,2] | None = None
    settings: HardwareSettings | None = None
    shot: HardwareShot | None = None
    confirmed: Literal[True] | None = None

    @model_validator(mode='after')
    def exact_payload(self):
        required={'arm':{'confirmed'},'apply':{'channel','settings'},'start':{'channel'},
            'scan':{'channel'},'clear_fault':{'channel'},'stop_channel':{'channel'},
            'configure_dg':{'shot'},'trigger':{'shot','confirmed'},'capture':{'shot','confirmed'}}.get(self.action,set())
        provided={k for k in ('channel','settings','shot','confirmed') if getattr(self,k) is not None}
        if required != provided:raise ValueError(f'{self.action} requires exactly {sorted(required)}')
        return self


def read_operator_key(path):
    key=Path(path).read_text(encoding='utf-8').strip()
    if len(key)<32:raise ValueError('Operator key must contain at least 32 characters')
    return key


def sign_command(raw, key):
    payload=json.dumps(raw,ensure_ascii=True,allow_nan=False,sort_keys=True,separators=(',',':'))
    return hmac.new(key.encode(),payload.encode(),hashlib.sha256).hexdigest()


def verify_command(raw, key):
    body=dict(raw);proof=body.pop('_proof','')
    if not isinstance(proof,str) or not hmac.compare_digest(proof,sign_command(body,key)):
        raise PermissionError('Authenticated operator command required')
    return HardwareCommand.model_validate(body)
