import subprocess as sp, pathlib, json,sys,collections,statistics
d=pathlib.Path(r'fixtures')
ff=pathlib.Path(r'vendor/ffmpeg')
def inspect(file):
  print(file.name)
  for i in ['v','a']:
    p=sp.run([str(ff/'ffprobe.exe'),'-v','error','-select_streams',i+':0','-show_entries','frame=best_effort_timestamp_time,pts_time,duration_time,nb_samples,key_frame,pict_type','-of','json',str(file)],stdout=sp.PIPE,stderr=sp.PIPE)
    data=json.loads(p.stdout)['frames'];errors=p.stderr.decode('utf-8','replace').splitlines()
    print(i,len(data),'errors',len(errors),collections.Counter([x.split('] ')[-1][:42] for x in errors]).most_common(5))
    time=[round(float(x['best_effort_timestamp_time']),6) for x in data if 'best_effort_timestamp_time' in x]
    print('timed',len(time),time[:3],time[-3:])
    diffs=[round(b-a,5) for a,b in zip(time,time[1:])]
    print("median",statistics.median(diffs),"max",max(diffs),'count >=100ms',sum(t>=.10 for t in diffs),'non++',sum(t<=0 for t in diffs))
    print('largest gaps',sorted(((dt,round(t-time[0],3)) for t,dt in zip(time,diffs) if dt>=0.08),reverse=True)[:16])
    if i=='v':
        print("fps by second", list(collections.Counter(int(t-time[0]) for t in time).values())[:45])
        print("intervals",collections.Counter(diffs).most_common(10))
        p=sp.run([str(ff/'ffmpeg.exe'),'-v','error','-i',str(file),'-an','-vf','scale=120:-2,format=gray','-fps_mode','passthrough','-f','framemd5','-'],capture_output=True)
        hs=[x.split(b',')[-1] for x in p.stdout.splitlines() if not x.startswith(b'#')]
        print('duplicate frames',len(hs)-len(set(hs)),len(hs))
if __name__=='__main__':
 for file in [pathlib.Path(f) for f in sys.argv[1:]] or [d/'original_copy.ts',d/'recovered_h264_aac.mp4',d/'automatic_repair_validation/damaged_session/part_00000.mp4']:
    inspect(file)
