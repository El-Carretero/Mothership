import threading
from unittest.mock import patch
import pytest
import test_engine as engine_tests
from dualcam.engine import run_capture,CaptureError


def fixture():
    h=engine_tests.EngineTests(); h.setUp()
    return h


def test_failed_final_pressure_check_prevents_trigger_and_closes_devices():
    h=fixture()
    try:
        cfg,history,dg,pair=h._fake_hardware()
        def reject():raise RuntimeError('CPT left target band')
        with patch('dualcam.dg645.DG645',dg),patch('dualcam.cameras.MantaPair',pair):
            with pytest.raises(CaptureError,match='CPT left target band'):
                run_capture(cfg,lambda e:None,h.cancel,before_trigger=reject)
        assert 'fire' not in history
        assert 'camera_close' in history and 'dg_close' in history
    finally:h.doCleanups()


def test_health_fault_after_trigger_never_retries():
    h=fixture()
    try:
        cfg,history,dg,pair=h._fake_hardware()
        def health():
            if 'fire' in history:raise RuntimeError('CPT stream lost')
        # Keep frame receipt pending so the post-trigger health check must run.
        class Waiting(pair):
            def get(self,timeout):
                import queue,time
                time.sleep(.01)
                raise queue.Empty()
        with patch('dualcam.dg645.DG645',dg),patch('dualcam.cameras.MantaPair',Waiting):
            with pytest.raises(CaptureError,match='CPT stream lost'):
                run_capture(cfg,lambda e:None,h.cancel,health_check=health)
        assert history.count('fire')==1 and 'wait_idle' in history and 'camera_close' in history
    finally:h.doCleanups()
