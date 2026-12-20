from pathlib import Path
import sys, time, json
app = Path(sys.executable).parent.parent
sys.path.insert(0,str(app))
from recorder_app.runtime import setup_runtime
from studio_app.core import Studio
from studio_app.settings import Channel,Settings,load_settings
from studio_app.vlc_media import probe,run_worker,vlc_directory
from recorder_app.platforms import LiveInfo,StreamSource,DouyinProvider,ProbeError
import threading
from http.server import ThreadingHTTPServer,BaseHTTPRequestHandler

def run(live):
    setup_runtime(configure_dpi=False)
    name = ("online" if live else "loopback") + time.strftime("%H%M%S")
    work=Path(__file__).resolve().parent/"验证"/name
    work.mkdir()
    url="https://live.platform.example.invalid/example_room"
    fixture=Path(r'fixtures/example.ts')
    class Handler(BaseHTTPRequestHandler):
        def log_message(self,*args): pass
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type","video/MP2T")
            self.send_header("Content-Length",str(fixture.stat().st_size))
            self.end_headers()
            with fixture.open("rb") as f:
                try:
                    while block:=f.read(16384):
                        self.wfile.write(block)
                        self.wfile.flush()
                        time.sleep(.12)
                except (BrokenPipeError,ConnectionResetError,ConnectionAbortedError):
                    pass
    class Provider:
        def probe(self,link):
            return LiveInfo(True,"本地测试",sources=[StreamSource(f"http://localhost:{srv.server_port}/fixture.ts",480,854)])
    if not live:
        srv=ThreadingHTTPServer(("localhost",0),Handler)
        srv.daemon_threads=True
        threading.Thread(target=srv.serve_forever,daemon=True).start()
    cfg=Settings(str(work/'recordings'),[Channel('实录测试' if live else '本地验收',url)])
    print("Installed version test:",name,"saved user channels, read only:",len(load_settings().channels),flush=True)
    studio=Studio(cfg,work/'config',provider_factory=None if live else Provider)
    ident=cfg.channels[0].id
    last=None
    begin=time.monotonic()
    try:
        studio.start(ident)
        while time.monotonic()-begin < (85 if live else 38):
            row=studio.snapshot()[0]
            if last!=row['state']:
                last=row['state']
                print(last, row['message'][:120] if last in ('retrying','error') else '',flush=True)
            if row['seconds']>= (23 if live else 11) or last in ('waiting','retrying','stopped','error'):break
            time.sleep(.25)
    finally:
        if studio.monitors.get(ident) and studio.monitors[ident].recorder:
            recorder=studio.monitors[ident].recorder
            recorder.metadata['preserve_original']=True
        studio.stop(ident)
        deadline=time.monotonic()+65
        while not studio.all_stopped() and time.monotonic()<deadline:
            studio.snapshot()
            time.sleep(.25)
        if not live:
            srv.shutdown()
            srv.server_close()
    row=studio.snapshot()[0]
    files=list((work/'recordings').glob('*/*.mp4'))
    print('stopped',studio.all_stopped(),row['state'],'files',len(files),flush=True)
    if len(files)!=1:
        print(row['message'][:120], flush=True)
        return 1
    p=files[0]
    info=probe(vlc_directory(),p)
    checks=run_worker(vlc_directory(),{"mode":"verify","input":str(p),"timeout":40},45)
    report={'mode':name,'metadata':info,'decoded':checks,'file':str(p)}
    print(json.dumps(report,ensure_ascii=False),flush=True)
    (work/'report.json').write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding='utf8')
    return 0 if (checks['decoded_video_frames']>0 and checks['rms_db']>-65 and not checks["video_gaps_over_half_second"] and not checks['nonincreasing_video_timestamps']) else 2

if __name__=='__main__':
    raise SystemExit(run('--live' in sys.argv))
