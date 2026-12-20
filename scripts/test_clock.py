from pathlib import Path
import sys,json,shutil,time
root=Path(sys.executable).parent.parent
sys.path.insert(0,str(root))
from studio_app.timebase import verify_timeline,align_start,encode,stamp
from studio_app.transport import payload
from studio_app.vlc_media import finalize_session,vlc_directory,run_worker,probe
from studio_app.library import BroadcastLibrary
from recorder_app.media import MediaError
from studio_app import VERSION
print('version',VERSION)
base=Path(__file__).resolve().parent/'验证'
bad=next((base/'sample_bad'/'recordings').glob('*/*.mp4'))
good=next((base/'sample_good'/'recordings').glob('*/*.mp4'))
try: verify_timeline(bad)
except MediaError:print('Rejected bad edit list')
else:raise AssertionError('bad edit list accepted')
for f in (good,base/'final-test.mp4',next((base/'sample_loopback'/'recordings').glob('*/*.mp4'))):
    verify_timeline(f)
print('Accepted valid MP4s')
baseline=(base/'final.ts').read_bytes()
assert not align_start(baseline[:2*1024*1024])[1]
data=bytearray(baseline)
for i in range(0,len(data)-187,188):
    pkt=data[i:i+188]; body=payload(pkt)
    if pkt[1]&64 and body[:4]==b'\x00\x00\x01\xe0':
        index=i+188-len(body)+9
        orig=stamp(data[index+5:index+10])
        data[index:index+5]=encode(data[index],50400)
        data[index+5:index+10]=encode(data[index+5],50400)
        break
for i in range(i,len(data)-187,188):
    b=data[i:i+188]; body=payload(b)
    if i>index and b[1]&64 and body[:4]==b'\x00\x00\x01\xe0':break
    if (b[3]&32 and b[4]>=7 and b[5]&16):
        raw=int.from_bytes(b[6:11],'big')
        newer=(((raw>>7)+50400-orig)&((1<<33)-1))<<7
        data[i+6:i+11]=(newer|(raw&127)).to_bytes(5,'big')
fixed,shift=align_start(data)
print('test repaired clock shift',shift, 'binary equal',fixed==baseline)
assert fixed==baseline
folder=base/('regression-'+time.strftime('%H%M%S'))
folder.mkdir()
ts=folder/'part_00000.ts'
ts.write_bytes(data)
d=vlc_directory()
test={'recorded_seconds':23.72,'preserve_original':True}
paths=finalize_session(d,folder,test)
assert ts.exists() and len(paths)==1
p=paths[0]
def verify(p):
    m=probe(d,p)
    dec=run_worker(d,dict(mode='verify',input=str(p),timeout=40),45)
    print(p,m,dec,flush=True)
    assert dec['decoded_video_frames']>0 and abs(dec['decoded_audio_seconds']-m['duration'])<1 and dec['max_video_gap_seconds']<.5 and not dec['nonincreasing_video_timestamps']
verify(p)
lib=BroadcastLibrary(d,folder/'recordings'/'验收','重连')
lib.new_recorder()
for i in range(2):
    part=lib.group/f'test{i}.mp4'
    shutil.copyfile(p,part)
    lib.add_parts([part])
out=lib.finish()
assert len(out)==1 and out[0].is_file()
verify(out[0])
print('passed')
