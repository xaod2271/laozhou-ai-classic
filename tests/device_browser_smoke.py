"""Product frontend in real headless Chromium with local fake microphone, cloud and deterministic playback."""
from contextlib import redirect_stdout
from io import StringIO

import browser_meeting_smoke as browser

device_setup = r"""
const sim = {streams:0, sockets:0, stopped:0, submitted:[], sources:[], online:true, echo:true, fetches:[]};
const reply = data=>new Response(JSON.stringify(data));
const baseFetch = window.fetch;
const silence = btoa("\0".repeat(4800));
const emit = value => new TextEncoder().encode(JSON.stringify(value)+"\n");
window.fetch = async (raw, opts = {}) => {
  const path = new URL(raw,location.href).pathname;
  sim.fetches.push(path);
  if (path === "/api/device/status") return reply({device:true,renderer:"audio"});
  if (path !== "/api/meeting/chat-stream") return baseFetch(raw,opts);
  if (sim.restart) {
    sim.restart = false;
    fixture.visit++;
    return new Response(JSON.stringify({detail:"请重新开启本机会面"}),{status:403});
  }
  const message = JSON.parse(opts.body).message;
  sim.submitted.push(message);
  const body = new ReadableStream({start(controller) {
    const push = event=>controller.enqueue(emit(event));
    push({type:"sentence",text:"测试语音"});
    push({type:"caption",index:1,cues:[{end:0.06,text:"测试"},{end:0.17,text:"语音"}]});
    push({type:"pcm",rate:24000,index:1,data:silence});
    if (message === "打断测试") {
      opts.signal.addEventListener("abort",()=>{
        sim.abortObserved = true;
        controller.close();
      },{once:true});
      return;
    }
    push({type:"pcm",rate:24000,index:1,data:silence});
    push({type:"audio",index:1,through:1,pcm_complete:true,duration:0.2,audio_url:"/private-voice.wav"});
    if (message === "两组语音") {
      push({type:"sentence",text:"第二组"});
      push({type:"pcm",rate:24000,index:2,data:silence});
      push({type:"audio",index:2,through:2,pcm_complete:true,duration:0.1,audio_url:"/second.wav"});
    }
    push({type:"done"});
    controller.close();
  }});
  return new Response(body);
};
Object.defineProperty(navigator,"onLine",{get:()=>sim.online});
navigator.mediaDevices.getUserMedia = async ({audio})=>{
  if (!audio.echoCancellation || !audio.noiseSuppression) throw Error("AEC/NS constraints missing");
  const track = new EventTarget();
  track.getSettings = ()=>({echoCancellation:sim.echo});
  track.stop = ()=>{sim.stopped++};
  sim.streams++;
  return {getAudioTracks:()=>[track],getTracks:()=>[track]};
};
class FakeContext {
  constructor(){this.state="running";this.destination={};this.audioWorklet={addModule:async()=>{}};}
  get currentTime(){return performance.now()/1000;}
  resume(){return Promise.resolve();}
  close(){this.state="closed";return Promise.resolve();}
  createMediaStreamSource(){return {connect:n=>n,disconnect(){}};}
  createAnalyser(){return {connect:n=>n,disconnect(){}};}
  createMediaElementSource(){return {connect:n=>n};}
  createBuffer(ch,n,r){return {length:n,duration:n/r,getChannelData:()=>new Float32Array(n)};}
  createBufferSource(){
    const ctx=this;
    const node={connect(){},disconnect(){},
      start(at){ this.at=at;this.timer=setTimeout(()=>this.onended?.(),1000*(at-ctx.currentTime+this.buffer.duration)); },
      stop(){this.cancelled=true;clearTimeout(this.timer);}
    };
    sim.sources.push(node);
    return node;
  }
}
window.AudioContext=FakeContext;
window.AudioWorkletNode=class { constructor(){ sim.worklet=this; this.port={postMessage:()=>queueMicrotask(()=>this.port.onmessage({data:"flushed"}))}; }
  connect(node){return node;} disconnect() {} };
window.WebSocket=class { static OPEN=1; static CLOSING=2;constructor(){ this.readyState=1;sim.sockets++;queueMicrotask(()=>this.onmessage?.({data:'{"type":"ready"}'}));}
  send(x){if (typeof x==="string" && JSON.parse(x).type==="finish")queueMicrotask(()=>this.onmessage?.({data:'{"type":"final","text":"语音测试"}'}));}
  close(){this.readyState=3;this.onclose?.();}};
"""
device_checks = r"""
import {DevicePcm} from "./device-pcm.js";
const el=id=>document.getElementById(id);
const wait=ms=>new Promise(r=>setTimeout(r,ms));
const until=async(fn,label)=>{document.body.dataset.check=label;for(let i=0;i<95;i++){if(fn())return;await wait(15);}throw Error(label);};
const check=(b,m)=>{if(!b)throw Error(m);};
const say=(v,n)=>{for(let i=0;i<n;i++)sim.worklet.port.onmessage({data:new Int16Array(1600).fill(v).buffer});};
const typed=m=>{el("message").value=m;el("chat-form").requestSubmit();};
(async()=>{
  await until(()=>!el("hands-free").hidden && !el("send").disabled,"device guest initialized");
  check(sim.streams===0 && sim.sockets===0,"microphone started without opt-in");
  el("hands-free").click();
  check(!el("voice-consent").hidden && sim.streams===0,"microphone started before informed consent");
  el("decline-voice").click();
  check(el("voice-consent").hidden && sim.streams===0,"declining still opened microphone");
  el("hands-free").click();el("allow-voice").click();
  await until(()=>sim.worklet,"continuous capture armed");
  say(0,100);
  check(!sim.sockets && sim.streams===1 && !sim.stopped,"idle sound leaked or stopped listening");
  say(2800,4); say(0,13);
  await until(()=>sim.submitted.length===1 && sim.streams===1,"utterance submitted and rearmed");
  await until(()=>el("speak-reply").textContent.includes("重播") && !el("speak-reply").disabled,"stream drained");
  check(sim.sources.length===2,"PCM missing or replayed");
  check(Math.abs(sim.sources[1].at-sim.sources[0].at-0.1)<0.001,"PCM packets did not join at sample boundary");
  check(window.zhouDeviceMetrics.some(m=>m.outcome==="completed" && m.voice_end_to_playback_ms>0 && m.pcm_underruns===0),"completed device timing data missing");
  check(!sim.fetches.includes("/private-voice.wav") && !el("player").src.includes("private-voice"),"automatically replayed WAV");
  check(el("history").textContent.includes("测试语音"),"spoken text did not finalize");
  typed("打断测试");
  await until(()=>sim.sources.length===3,"interruptible source scheduled");
  say(4500,1);
  check(!sim.abortObserved,"transient noise triggered interruption");
  say(4500,3);
  check(sim.abortObserved && sim.sources[2].cancelled,"speech did not abort audio and fetch");
  say(0,13);
  await until(()=>sim.submitted.length===3 && sim.streams===1,"barge-in became one new turn");
  el("hands-free").click();
  check(sim.stopped===sim.streams && el("hands-free").getAttribute("aria-pressed")==="false","disable leaked microphone");
  // An unavailable AEC path suppresses automatic barge-in, even at high levels.
  sim.echo=false;
  el("hands-free").click();el("allow-voice").click();
  await until(()=>sim.streams===2,"capture reopened");
  typed("打断测试");
  await until(()=>sim.sources.filter(s=>s.at).length>=6,"AEC guard playback");
  const sockets=sim.sockets;
  say(12000,10);
  check(sim.sockets===sockets,"unprocessed speaker echo uploaded as new speech");
  sim.online=false;window.dispatchEvent(new Event("offline"));
  check(sim.stopped===2 && el("status").textContent.includes("网络已断开"),"offline leaked microphone or missing feedback");
  sim.online=true;window.dispatchEvent(new Event("online"));
  await until(()=>sim.streams===3 && el("hands-free").getAttribute("aria-pressed")==="true","same-visit voice consent did not resume after reconnect");
  sim.online=false;window.dispatchEvent(new Event("offline"));
  el("hands-free").click(); // Revoke pending resumption while offline.
  sim.online=true;window.dispatchEvent(new Event("online"));
  check(el("status").textContent.includes("网络已恢复") && sim.streams===3 && !el("hands-free").disabled,"network restoration or explicit revocation");
  const before=sim.sources.length;
  typed("两组语音");
  await until(()=>sim.sources.length===before+3,"two groups scheduled early");
  const [a,b,c]=sim.sources.slice(before);
  check(Math.abs(c.at - b.at - b.buffer.duration)<0.001,"gratuitous gap between two completed TTS groups");
  await until(()=>el("history").textContent.includes("测试语音第二组"),"both groups heard, in order");
  const queued=sim.sources.length;
  typed("两组语音");
  await until(()=>sim.sources.length===queued+3,"two cancellable groups scheduled");
  typed("替换旧回复");
  check(sim.sources.slice(queued,queued+3).every(node=>node.cancelled),"interrupt left queued audio in the next group");
  await until(()=>el("history").textContent.includes("替换旧回复") && !el("speak-reply").disabled,"last reply finished");
  sim.restart=true;
  typed("测试服务重启");
  await until(()=>!el("history").textContent && !el("send").disabled,"stale backend service clears identity and starts a fresh guest");
  // Chromium actually renders these two source buffers in an OfflineAudioContext.
  // Use the same scheduler with an already-unlocked view; the offline engine starts at startRendering().
  const native = new OfflineAudioContext(1, 9600, 24000);
  const context = {state:"running", destination:native.destination, get currentTime(){return native.currentTime;},
    createBuffer:(...args)=>native.createBuffer(...args), createBufferSource:()=>native.createBufferSource(),
    createAnalyser:()=>native.createAnalyser()};
  const pcm = new DevicePcm(context, 24000, new AbortController().signal);
  pcm.append(btoa(String.fromCharCode(0,32).repeat(2400)));
  const finished = pcm.play(()=>{},()=>{});
  pcm.append(btoa(String.fromCharCode(0,192).repeat(2400)));
  pcm.finish();
  const samples = (await native.startRendering()).getChannelData(0);
  const first = samples.findIndex(value=>value>.24);
  check(first>=0 && samples[first+2399]===0.25 && samples[first+2400]===-0.5 && samples[first+4799]===-0.5,
    "offline engine inserted a gap or decoded PCM incorrectly");
  check(Math.abs((await finished)-0.2)<0.001,"played sample count incorrect");
  document.body.dataset.testResult="PASS";
})().catch(e=>{document.body.dataset.testResult="FAIL: "+e.message;});
"""

if __name__ == "__main__":
    browser.SETUP += device_setup
    browser.ASSERTIONS = device_checks
    with redirect_stdout(StringIO()):
        browser.run()
    print("PASS device product controls, sample-aligned packets/groups and queued group cancellation, hands-free turn taking, interruption, AEC guard, offline/recovery track release and offline Web Audio rendering (synthetic I/O)")
