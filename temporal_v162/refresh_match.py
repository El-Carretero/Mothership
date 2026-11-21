"""Causal reference refresh; selection/correction fits only C1/A/B.

Full reference images may be refreshed from explicitly pre-valve training
frames, as reference images normally are. The later pre-validation window
never contributes to that update. Experimental gas frames never train it.
"""
import numpy as np
from scipy.ndimage import gaussian_filter
from .roi_match import BackgroundBank,unit,phase_difference
from .local_phase import features,phase_plane

class RefreshMatcher:
    def __init__(self,fields,ex,train,valid,amp,initial=3600,plane=False):
        self.fields=fields;self.ex=ex;self.train=train;self.valid=valid;self.amp=amp;self.plane=plane
        self.idx=features(train);self.bank=BackgroundBank(fields[:initial],self.idx);self.initial=initial
    def make_update(self,indices):
        indices=np.asarray(indices,int)
        if len(indices)<16:raise ValueError('Too few local pre-reference frames')
        q=np.asarray(self.fields[indices]);j,_=self.bank.match(q)
        p=phase_difference(q,self.fields[j]);good=self.valid[None]&(abs(q)>=self.amp)&(abs(self.fields[j])>=self.amp)
        u=np.where(good,np.exp(1j*p),0).sum(axis=0);count=good.sum(axis=0)
        real=gaussian_filter(u.real,1.,mode='nearest');imag=gaussian_filter(u.imag,1.,mode='nearest')
        drift=np.arctan2(imag,real).astype(np.float32)
        drift[count<.8*len(indices)]=0.
        return dict(indices=indices,drift=drift,local=BackgroundBank(self.fields[indices],self.idx),
            original_choices=j,training_count=len(indices))
    def evaluate(self,indices,update=None):
        indices=np.asarray(indices,int);q=np.asarray(self.fields[indices]);chosen,dist=self.bank.match(q)
        drift=np.zeros(q.shape[1:],np.float32);use_local=np.zeros(len(q),bool)
        if update is not None:
            if int(update['indices'].max())>=int(indices.min()):raise ValueError('Future or self reference is forbidden')
            drift=update['drift'];comp=q*np.exp(-1j*drift)
            chosen,dist=self.bank.match(comp)
            local_choice,local_dist=update['local'].match(q)
            use_local=local_dist<dist;chosen[use_local]=update['indices'][local_choice[use_local]]
        selected=np.asarray(self.fields[chosen]).copy();drift_used=~use_local if update is not None else np.zeros(len(q),bool)
        selected[drift_used]*=np.exp(1j*drift)
        ph=phase_difference(q,selected);dyn=self.valid[None]&(abs(q)>=self.amp)&(abs(selected)>=self.amp)
        ph[~dyn]=np.nan;coef=np.zeros((len(q),3))
        if self.plane:
            for i,p in enumerate(ph):
                fit,coef[i]=phase_plane(p,self.ex,self.train);ph[i]=np.angle(np.exp(1j*(p-fit)))
        return ph,chosen,drift_used,coef
