"""Saved-data overview for both interferometers; no physical density inference."""
from pathlib import Path
import json
import numpy as np
import matplotlib
matplotlib.use('Agg')
import matplotlib.pyplot as plt
from .archive_storage import local_analysis_dir

def render(root,analysis_directory=None):
    root=Path(root);out=Path(analysis_directory) if analysis_directory is not None else local_analysis_dir(root)
    if (out.parent/'archive_complete.json').exists():
        # The sealed copy is immutable: rendering it again must not invalidate cleanup provenance.
        image=out/'Dual_Phase_Overview.png'
        if not image.is_file():raise ValueError('Sealed archive overview is missing')
        return image
    report=json.loads((root/'run_report.json').read_text())
    fig,axes=plt.subplots(2,3,figsize=(15,8),constrained_layout=True)
    for row,(role,title) in enumerate([('mach_zehnder','Mach-Zehnder'),('nomarski','Nomarski (sheared-ray phase)')]):
        z=np.load(out/role/'results.npz');s=json.loads((out/role/'summary.json').read_text())
        trial=len(report['valve_schedule'])//2+1
        vals=np.concatenate([z[f'trial{trial}_{k}_phase'].ravel() for k in ['pre','pulse']]);finite=vals[np.isfinite(vals)]
        lim=max(.2,float(np.ceil(np.percentile(abs(finite),99)*10)/10))
        for col,label in enumerate(['pre','pulse']):
            a=z[f'trial{trial}_{label}_phase'];im=axes[row,col].imshow(a,origin='upper',extent=[24,756,556,24],cmap='RdBu_r',vmin=-lim,vmax=lim)
            axes[row,col].set_title(f'{title}: trial {trial}, {label}');axes[row,col].set_xlabel('sensor x (px)');axes[row,col].set_ylabel('sensor y (px)');fig.colorbar(im,ax=axes[row,col],label='wrapped phase (rad)')
        t=np.median(z['times'],axis=0);tr=z['traces'][:,0,:];bg=z['traces'][:,1,:]
        ax=axes[row,2];lo,med,hi=np.nanpercentile(tr,[10,50,90],axis=0)
        ax.fill_between(t,lo,hi,alpha=.2);ax.plot(t,med,label='gas ROI median; 10–90% band');ax.plot(t,np.nanmedian(bg,axis=0),label='background median')
        ax.axvspan(0,.1,color='orange',alpha=.2);ax.set(xlabel='nominal time from valve opening (s)',ylabel='phase RMS (rad)',title=f'{title}: {s["trial_count"]} trials');ax.legend(fontsize=8);ax.grid(alpha=.25)
    fig.suptitle(f'{root.name} | nominal delay {report["plan"]["probe_delay_ms"]:.1f} ms | wrapped phase; no absolute-density claim')
    fig.savefig(out/'Dual_Phase_Overview.png',dpi=150);plt.close(fig)
    return out/'Dual_Phase_Overview.png'
