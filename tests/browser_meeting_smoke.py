"""Exercise the actual phone and meeting controls in headless Chrome using synthetic camera and API responses."""
import os
import shutil
import subprocess
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BROWSER = (os.environ.get("CHROME_BIN") or shutil.which("chromium") or
           "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")
SETUP = r"""
const fixture = {visit:41, phase:"guest", name:"", event:null, calls:[], cameras:0, frames:0,
                 expectedToken:"fresh", nextPhase:null, memories:[], mediaStopped:false};
const state = () => ({visit:fixture.visit, phase:fixture.phase, name:fixture.name, event:fixture.event,
  capture_token:fixture.phase === "enrolling" ? fixture.expectedToken : null});
const track = new EventTarget();
track.stop = () => { fixture.mediaStopped = true; };
Object.defineProperty(navigator, "mediaDevices", {value:{ getUserMedia:async () => {
  fixture.cameras++;
  return {getTracks:() => [track], getVideoTracks:() => [track]};
}}});
Object.defineProperties(HTMLVideoElement.prototype,{
  videoWidth:{get:()=>640}, videoHeight:{get:()=>480},
  srcObject:{get(){return this.stream;},set(v){this.stream=v;}}
});
HTMLMediaElement.prototype.play = async () => {};
HTMLMediaElement.prototype.pause = HTMLMediaElement.prototype.load = () => {};
HTMLCanvasElement.prototype.toBlob = function(fn){ fn(new Blob(["synthetic-fixture"],{type:"image/jpeg"})); };
CanvasRenderingContext2D.prototype.drawImage = () => {};
window.fetch = async (raw, opts={}) => {
  const url = new URL(raw,location.href), path=url.pathname, method=opts.method || "GET";
  const json = typeof opts.body === "string" ? JSON.parse(opts.body) : {};
  fixture.calls.push([path,method]);
  const rep = value=>new Response(JSON.stringify(value),{headers:{"Content-Type":"application/json"}});
  if (path === "/api/meeting/start") return rep(state());
  if (path === "/api/meeting/stop") { fixture.phase="guest"; fixture.event=null; ++fixture.visit; return rep(state()); }
  if (path === "/api/meeting/frame") {
    await new Promise(r=>setTimeout(r,35));
    if (Number(url.searchParams.get("visit"))!==fixture.visit) return new Response("stale frame",{status:409});
    fixture.frames++;
    if (fixture.nextPhase) { fixture.phase=fixture.nextPhase; fixture.name=""; ++fixture.visit; fixture.nextPhase=null; fixture.event=null; }
    else if (fixture.phase === "guest" && !fixture.declined) {fixture.phase="ask_name"; fixture.event="ask"; ++fixture.visit;}
    else if (fixture.phase === "enrolling" && url.searchParams.get("capture_token") === fixture.expectedToken) {
      fixture.phase="known"; fixture.event="enrolled"; ++fixture.visit;
    }
    return rep(state());
  }
  if (path === "/api/meeting/name") { fixture.name=json.name; fixture.phase="consent"; fixture.event="ask-consent"; return rep(state()); }
  if (path === "/api/meeting/consent") { fixture.phase=json.agree ? "enrolling":"guest"; fixture.declined=!json.agree; fixture.event=null; return rep(state()); }
  if (path === "/api/meeting/remember") {
    fixture.memories=[{memory_id:"memo-1",question:"我在练陶笛",answer:"还在练吗？",created_at:"2026-11-24T12:00:00",summary:"练陶笛"}];
    return rep({ok:true});
  }
  if (path.startsWith("/api/meeting/memories/") && method === "PATCH") {
    await new Promise(r=>setTimeout(r,420));
    fixture.memories[0] = {...fixture.memories[0],question:json.question,summary:json.question};
    ++fixture.visit; fixture.event=null;
    return rep(state());
  }
  if (path === "/api/meeting/memories" && method === "DELETE") {
    fixture.memories = []; ++fixture.visit; fixture.event=null;
    return rep(state());
  }
  if (path === "/api/meeting/profile") {
    if (+url.searchParams.get("visit") !== fixture.visit) return new Response("stale visit",{status:409});
    const older = {memory_id:"older",question:"旧话题",answer:"旧回答",created_at:"2025-01-01T12:00:00"};
    const byDay = url.searchParams.get("day");
    return rep({name:fixture.name,memories:byDay==="2025-01-01"?[older]:fixture.memories,
      days:[...(fixture.memories.length?[{day:"2026-11-24",count:1}]:[]),{day:"2025-01-01",count:1}]});
  }
  if (path === "/api/meeting/chat-stream") {
    fixture.event=null;
    return new Response('{"type":"sentence","text":"'+(json.event ? "见面问候":"只属于本次会面的回复")+'"}\n{"type":"done"}\n');
  }
  if (path.startsWith("/api/meeting/turns/")) return rep({ok:true});
  return new Response("fixture disabled", {status:404});
};
"""
ASSERTIONS = r"""
const el=id=>document.getElementById(id);
const until=async f=>{ for(let i=0;i<80;i++){if (f()) return;await new Promise(r=>setTimeout(r,25));} throw Error("timed out at "+document.body.dataset.check); };
const check=(c,m)=>{ if(!c) throw Error(m); };
(async()=>{
  document.body.dataset.check="initial guest";
  await until(()=>!el("camera-toggle").disabled);
  check(!fixture.cameras && !fixture.frames,"camera accessed on load");
  check(el("memory-toggle").hidden,"guest saw account management");
  document.body.dataset.check="unknown visitor";
  el("camera-toggle").click();
  await until(()=>!el("visitor-form").hidden);
  check(fixture.cameras===1 && fixture.phase==="ask_name","missing visitor arrival");
  el("visitor-name").value="阿梅"; el("visitor-form").requestSubmit();
  await until(()=>!el("face-consent").hidden);
  check(fixture.phase==="consent","registered before consent");
  document.body.dataset.check="consent and fresh frame";
  el("allow-face").click();
  await until(()=>fixture.phase==="known" && !el("memory-toggle").hidden);
  document.body.dataset.check="explicit save";
  el("secret-toggle").click();
  el("message").value="我在练陶笛"; el("chat-form").requestSubmit();
  await until(()=>!el("keep-turn").hidden);
  check(!fixture.memories.length,"conversation stored without approval");
  if(el("secret-phone").hidden) el("secret-toggle").click();
  el("keep-turn").click();
  await until(()=>fixture.memories.length);
  el("memory-toggle").click();
  await until(()=>el("memory-turns").textContent.includes("练陶笛"));
  document.body.dataset.check="older date lookup";
  const day=el("memory-day");
  day.value="2025-01-01"; day.dispatchEvent(new Event("change"));
  await until(()=>el("memory-turns").textContent.includes("旧话题"));
  day.value="2026-11-24"; day.dispatchEvent(new Event("change"));
  await until(()=>el("memory-turns").textContent.includes("练陶笛"));
  document.body.dataset.check="edit rotates visit during scanning";
  el("memory-turns").querySelector("button").click();
  el("memory-turns").querySelector("textarea").value="准备练古琴";
  el("memory-turns").querySelector("form").requestSubmit();
  await until(()=>el("memory-turns").textContent.includes("准备练古琴") && !el("memory-turns").querySelector("textarea"));
  document.body.dataset.check="day deletion rotates visit";
  el("memory-clear-day").click();el("memory-delete").click();
  await until(()=>!fixture.memories.length && el("memory-turns").textContent.includes("旧话题"));
  check(!fixture.mediaStopped,"identity mutation caused camera to shut down");
  document.body.dataset.check="visitor change privacy";
  fixture.nextPhase="multiple";
  await until(()=>el("memory-toggle").hidden && !el("history").textContent && !el("memory-turns").textContent);
  check(el("memory-panel").hidden && !el("profile-name").value,"profile still exposed");
  check(el("speech-bubble").hidden && el("speak-reply").hidden,"private reply still playing");
  document.body.dataset.check="camera shutdown";
  el("camera-toggle").click();
  await until(()=>fixture.mediaStopped && !el("send").disabled);
  check(!fixture.calls.some(([p])=>p==="/api/history" || p==="/api/chat-stream" || p.startsWith("/api/memory/days")),"legacy route used");
  document.body.dataset.testResult="PASS";
})().catch(e=>{document.body.dataset.testResult="FAIL: "+e.message;});
"""


def run():
    with tempfile.TemporaryDirectory() as directory:
        tmp = Path(directory)
        src = ROOT / "frontend"
        for script in (src / "js").glob("*.js"):
            text = script.read_text().replace('from "/', 'from "./').replace('import("/', 'import("./')
            (tmp / script.name).write_text(text)
        html = (src / "index.html").read_text().replace('src="/scene-controls.js"', 'src="./scene-controls.js"')
        html = html.replace('src="/chat-ui.js"', 'src="./chat-ui.js"')
        html = html.replace("</head>", "<script>"+SETUP+"</script></head>")
        html = html.replace("</body>", '<script type="module">'+ASSERTIONS+"</script></body>")
        (tmp/"index.html").write_text(html)
        opts = ["--headless", "--disable-gpu", "--disable-background-networking", "--disable-sync",
                "--disable-extensions", "--disable-default-apps", "--no-first-run", "--no-default-browser-check",
                "--host-resolver-rules=MAP * ~NOTFOUND", "--allow-file-access-from-files",
                "--user-data-dir="+str(tmp/"browser"), "--virtual-time-budget=12000", "--dump-dom"]
        proc = subprocess.run([BROWSER, *opts, (tmp/"index.html").as_uri()], capture_output=True, timeout=35, text=True)
        lines = [line.strip() for line in proc.stdout.splitlines() if line.startswith("<body")]
        if proc.returncode or not lines or 'data-test-result="PASS"' not in lines[0]:
            raise RuntimeError((lines or ["No rendered document"])[0] + "\n" + proc.stderr[-1000:])
        print("PASS browser: opt-in, named consent, fresh capture, scoped reply, explicit memory, older dates, edit/delete visit rotation, visit cleanup, camera release")


if __name__ == "__main__":
    run()
