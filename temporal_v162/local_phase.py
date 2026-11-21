"""Overlapping Gaussian-window Fourier quadrature with local DC/slope removal.

The frozen reference phase guides the curved carrier. Five weighted local
basis functions (DC, x/y slope, cosine, sine) are solved at each grid point.
This is a reference-guided windowed Fourier estimator, NOT a reproduction of
the published WFR algorithm. No experimental central phase is fitted away.
"""
import numpy as np
from scipy import fft, ndimage
if __package__:
    from .phase_extractor import PhaseExtractor
else:
    from phase_extractor import PhaseExtractor

RECTANGLES=((288,28,704,56),(80,420,180,500),(640,420,720,500))
NAMES=('C1','A','B')

class GlobalGrid:
    def __init__(self, image):
        base=PhaseExtractor(image)
        self.filt=base.filt
        self.ss=(slice(24,image.shape[0]-24,4),slice(24,image.shape[1]-24,4))
        self.yy,self.xx=np.meshgrid(np.arange(image.shape[0])[self.ss[0]],np.arange(image.shape[1])[self.ss[1]],indexing='ij')
        self.info=dict(method='legacy_global_FFT_common_grid',**base.info)
    def full_field(self,image):
        a=np.asarray(image,np.float32)
        return fft.ifft2(fft.fft2(a-a.mean(),workers=2)*self.filt,workers=2)
    def field(self,image):return self.full_field(image)[self.ss].astype(np.complex64)

class LocalFourier(GlobalGrid):
    def __init__(self,image,sigma=6.):
        super().__init__(image);self.sigma=float(sigma);self.radius=int(3*sigma+.5)
        if self.radius>24:raise ValueError('Window extends past supported image margin')
        z=self.full_field(image);self.guide=z/np.maximum(abs(z),1e-12)
        self.c=self.guide.real.astype(np.float32);self.s=self.guide.imag.astype(np.float32)
        shape=self.xx.shape;g=np.zeros(shape+(5,5),np.float64)
        x=np.arange(-self.radius,self.radius+1);w=np.exp(-.5*(x/sigma)**2);w/=w.sum()
        moment=float(np.sum(w*(x/sigma)**2))
        g[...,0,0]=1.;g[...,1,1]=moment;g[...,2,2]=moment
        for j,b in ((3,self.c),(4,self.s)):
            g[...,0,j]=g[...,j,0]=self.smooth(b)[self.ss]
            g[...,1,j]=g[...,j,1]=sigma*self.smooth(b,(0,1))[self.ss]
            g[...,2,j]=g[...,j,2]=sigma*self.smooth(b,(1,0))[self.ss]
        g[...,3,3]=self.smooth(self.c*self.c)[self.ss]
        g[...,4,4]=self.smooth(self.s*self.s)[self.ss]
        g[...,3,4]=g[...,4,3]=self.smooth(self.c*self.s)[self.ss]
        self.condition=np.linalg.cond(g)
        self.inverse=np.linalg.inv(g+np.eye(5)*1e-7).astype(np.float32)
        self.info=dict(method='reference_guided_overlapping_gaussian_Fourier_LS',sigma_px=sigma,
            radius_px=self.radius,stride_px=4,dc_model='local constant plus x/y slopes',
            guide='frozen first reference complex carrier; local residual phase follows each image',
            median_gram_condition=float(np.median(self.condition)))
    def smooth(self,a,order=(0,0)):
        return ndimage.gaussian_filter(a,self.sigma,order=order,mode='reflect',radius=self.radius)
    def field(self,image):
        a=np.asarray(image,np.float32)
        rhs=np.stack([self.smooth(a)[self.ss],self.sigma*self.smooth(a,(0,1))[self.ss],
            self.sigma*self.smooth(a,(1,0))[self.ss],self.smooth(a*self.c)[self.ss],self.smooth(a*self.s)[self.ss]],axis=-1)
        coef=np.einsum('...ij,...j->...i',self.inverse,rhs,optimize=True)
        z=(coef[...,3]-1j*coef[...,4])*self.guide[self.ss]
        z[self.condition>1e5]=np.nan
        return z.astype(np.complex64)

def masks_for(ex,valid):
    masks=[valid&(ex.xx>=x)&(ex.xx<x1)&(ex.yy>=y)&(ex.yy<y1) for x,y,x1,y1 in RECTANGLES]
    if min(np.count_nonzero(m) for m in masks)<80:raise ValueError('Insufficient support in C1/A/B')
    central=valid&(ex.xx>=220)&(ex.xx<560)&(ex.yy>=120)&(ex.yy<460)
    # Separated blocks, not alternating adjacent pixels; still not statistically independent.
    split=((ex.xx//20+ex.yy//12)%2)==0
    train=[m&split for m in masks];held=[m&~split for m in masks]
    if min(np.count_nonzero(m) for m in train+held)<32:raise ValueError('Insufficient fitting/validation support')
    return masks,train,held,central

def features(masks,n=64):
    result=[]
    for m in masks:
        ind=np.flatnonzero(m);result.extend(ind[np.linspace(0,len(ind)-1,min(n,len(ind))).astype(int)])
    return np.array(result)

def phase_plane(p,ex,train):
    mask=np.logical_or.reduce(train)&np.isfinite(p)
    X=np.stack([np.ones_like(ex.xx),(ex.xx-390)/390.,(ex.yy-290)/290.],axis=-1)
    # Equal total weight to each of the three physical reference regions.
    weight=np.zeros_like(p,float)
    for m in train:weight[m]=1/max(1,np.count_nonzero(m&mask))
    w=np.sqrt(weight[mask]);a=X[mask]*w[:,None];b=p[mask]*w
    coef=np.linalg.lstsq(a,b,rcond=None)[0]
    return X@coef,coef
