// Poses and landmarks come from the same performer's footage. Keep decoding the
// base video through every state; animate only this small transparent region.
export function attachDeviceMouth(video) {
  const canvas = document.createElement("canvas");
  canvas.setAttribute("aria-hidden", "true");
  Object.assign(canvas.style, {
    position: "absolute", pointerEvents: "none", zIndex: "1", display: "none",
    transformOrigin: "center", left: "0", top: "0"
  });
  video.after(canvas);
  const ctx = canvas.getContext("2d");
  const atlas = new Image();
  atlas.src = "/device/avatar/mouth.png";
  let track;
  const ready = Promise.all([
    fetch("/device/avatar/track.json").then(response => {
      if (!response.ok) throw new Error("Mouth tracking unavailable");
      return response.json();
    }), atlas.decode()
  ]).then(([data]) => {
    if (data.poses !== 6 || !data.frames?.length ||
        atlas.naturalWidth !== data.poses * data.patchWidth ||
        atlas.naturalHeight !== data.patchHeight) throw new Error("Invalid mouth atlas");
    canvas.width = data.patchWidth;
    canvas.height = data.patchHeight;
    track = data;
  }).catch(() => {});
  let analyser, wave, bins, raf = 0, last = 0, opening = 0, opacity = 0;
  let shownPose = 0, oldPose = 0, transition = 0;

  function draw(now) {
    raf = requestAnimationFrame(draw);
    if (!track || !ctx || document.hidden || now - last < 29 ||
        video.videoWidth !== track.width || video.videoHeight !== track.height) return;
    const dt = Math.min(100, now - last);
    last = now;
    analyser.getFloatTimeDomainData(wave);
    analyser.getByteFrequencyData(bins);
    let energy = 0;
    for (const value of wave) energy += value * value;
    const rms = Math.sqrt(energy / wave.length);
    const target = Math.min(1, Math.max(0, (rms - 0.009) * 6.8));
    opening += (target - opening) * (1 - Math.exp(-dt / (target > opening ? 29 : 47)));
    opacity += ((rms > 0.008 ? 1 : 0) - opacity) * (1 - Math.exp(-dt / 48));
    if (opacity < 0.025) { canvas.style.display = "none"; return; }
    const hzPerBin = analyser.context.sampleRate / analyser.fftSize;
    const band = (a, b) => {
      const lo = Math.min(bins.length - 1, Math.ceil(a / hzPerBin));
      const hi = Math.min(bins.length, Math.max(lo + 1, Math.floor(b / hzPerBin)));
      let sum = 0;
      for (let i = lo; i < hi; i++) sum += bins[i];
      return sum / (hi - lo);
    };
    const mid = band(1100, 2600);
    const bass = band(260, 1000);
    const bright = band(3300, 6500);
    let pose = opening < .12 ? 0 : opening < .45 ? 1 : 2;
    if (opening > .13 && mid < bass * .63) pose = opening > .53 ? 5 : 3;
    if (bright > mid * 1.18 && bright > 65) pose = 4;
    if (pose !== shownPose) {
      oldPose = shownPose;
      shownPose = pose;
      transition = now;
    }
    const [x, y, width, angle] = track.frames[
      Math.floor(video.currentTime * track.fps) % track.frames.length
    ];
    const vw = video.clientWidth, vh = video.clientHeight;
    const scale = Math.max(vw / track.width, vh / track.height);
    const cx = x * scale + (vw - track.width * scale) / 2;
    const cy = y * scale + (vh - track.height * scale) / 2;
    const w = width * scale, h = w * canvas.height / canvas.width;
    canvas.style.width = w + "px";
    canvas.style.height = h + "px";
    canvas.style.transform = "translate(" + (cx - w/2) + "px," + (cy - h/2) +
                             "px) rotate(" + angle + "rad)";
    canvas.style.opacity = String(opacity);
    const mix = Math.min(1, (now - transition) / 45);
    const blit = (id) => ctx.drawImage(atlas, id * canvas.width, 0, canvas.width,
      canvas.height, 0, 0, canvas.width, canvas.height);
    ctx.clearRect(0, 0, canvas.width, canvas.height);
    ctx.globalAlpha = 1;
    if (mix < 1) blit(oldPose);
    ctx.globalAlpha = mix;
    blit(shownPose);
    ctx.globalAlpha = 1;
    canvas.style.display = "block";
  }

  function stop() {
    cancelAnimationFrame(raf);
    raf = 0; analyser = null; opening = 0; opacity = 0; shownPose = 0;
    canvas.style.display = "none";
  }

  return {
    bind(node) {
      if (!node || analyser === node) return;
      stop();
      analyser = node;
      wave = new Float32Array(node.fftSize);
      bins = new Uint8Array(node.frequencyBinCount);
      ready.then(() => { if (analyser === node && !raf && track) raf = requestAnimationFrame(draw); });
    },
    stop
  };
}
