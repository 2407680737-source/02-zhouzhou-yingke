"""Validate VLC MP4 track timing and fix a lone bad clock at the start of a TS."""
from statistics import median
from .transport import PACKET, payload
from recorder_app.media import MediaError

MASK=(1<<33)-1
def difference(x,y):
    return ((x-y+(1<<32)) & MASK)-(1<<32)

def stamp(b):
    return ((b[0] & 14)<<29)|(b[1]<<22)|((b[2]>>1)<<15)|(b[3]<<7)|(b[4]>>1)

def encode(old,value):
    v=value&MASK
    return bytes([(old&240)|((v>>29)&14)|1,(v>>22)&255,((v>>14)&254)|1,(v>>7)&255,((v<<1)&254)|1])

def align_start(buf):
    """Adjust only a first video PES far from both the audio and the next video DTS.
    All later packets are copied verbatim. A normal 33-bit timestamp rollover is valid.
    """
    frames=[]
    audio=[]
    for pos in range(0,len(buf)-PACKET+1,PACKET):
        pkt=buf[pos:pos+PACKET]
        if pkt[0]!=0x47 or not pkt[1]&64: continue
        data=payload(pkt)
        if len(data)<14 or data[:3]!=b'\x00\x00\x01' or not data[7]&128: continue
        pts=stamp(data[9:14])
        if 0xc0<=data[3]<=0xdf:
            audio.append(pts)
        if 0xe0<=data[3]<=0xef:
            dts_flag=bool(data[7]&64)
            if dts_flag and len(data)<19:return buf,0
            dts=stamp(data[14:19]) if dts_flag else pts
            frames.append((pos,pos+PACKET-len(data)+9,pts,dts,dts_flag))
        if len(frames)>=12 and audio:break
    if len(frames)<4 or not audio:return buf,0
    pos,field,first_pts,first_dts,has_dts=frames[0]
    second=frames[1][3]
    if (abs(difference(second,first_dts))<=2*90000 or
        min(abs(difference(a,second)) for a in audio)>90000 or
        abs(difference(audio[0],first_dts))<=90000):
        return buf,0
    steps=[difference(y[3],x[3]) for x,y in zip(frames[1:],frames[2:])]
    if any(not 500<=n<=45000 for n in steps):return buf,0
    step=round(median(steps))
    dts=second-step
    # Estimate first presentation time from following pictures in presentation order.
    lead=min(difference(f[2],second) for f in frames[1:])
    pts=dts+max(0,min(lead,90000)) if has_dts else dts
    new=bytearray(buf)
    new[field:field+5]=encode(buf[field],pts)
    if has_dts:new[field+5:field+10]=encode(buf[field+5],dts)
    # Keep the program clock reference in the same time domain as the video.
    for i in range(pos,frames[1][0],PACKET):
        if (buf[i+3]&32 and buf[i+4]>=7 and buf[i+5]&16):
            raw=int.from_bytes(buf[i+6:i+11],'big')
            pcr=raw>>7
            if abs(difference(pcr,first_dts))<90000:
                adjusted=(pcr+difference(dts,first_dts))&MASK
                new[i+6:i+11]=((adjusted<<7)|(raw&127)).to_bytes(5,'big')
    return new, round(difference(dts,first_dts)/90000,6)

def _read(f,at,n):
    f.seek(at)
    value=f.read(n)
    if len(value)!=n:raise ValueError()
    return value

def _boxes(f,lo,hi):
    while lo+8<=hi:
        head=_read(f,lo,8)
        n=int.from_bytes(head[:4],'big') or hi-lo
        skip=8
        if n==1:
            n=int.from_bytes(_read(f,lo+8,8),'big')
            skip=16
        if n<skip or lo+n>hi:raise ValueError()
        yield head[4:],lo+skip,lo+n
        lo+=n

def _child(f,box,key):
    return next(x for x in _boxes(f,*box[1:]) if x[0]==key)

def _clock(f,box):
    at=box[1]
    size=8 if _read(f,at,1)==b'\1' else 4
    data=_read(f,at+4+2*size,4+size)
    scale=int.from_bytes(data[:4],'big')
    if scale<=0:raise ValueError()
    return scale,int.from_bytes(data[4:],'big')/scale

def _check_tracks(path):
    with path.open('rb') as f:
        movie=_child(f,(None,0,path.stat().st_size),b'moov')
        scale,length=_clock(f,_child(f,movie,b'mvhd'))
        tracks={}
        for box in _boxes(f,*movie[1:]):
            if box[0]!=b'trak':continue
            media=_child(f,box,b'mdia')
            kind=_read(f,_child(f,media,b'hdlr')[1]+8,4)
            if kind not in (b'soun',b'vide'):continue
            _,span=_clock(f,_child(f,media,b'mdhd'))
            delay=total=0
            edit=next((e for e in _boxes(f,*box[1:]) if e[0]==b'edts'),None)
            if edit:
                _,at,end=_child(f,edit,b'elst')
                head=_read(f,at,8)
                size=8 if head[0]==1 else 4
                count=int.from_bytes(head[4:],'big')
                if count>64 or at+8+count*(2*size+4)>end:raise ValueError()
                for i in range(count):
                    r=_read(f,at+8+i*(2*size+4),2*size)
                    dt=int.from_bytes(r[:size],'big')/scale
                    if int.from_bytes(r[size:],'big',signed=True)==-1:delay+=dt
                    total+=dt
            if span<=0 or delay>1.5 or total>length+2:raise ValueError()
            tracks[kind]=(delay,span)
        a,v=tracks[b'soun'],tracks[b'vide']
        if abs(sum(a)-sum(v))>max(2,length*.002):raise ValueError()

def verify_timeline(path):
    try:
        _check_tracks(path)
    except (ValueError,StopIteration,KeyError,OverflowError,OSError):
        raise MediaError("音视频时间不一致，已保留原始片段，未发布异常 MP4。") from None
