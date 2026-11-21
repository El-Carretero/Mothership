"""Offline analysis budget: two camera processes, four frame workers each.

Import before NumPy. Spawned workers inherit single-threaded BLAS settings,
including when acquisition imported NumPy earlier in the parent process.
"""
import multiprocessing
import os
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor

CAMERA_PROCESSES = 2
FRAME_WORKERS_PER_CAMERA = 4
FRAME_BATCH_SIZE = 24
NATIVE_THREAD_ENV = (
    'OPENBLAS_NUM_THREADS', 'MKL_NUM_THREADS', 'OMP_NUM_THREADS',
    'BLIS_NUM_THREADS', 'VECLIB_MAXIMUM_THREADS', 'NUMEXPR_NUM_THREADS',
)

def limit_native_threads():
    for name in NATIVE_THREAD_ENV:
        os.environ[name] = '1'

limit_native_threads()

def execution_settings():
    return dict(camera_processes=CAMERA_PROCESSES,
                frame_workers_per_camera=FRAME_WORKERS_PER_CAMERA,
                total_frame_workers=CAMERA_PROCESSES * FRAME_WORKERS_PER_CAMERA,
                native_threads_per_process=1, process_start_method='spawn',
                acquisition_analysis_order='capture_analyze_archive_verify_cleanup_each_cycle')

def camera_pool():
    # Set again immediately before spawning if a caller changed the environment.
    limit_native_threads()
    return ProcessPoolExecutor(max_workers=CAMERA_PROCESSES,
                               mp_context=multiprocessing.get_context('spawn'))

def extract_frames(root, rows, extractor, indices=None):
    """Yield verified fields in source order; retain only one bounded batch."""
    from .analyze_continuous_roi import read_verified
    import numpy as np
    ids = list(range(len(rows))) if indices is None else list(indices)
    def extract(i):
        a = read_verified(root, rows[i])
        return (i, extractor.field(a), int(np.count_nonzero(a >= 4095)),
                (root / rows[i]['file']).stat().st_size)
    with ThreadPoolExecutor(max_workers=FRAME_WORKERS_PER_CAMERA) as pool:
        for start in range(0, len(ids), FRAME_BATCH_SIZE):
            yield from pool.map(extract, ids[start:start + FRAME_BATCH_SIZE])
