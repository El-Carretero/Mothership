"""Read-only phase replay using retained PNGs and frozen corrections alone."""
from pathlib import Path
import argparse,json
import numpy as np
if __package__:
    from .local_phase import LocalFourier
else:
    from local_phase import LocalFourier
if __package__:
    from .retain_decay import read_png
else:
    from retain_decay import read_png

def replay(folder,samples=12):
    folder=Path(folder);result={}
    for role in ('mach_zehnder','nomarski'):
        z=np.load(folder/role/'replay_metadata.npz',allow_pickle=False)
        s=json.loads((folder/role/'analysis_summary.json').read_text(encoding='utf-8'))
        raw=folder/'raw'/role;ex=LocalFourier(read_png(raw/'000000.png'),s['sigma_px'])
        X=np.stack([np.ones_like(ex.xx),(ex.xx-390)/390.,(ex.yy-290)/290.],axis=-1)
        phase=np.load(folder/role/'phase_rad.npy',mmap_mode='r');checks=[]
        for pos in np.unique(np.linspace(0,len(z['indices'])-1,samples).astype(int)):
            k=int(z['indices'][pos]);j=int(z['chosen'][pos])
            a=ex.field(read_png(raw/f'{k:06d}.png'));b=ex.field(read_png(raw/f'{j:06d}.png'))
            if z['drift_used'][pos]:b*=np.exp(1j*z['drift_maps'][int(z['trial_for_frame'][pos])])
            expected=np.angle(np.exp(1j*(np.angle(a*np.conj(b))-X@z['plane_coefs'][pos])))
            valid=np.isfinite(phase[pos])
            if not valid.any():raise ValueError('No valid phase pixels')
            error=float(np.max(abs(np.angle(np.exp(1j*(expected[valid]-phase[pos][valid]))))))
            if not np.isfinite(error) or error>2e-5:raise ValueError('Retained phase replay failed')
            checks.append(dict(frame=k,reference=j,max_error_rad=error))
        result[role]=checks;z.close();del phase
    return dict(status='passed',source='retained PNG pairs and frozen corrections only',roles=result)

if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('folder',type=Path)
    print(json.dumps(replay(p.parse_args().folder),indent=2))
