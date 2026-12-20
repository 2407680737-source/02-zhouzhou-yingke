from pathlib import Path
import subprocess as sp
import numpy as np
ff=Path(r'.')/'vendor/ffmpeg/ffmpeg.exe'
def read(path):
    buf=sp.check_output([str(ff),'-v','error','-i',str(path),'-vn','-ac','1','-ar','16000','-f','f32le','-'])
    return np.frombuffer(buf,dtype='<f4')
x=read(Path(r'fixtures')/'recovered_h264_aac.mp4')
y=read('fixtures/example-trim.mp4')
pairs=[(.96,2.56),(10.6,12.68),(32.136,34.256)]
parts=[]
start=0
for a,b in pairs:
    parts.append(x[start:round(16000*a)])
    removed=x[round(16000*a):round(16000*b)]
    print('peak removed amplitude',float(np.max(np.abs(removed))))
    start=round(b*16000)
parts.append(x[start:])
z=np.concatenate(parts)
n=min(len(z),len(y))
for p in [0,6,12,18,24]:
    chunk=slice(p*16000,min((p+6)*16000,n))
    print('seconds',p,'waveform correlation after trims',round(np.corrcoef(z[chunk],y[chunk])[0,1],5))
print('duration delta vs expected in ms',abs(len(y)-len(z))/16)
