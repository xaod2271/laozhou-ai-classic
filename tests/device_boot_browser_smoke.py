"""Exercise explicit local boot choices, fresh visit acquisition and guest isolation."""
from contextlib import redirect_stdout
from io import StringIO
import browser_meeting_smoke as browser
from device_browser_smoke import device_setup

setup = r"""
localStorage.setItem('zhou-device:auto-mic','1');
localStorage.setItem('zhou-device:auto-camera','1');
const micCapture = navigator.mediaDevices.getUserMedia;
navigator.mediaDevices.getUserMedia = async constraints => {
  if (constraints.audio) return micCapture(constraints);
  if (!constraints.video) throw Error('Unexpected capture request');
  sim.cameraCalls = (sim.cameraCalls || 0) + 1;
  track.getSettings = () => ({});
  return {getTracks:()=>[track],getVideoTracks:()=>[track]};
};
"""
checks = r"""
const el=id=>document.getElementById(id);
const until=async(f,m)=>{document.body.dataset.check=m;for(let n=0;n<160;n++){if(f())return;await new Promise(r=>setTimeout(r,25));}throw Error(m);};
const check=(b,m)=>{if(!b)throw Error(m);};
(async()=>{
 await until(()=>fixture.phase==="ask_name" && sim.streams===1,"fresh camera visit before voice capture");
 check(sim.cameraCalls===1 && !sim.sockets && el("boot-voice").checked && el("boot-camera").checked,"boot permissions or idle upload");
 check(el("hands-free").getAttribute("aria-pressed")==="true","missing live mic indicator");
 sim.online=false;window.dispatchEvent(new Event("offline"));
 fixture.nextPhase="multiple";
 await until(()=>fixture.phase==="multiple","visitor changed offline");
 sim.online=true;window.dispatchEvent(new Event("online"));
 await new Promise(r=>setTimeout(r,250));
 check(sim.streams===1 && el("hands-free").getAttribute("aria-pressed")==="false","old visit consent crossed visitors "+JSON.stringify({streams:sim.streams, live:el("hands-free").getAttribute("aria-pressed"),phase:fixture.phase}));
 el("boot-voice").click();el("boot-camera").click();
 await until(()=>fixture.mediaStopped && !el("camera-toggle").disabled && !el("send").disabled,"revoke camera and restore guest");
 check(!localStorage.getItem('zhou-device:auto-mic') && !localStorage.getItem('zhou-device:auto-camera'),"startup preference survived revocation");
 check(sim.streams===1 && sim.cameraCalls===1,"revoked device restarted");
 document.body.dataset.testResult="PASS";
})().catch(e=>document.body.dataset.testResult="FAIL: "+e.message);
"""
if __name__ == "__main__":
    browser.SETUP += device_setup + setup
    browser.ASSERTIONS = checks
    with redirect_stdout(StringIO()):
        browser.run()
    print("PASS opt-in boot camera and continuous voice, fresh identity, disconnected visitor change and revocation")
