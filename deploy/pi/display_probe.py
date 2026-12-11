#!/usr/bin/env python3
"""Measure the Pi's visible Chromium video loop, with optional production mouth motion.

Only serves the supplied public character assets on an ephemeral loopback port.
An isolated browser profile, process group and HTTP server are removed on exit.
"""
import argparse
import functools
import json
import mimetypes
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

HTML = """<!doctype html><meta charset=utf-8><title>老周 · 本地显示测量</title>
<style>*{box-sizing:border-box;cursor:none}body{margin:0;background:#241f1c;color:white;font:16px system-ui}
video{display:block;width:100vw;height:100vh;object-fit:cover}output{position:fixed;bottom:9px;left:9px;z-index:2;background:#212121bb;padding:6px 12px;border-radius:6px}</style>
<video autoplay loop muted playsinline src="/idle.mp4"></video><output>本地显示测试 · 正在预热</output>
<script type=module>
const cfg = CONFIG;
const v=document.querySelector('video'), out=document.querySelector('output');
const post=async value=>{await fetch('/report',{method:'POST',body:JSON.stringify(value)});};
const sleep=ms=>new Promise(r=>setTimeout(r,ms));
try {
 await post({type:'opened',visibility:document.visibilityState});
 await Promise.race([v.play(), sleep(15000).then(()=>{throw Error('video start timed out')})]);
 const deadline=performance.now()+15000;
 while ((!v.videoWidth || !v.currentTime) && performance.now()<deadline) await sleep(100);
 if (!v.videoWidth || !v.currentTime) throw Error('video failed to advance');
 await post({type:'playing',width:v.videoWidth,height:v.videoHeight});
 let mouth;
 if(cfg.mouthAfter!==null) mouth=(await import('/device-mouth.js')).attachDeviceMouth(v);
 await sleep(2000);
 let hidden=document.hidden ? 1:0, hiddenTime=0, hideAt=document.hidden?performance.now():0;
 document.addEventListener('visibilitychange',()=>{if(document.hidden){hidden++;hideAt=performance.now();}
   else if(hideAt){hiddenTime+=performance.now()-hideAt;hideAt=0;}});
 const quality=()=>{const q=v.getVideoPlaybackQuality();return [performance.now(),q.totalVideoFrames,q.droppedVideoFrames];};
 const start=quality(), summed={idle:[0,0,0],mouth:[0,0,0]};
 let previous=start,lastSecond=0, withMouth=false, motion=null, motionTicks=0, motionVisible=0;
 const beginMouth=()=>{
   // Use the real Web Audio analyser + product compositor with a synthesized, inaudible signal.
   const ctx=new AudioContext(), osc=ctx.createOscillator(), gain=ctx.createGain();
   const analyser=ctx.createAnalyser(), muted=ctx.createGain(); muted.gain.value=0;
   osc.type='sawtooth';osc.frequency.value=390;gain.gain.value=.18;
   osc.connect(gain).connect(analyser).connect(muted).connect(ctx.destination);osc.start();
   void ctx.resume();mouth.bind(analyser);
   motion=setInterval(()=>{const t=ctx.currentTime; gain.gain.setTargetAtTime(.04+.17*(1+Math.sin(5*t))/2,t,.03);
     osc.frequency.setTargetAtTime(250+240*(1+Math.sin(3*t))/2,t,.03);motionTicks++;
     if(document.querySelector('canvas')?.style.display==='block')motionVisible++;
   },160);
 };
 if(cfg.mouthAfter===0){withMouth=true;beginMouth();}
 while(lastSecond<cfg.seconds) {
   const end=Math.min(lastSecond+cfg.interval,cfg.seconds,
       !withMouth && cfg.mouthAfter!==null ? cfg.mouthAfter : Infinity);
   await sleep(Math.max(0,start[0]+end*1000-performance.now()));
   const now=quality(), phase=withMouth?'mouth':'idle', q=summed[phase];
   const d=now.map((n,i)=>n-previous[i]);for(let i=0;i<3;i++)q[i]+=d[i];
   const delta={seconds:d[0]/1000,total:d[1],dropped:d[2],display_fps:(d[1]-d[2])/(d[0]/1000)};
   const cumulative={seconds:q[0]/1000,total:q[1],dropped:q[2],display_fps:(q[1]-q[2])/(q[0]/1000)};
   out.textContent=(withMouth?'合成口型':'本地待机')+' · '+end+' 秒 · '+cumulative.display_fps.toFixed(1)+' fps';
   await post({type:'sample',elapsed:end,phase,delta,cumulative,visibility_changes_to_hidden:hidden,
      hidden_ms:hiddenTime+(hideAt?performance.now()-hideAt:0),mouth_samples:motionTicks,mouth_visible:motionVisible,
      browser_size:[innerWidth,innerHeight],decoded_size:[v.videoWidth,v.videoHeight]});
   lastSecond=end;previous=now;
   if(!withMouth && cfg.mouthAfter===end && end<cfg.seconds){withMouth=true;beginMouth();}
 }
 clearInterval(motion);mouth?.stop();await post({type:'finished'});
} catch(e){await post({type:'error',message:String(e)});}
</script>"""


def cpu_ticks():
    fields = [int(s) for s in Path("/proc/stat").read_text().splitlines()[0].split()[1:9]]
    return sum(fields), fields[3] + fields[4]


def device_stats(previous=None):
    total, idle = cpu_ticks()
    mem = {}
    for line in Path("/proc/meminfo").read_text().splitlines():
        name, value = line.split(":", 1)
        if name in ("MemTotal", "MemAvailable", "SwapFree", "SwapTotal"):
            mem[name] = int(value.split()[0]) // 1024
    result = {"mem_available_mib": mem["MemAvailable"], "swap_used_mib": mem["SwapTotal"] - mem["SwapFree"],
              "load_1m": os.getloadavg()[0]}
    if previous:
        total_delta = total - previous[0]
        if total_delta > 0:
            result["system_cpu_pct"] = round(100 * (1 - (idle - previous[1]) / total_delta), 1)
    temp = Path("/sys/class/thermal/thermal_zone0/temp")
    if temp.is_file():
        result["temp_c"] = int(temp.read_text()) / 1000
    command = shutil.which("vcgencmd")
    if command:
        proc = subprocess.run([command, "get_throttled"], capture_output=True, timeout=4, text=True)
        result["throttled"] = proc.stdout.strip()
    return result


class ProbeHandler(BaseHTTPRequestHandler):
    def __init__(self, *args, page, files, done, **kwargs):
        self.page, self.files, self.done = page, files, done
        super().__init__(*args, **kwargs)

    def log_message(self, *args):
        pass

    def do_GET(self):
        path = urlsplit(self.path).path
        if path == "/":
            print(json.dumps({"type":"navigation"}),flush=True)
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Security-Policy", "default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'unsafe-inline'; connect-src 'self'; media-src 'self'; img-src 'self'")
            self.send_header("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
            self.end_headers()
            self.wfile.write(self.page)
            return
        asset = self.files.get(path)
        if not asset:
            self.send_error(404)
            return
        size = asset.stat().st_size
        start, end = 0, size - 1
        span = self.headers.get("Range")
        if span:
            match = re.fullmatch(r"bytes=(\d+)-(\d*)", span)
            if not match:
                self.send_error(416)
                return
            start = int(match[1])
            end = min(int(match[2]), end) if match[2] else end
            if start > end:
                self.send_error(416)
                return
        self.send_response(206 if span else 200)
        self.send_header("Content-Type", mimetypes.guess_type(str(asset))[0] or "application/octet-stream")
        self.send_header("Accept-Ranges", "bytes")
        if span:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.send_header("Content-Length", str(end-start+1))
        self.end_headers()
        with asset.open("rb") as data:
            data.seek(start)
            remaining = end - start + 1
            try:
                while remaining:
                    block = data.read(min(remaining, 131072))
                    if not block:
                        break
                    self.wfile.write(block)
                    remaining -= len(block)
            except (BrokenPipeError, ConnectionResetError):
                pass

    def do_POST(self):
        if self.path != "/report" or self.headers.get("Origin") != self.server.origin:
            self.send_error(403)
            return
        size = int(self.headers.get("Content-Length", 0))
        if not 0 < size <= 8192:
            self.send_error(400)
            return
        data = json.loads(self.rfile.read(size))
        self.server.last_report_at = time.monotonic()
        if data["type"] == "sample":
            data["device"] = device_stats(self.server.last_cpu_ticks)
            self.server.last_cpu_ticks = cpu_ticks()
        print(json.dumps(data, ensure_ascii=False), flush=True)
        self.send_response(204)
        self.end_headers()
        if data["type"] in ("finished", "error"):
            self.server.ok = data["type"] == "finished"
            self.done.set()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--video", type=Path, required=True)
    parser.add_argument("--mouth-module", type=Path)
    parser.add_argument("--mouth-after", type=int, default=60)
    parser.add_argument("--seconds", type=int, default=660)
    parser.add_argument("--interval", type=int, default=60)
    args = parser.parse_args()
    if args.seconds < 1 or args.interval < 1 or args.mouth_after < 0:
        parser.error("Durations must be positive; mouth onset may be zero.")
    files = {"/idle.mp4": args.video}
    if args.mouth_module:
        files.update({"/device-mouth.js": args.mouth_module, "/device/avatar/mouth.png": args.video.parent / "mouth.png",
                      "/device/avatar/track.json": args.video.parent / "track.json"})
    if not all(p.is_file() for p in files.values()):
        parser.error("Missing display asset")
    cfg = dict(seconds=args.seconds, interval=args.interval, mouthAfter=args.mouth_after if args.mouth_module else None)
    done = threading.Event()
    handler = functools.partial(ProbeHandler, page=HTML.replace("CONFIG",json.dumps(cfg)).encode(), files=files, done=done)
    with tempfile.TemporaryDirectory(prefix="laozhou-display-") as profile, ThreadingHTTPServer(("127.0.0.1",0),handler) as server:
        server.origin = "http://127.0.0.1:"+str(server.server_port)
        server.last_report_at = time.monotonic()
        server.ok = False
        server.last_cpu_ticks = cpu_ticks()
        threading.Thread(target=server.serve_forever, daemon=True).start()
        env = os.environ.copy()
        env.setdefault("XDG_RUNTIME_DIR", "/run/user/"+str(os.getuid()))
        env.setdefault("WAYLAND_DISPLAY", "wayland-0")
        cmd = ["chromium", "--user-data-dir="+profile, "--ozone-platform=wayland", "--no-first-run",
               "--no-default-browser-check", "--disable-background-networking", "--disable-extensions",
               "--disable-sync", "--no-proxy-server", "--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1, EXCLUDE localhost", "--kiosk",
               "--password-store=basic", "--noerrdialogs", "--autoplay-policy=no-user-gesture-required", "--app="+server.origin]
        print(json.dumps({"type":"start","configuration":cfg,"device":device_stats()}), flush=True)
        proc = subprocess.Popen(cmd, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL, start_new_session=True)
        try:
            end = time.monotonic() + args.seconds + 60
            while not done.wait(1) and time.monotonic() < end and proc.poll() is None:
                if time.monotonic() - server.last_report_at > max(args.interval+25,45):
                    print(json.dumps({"type":"error","message":"No local browser heartbeat"}),flush=True)
                    break
        finally:
            if proc.poll() is None:
                os.killpg(proc.pid, signal.SIGTERM)
                try:
                    proc.wait(8)
                except subprocess.TimeoutExpired:
                    os.killpg(proc.pid, signal.SIGKILL)
                    proc.wait(3)
            server.shutdown()
        return 0 if server.ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
