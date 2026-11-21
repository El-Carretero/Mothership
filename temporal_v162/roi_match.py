"""Phase-state matching using only the user-confirmed MZ gas-free A/B ROIs."""
import numpy as np

RECTS=((80,420,180,500),(640,420,720,500))
def unit(z):return z/np.maximum(np.abs(z),1e-12)
def roi_masks(xx,yy,valid,rectangles=RECTS):
    masks=[]
    for x,y,x1,y1 in rectangles:
        m=valid&(xx>=x)&(xx<x1)&(yy>=y)&(yy<y1)
        if np.count_nonzero(m)<64:raise ValueError('Insufficient reliable points in a confirmed background ROI')
        masks.append(m)
    return masks
def feature_indices(masks,n_each=64):
    parts=[]
    for m in masks:
        flat=np.flatnonzero(m)
        if len(flat)<n_each:raise ValueError('Insufficient ROI features')
        parts.append(flat[np.linspace(0,len(flat)-1,n_each).astype(int)])
    return np.concatenate(parts)

class BackgroundBank:
    def __init__(self,fields,indices):
        self.indices=np.asarray(indices);self.fields=fields
        q=unit(np.asarray(fields).reshape(len(fields),-1)[:,self.indices])
        self.real=np.ascontiguousarray(q.real);self.imag=np.ascontiguousarray(q.imag)
    def match(self,fields):
        q=unit(np.asarray(fields).reshape(len(fields),-1)[:,self.indices])
        scores=(q.real@self.real.T+q.imag@self.imag.T)/len(self.indices)
        chosen=np.argmax(scores,axis=1)
        return chosen,np.sqrt(np.maximum(0.,2-2*scores[np.arange(len(q)),chosen]))

def phase_difference(actual,reference):
    # No fitted piston, plane, phase shift, or central-region optimization.
    return np.angle(actual*np.conj(reference))

def region_rms(phase,mask):
    return np.sqrt(np.nanmean(phase[:,mask]**2,axis=1))
