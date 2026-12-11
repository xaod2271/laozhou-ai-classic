// Measure the foreground production window itself. Keep samples on loopback.
if (new URLSearchParams(location.search).get("device") === "1") {
  const video = document.querySelector("#idle");
  let last;
  const quality = () => video?.getVideoPlaybackQuality?.();
  const send = (value) => fetch("/api/device/display", {
    method:"POST", credentials:"same-origin", headers:{"Content-Type":"application/json"},
    body:JSON.stringify({...value, width:innerWidth, height:innerHeight,
      page_ms:Math.round(performance.now())})
  }).catch(() => {});
  function reset() {
    last = null;
    if (document.hidden || !quality()) return;
    last = {stamp:performance.now(), quality:quality()};
    void send({stage:"visible", window_ms:0, total:0, dropped:0});
  }
  function sample() {
    if (!last || document.hidden) return;
    const stamp = performance.now(), q = quality();
    if (!q) return;
    const elapsed = Math.round(stamp - last.stamp);
    const total = q.totalVideoFrames - last.quality.totalVideoFrames;
    const dropped = q.droppedVideoFrames - last.quality.droppedVideoFrames;
    if (elapsed > 0 && elapsed <= 300000 && total >= 0 && dropped >= 0)
      void send({stage:"playing", window_ms:elapsed, total, dropped});
    last = {stamp, quality:q};
  }
  if (video && video.requestVideoFrameCallback) video.requestVideoFrameCallback(reset);
  else video?.addEventListener("playing", reset, {once:true});
  document.addEventListener("visibilitychange", reset);
  setInterval(sample, 15000);
}
