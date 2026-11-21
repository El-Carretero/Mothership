"""Reference selection without subtracting a fitted experimental piston/plane.

Matching strips MUST be gas-free for the correction to have physical meaning.
The separate central ROI is evaluated, never used to choose a reference.
All returned phase is wrapped (-pi, pi); no density inversion is asserted.
"""
import numpy as np
from scipy import fft

def select_reference(bank_features, test_features):
    """Nearest complex phase state, using only supplied background features."""
    # Real BLAS avoids an unnecessary complex output matrix.
    score=test_features.real@bank_features.real.T + test_features.imag@bank_features.imag.T
    return np.argmax(score,axis=1)

def phase_difference(test,reference):
    return np.angle(test*np.conj(reference))

class PhaseExtractor:
    def __init__(self, image, stride=4, role=None, background_layout='original'):
        a=np.asarray(image,np.float32);h,w=a.shape
        fy,fx=np.meshgrid(fft.fftshift(fft.fftfreq(h)),fft.fftshift(fft.fftfreq(w)),indexing='ij')
        spec=np.abs(fft.fftshift(fft.fft2((a-a.mean())*np.outer(np.hanning(h),np.hanning(w)))))
        eligible=(np.hypot(fx,fy)>.025)&(np.hypot(fx,fy)<.46)&((fx>0)|((fx==0)&(fy>0)))
        iy,ix=np.unravel_index(np.argmax(np.where(eligible,spec,-1)),a.shape)
        cx,cy=float(fx[iy,ix]),float(fy[iy,ix]);radius=min(.05,.70*np.hypot(cx,cy),.48-abs(cx),.48-abs(cy))
        distance=np.hypot(fx-cx,fy-cy);taper=np.clip((distance/radius-.7)/.3,0,1)
        filt=.5*(1+np.cos(np.pi*taper));filt[distance>=radius]=0
        self.filt=fft.ifftshift(filt).astype(np.float32)
        edge=max(32,int(np.ceil(1/radius)))
        self.ss=(slice(edge,h-edge,stride),slice(edge,w-edge,stride))
        ys=np.arange(h)[self.ss[0]];xs=np.arange(w)[self.ss[1]]
        self.yy,self.xx=np.meshgrid(ys,xs,indexing='ij')
        self.selection=(self.yy>=150)&(self.yy<300)&(((self.xx>=80)&(self.xx<180))|((self.xx>=600)&(self.xx<700)))
        rectangles=[[80,150,180,300],[600,150,700,300]]
        if background_layout=='gas-excluded-v2':
            # Frozen after inspecting trial 1: the old right Nomarski strip
            # and lower MZ strip crossed the pulse-dependent phase region.
            if role=='nomarski':rectangles=[[80,150,180,300]]
            elif role=='mach_zehnder':rectangles=[[80,150,180,210],[600,150,700,210]]
            else:raise ValueError('Camera role is required for the revised layout')
            self.selection=np.zeros_like(self.xx,dtype=bool)
            for x,y,x1,y1 in rectangles:
                self.selection|=(self.xx>=x)&(self.xx<x1)&(self.yy>=y)&(self.yy<y1)
        self.measurement=(self.yy>=120)&(self.yy<460)&(self.xx>=220)&(self.xx<560)
        self.validation=(self.yy>=150)&(self.yy<300)&(self.xx>=300)&(self.xx<500)
        self.info=dict(carrier_xy=[cx,cy],filter_radius=float(radius),edge_px=edge,stride=stride,
            phase_output='wrapped radians, no piston/plane subtraction',matching_rectangles_xyxy=rectangles,
            background_layout=background_layout,layout_calibration='trial 1' if background_layout!='original' else 'prior fringe-check data',
            central_measurement_xyxy=[220,120,560,460],heldout_validation_xyxy=[300,150,500,300],
            physical_condition='Matching strips must remain free of gas-induced optical phase changes')
    def field(self,image):
        a=np.asarray(image,np.float32)
        return fft.ifft2(fft.fft2(a-a.mean(),workers=2)*self.filt,workers=2)[self.ss].astype(np.complex64)

def unit(z): return z/np.maximum(np.abs(z),1e-12)

def score_frame(test,reference,mask):
    p=phase_difference(test[mask],reference[mask])
    return float(np.sqrt(np.mean(p*p)))

def add_local_reference(global_bank_features,fields,feature_idx,global_chosen,selected,local_indices):
    """Add designated PRE-VALVE frames; exclude each frame from its own candidates.

    Encoded reference index = len(global bank) + local trial frame index.
    No experimental continuous phase offset or plane is fitted/subtracted.
    """
    features=unit(fields.reshape(len(fields),-1)[:,feature_idx])
    local_indices=np.asarray(local_indices,int)
    if np.any(local_indices<0) or np.any(local_indices>=len(fields)):
        raise ValueError('Invalid local reference index')
    local_features=features[local_indices]
    scores=features.real@local_features.real.T+features.imag@local_features.imag.T
    for j,i in enumerate(local_indices):scores[i,j]=-np.inf
    best=np.argmax(scores,axis=1)
    global_score=np.real(np.sum(features*np.conj(global_bank_features[global_chosen]),axis=1))
    use_local=scores[np.arange(len(fields)),best]>global_score
    chosen=global_chosen.copy();selected=selected.copy()
    selected[use_local]=fields[local_indices[best[use_local]]]
    chosen[use_local]=len(global_bank_features)+local_indices[best[use_local]]
    return chosen,selected,use_local
