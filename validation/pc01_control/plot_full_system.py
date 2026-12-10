"""Plot recorded CPT data only; does not import or open any device drivers."""
import json
import os
from pathlib import Path
import numpy as np
import matplotlib
matplotlib.use('Agg')
import matplotlib.pyplot as plt

root=Path(__file__).resolve().parents[1]
r=json.loads((root/'pc01_full_system_trial_20261207.json').read_text(encoding='utf-8'))
d=json.loads((root/'pc01_full_system_plot_data_20261207.json').read_text(encoding='utf-8'))
fig,axes=plt.subplots(1,2,figsize=(13,5.8),gridspec_kw={'width_ratios':[1.15,1]})
colors={'1':'#0072b2','2':'#d55e00'}
for ch in ('1','2'):
    a=np.array(d['channels'][ch]);p=r['pressure'][ch];c=colors[ch]
    for ax,scale in zip(axes,(1,1000)):
        ax.plot(a[:,0]*scale,a[:,1],color=c,lw=1.8,label=f'CPT{ch}')
        ax.fill_between(a[:,0]*scale,a[:,2],a[:,3],color=c,alpha=.18)
        ax.axhline(230 if ch=='1' else 530,color=c,lw=.9,ls=':',alpha=.65)
    x=p['peak_relative_trigger_s']*1000;y=p['maximum_mbar']
    axes[1].plot(x,y,'o',color=c,ms=4)
    axes[1].annotate(f'CPT{ch}: {y:.1f} mbar',xy=(x,y),xytext=(x+28,y+15),
                     color=c,fontsize=9,arrowprops={'arrowstyle':'-','color':c})
for ax,scale in zip(axes,(1,1000)):
    ax.axvspan(.05*scale,.15*scale,color='#777777',alpha=.14,label='Scheduled valve pulse')
    ax.axvline(0,color='#333333',lw=1,ls='--')
    ax.set_ylim(0,980);ax.set_ylabel('CPT pressure (mbar)')
    ax.grid(alpha=.2);ax.spines[['top','right']].set_visible(False)
axes[0].set(xlim=(-.5,3.),xlabel='Time from DG command send (s)',title='Recorded pressure response and shutdown')
axes[1].set(xlim=(-20,350),xlabel='Time from DG command send (ms)',title='Trigger interval: peak pressure')
axes[0].legend(loc='upper right',fontsize=8,frameon=False)
axes[1].text(10,935,'One DG trigger; protection stop',fontsize=9,color='#333333')
fig.suptitle('PC01 full test | 2026-12-07 15:43 KST | Aborted on pressure limit',fontsize=15,fontweight='bold',y=.98)
fig.text(.07,.09,'Before trigger: 60 s hold at 199.68 / 499.60 mbar.  Dashed horizontal lines: 230 / 530 mbar stop limits.',fontsize=9)
fig.text(.07,.055,'400 Hz CPT records; curves show 10 ms bin means and min/max bands. Gray: scheduled valve pulse, 50–150 ms.',fontsize=8,color='#555555')
fig.text(.07,.025,'Time is host CPT reception relative to host DG send, not measured valve edges. Legacy pressure conversion; checksum unverified.',fontsize=8,color='#555555')
fig.tight_layout(rect=(.02,.13,.99,.93))
for ext in ('png','pdf'):
    fig.savefig(root/f'pc01_full_system_pressure_20261207.{ext}',dpi=170)
print(root/'pc01_full_system_pressure_20261207.png')
