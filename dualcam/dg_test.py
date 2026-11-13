"""User-initiated one-cycle DG test, independent of camera preparation.

This function physically triggers outputs when called in hardware mode.
The GUI exposes it only through the labelled DG output-test button.
"""
from datetime import datetime
from pathlib import Path
import traceback

from .dg645 import DG645
from .storage import atomic_json


class _Cancelled(Exception):
    pass


def run_dg_output_test(config, emit, cancel):
    if config.get('backend') != 'hardware':
        emit({'type': 'log', 'message': 'DEMO: DG 출력 시험 생략. 실제 출력 없음.'})
        return None
    if cancel.is_set():
        return None
    # No camera IDs or camera FPS are required. Validate only DG settings.
    timing = config['dg']
    DG645._validate_timing(timing)
    folder = Path(config['output_root']) / 'DG_diagnostics'
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / (datetime.now().strftime('%Y%m%d_%H%M%S_%f') + '_DG_output_test.json')
    result = {'test': 'explicit_single_DG_output_cycle', 'status': 'preparing',
              'camera_acquisition': False, 'physical_valve_motion_verified': False,
              'wiring': {'AB': 'valve_driver', 'CD': 'nomarski', 'EF': 'mach_zehnder'},
              'timing_requested': timing, 'automatic_retries': 0}
    atomic_json(path, result)  # A write failure here must prevent firing.
    dg = DG645(timing.get('host', '169.254.162.187'), int(timing.get('port', 5024)))
    original_error = None
    try:
        result['identity'] = dg.connect()
        result['settings'] = dg.configure(timing)
        result['status'] = 'ready'
        atomic_json(path, result)
        def before_trigger():
            if cancel.is_set():
                raise _Cancelled()
        emit({'type': 'state', 'message': 'DG 단독 시험 · AB/CD/EF 1회 출력 준비'})
        result['trigger'] = dg.fire_once(before_trigger=before_trigger)
        emit({'type': 'log', 'message': 'DG 단독 시험: *TRG 1회 전송 및 응답 확인. AB 밸브 펄스가 예약되었습니다.'})
        result['completion'] = dg.wait_idle(result['settings']['cycle_duration_s'] + 5, stop_event=cancel)
        result['status'] = 'instrument_cycle_completed'
    except _Cancelled:
        result['status'] = 'cancelled_before_trigger'
    except Exception as exc:
        original_error = exc
        result.update(status='uncertain_after_trigger' if dg.last_trigger else 'failed_before_trigger',
                      error=str(exc), traceback=traceback.format_exc())
    finally:
        result['trigger'] = dg.last_trigger
        result['dg_trace'] = list(dg.trace)
        result['dg_diagnostics'] = list(dg.diagnostics)
        try:
            dg.close()
        except Exception as exc:
            result['close_error'] = str(exc)
            original_error = original_error or exc
        try:
            atomic_json(path, result)
        except Exception as exc:
            emit({'type': 'log', 'message': f'DG 시험 결과 저장 실패: {exc}'})
            original_error = original_error or exc
        emit({'type': 'log', 'message': f"DG 단독 시험: {result['status']} · 기록: {path}"})
    if original_error:
        raise original_error
    if result['status'] == 'instrument_cycle_completed':
        emit({'type': 'log', 'message': '계측기 동작 완료 응답입니다. 실제 밸브 개방 여부는 소리/출력 측정으로 확인하세요.'})
    return path
