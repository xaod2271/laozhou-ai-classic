// The cropped video supplies both the soundtrack and its frame presentation timestamps.
export function createRegionView(canvas) {
  if (!canvas || !HTMLVideoElement.prototype.requestVideoFrameCallback || !window.createImageBitmap) return null;
  const ctx = canvas.getContext("2d", {alpha:false});
  if (!ctx) return null;
  const lifetime = new AbortController();
  let bank, loading, priming, rebuilding, verified = false, slow = false;
  const aborted = () => new DOMException("已打断", "AbortError");
  canvas.frameCount = 0;
  canvas.misses = 0;

  async function getBank() {
    if (lifetime.signal.aborted) throw aborted();
    if (bank) return bank;
    loading ||= import("/zhou/body-frames.js").then(mod =>
      mod.createBodyFrames({signal:lifetime.signal})
    ).then(frames => {
      if (lifetime.signal.aborted) { frames.close(); throw aborted(); }
      bank = frames;
      if (canvas.width !== bank.width || canvas.height !== bank.height) {
        canvas.width = bank.width;
        canvas.height = bank.height;
      }
      return frames;
    }).finally(() => { loading = null; });
    return loading;
  }

  const warmCount = frames => frames?.stats.native ? 36 : 12;
  const headReady = () => !!bank && Array.from({length:warmCount(bank)}, (_, i) => bank.get(i)).every(Boolean);
  function prime() {
    if (slow || lifetime.signal.aborted || (verified && headReady())) return;
    if (!priming) priming = (async () => {
      const frames = await getBank();
      const start = performance.now();
      const count = warmCount(frames);
      await frames.prepare(0, count);
      // Measure total throughput of the parallel decoders, including local Range requests.
      if (!verified && performance.now() - start > count*1000 / frames.fps) {
        slow = true;
        frames.close();
        bank = null;
        return;
      }
      verified = true;
    })().catch(() => {}).finally(() => { priming = null; });
  }

  function validate(frames, region) {
    if (!region || ![region.x,region.y,region.width,region.height,region.first_frame].every(Number.isInteger)
        || region.full_width !== frames.width || region.full_height !== frames.height
        || region.frames_per_second !== frames.fps || region.loop_frames !== frames.count
        || region.x < 0 || region.y < 0 || region.width < 1 || region.height < 1
        || region.x + region.width > frames.width || region.y + region.height > frames.height
        || region.first_frame < 0 || region.first_frame >= frames.count) throw new Error("人物画面与口型尺寸不匹配");
  }

  async function prepare(region) {
    if (!verified || slow) throw new Error("高清人物画面尚未准备好");
    const frames = await getBank();
    validate(frames, region);
    await frames.prepare(region.first_frame, 8);
  }

  // The outer 16 pixels contain untouched body in every tracked shot. Blend
  // there to reconcile the browser HEVC and server H.264 color conversions.
  let patch, matte;
  function drawMouth(source, region) {
    const {width:w,height:h,x,y} = region;
    if (!patch || patch.canvas.width !== w || patch.canvas.height !== h) {
      const surface = document.createElement("canvas");
      surface.width = w; surface.height = h;
      patch = surface.getContext("2d");
      matte = document.createElement("canvas"); matte.width = w; matte.height = h;
      const mask = matte.getContext("2d");
      for (const axis of ["x","y"]) {
        const horizontal = axis === "x", span = horizontal ? w : h;
        const gradient = mask.createLinearGradient(0,0,horizontal ? w : 0,horizontal ? 0 : h);
        const inset = Math.min(16/span, 0.5);
        for (const [pos,alpha] of [[0,0],[inset,1],[1-inset,1],[1,0]]) {
          gradient.addColorStop(pos, "rgba(0,0,0,"+alpha+")");
        }
        if (!horizontal) mask.globalCompositeOperation = "destination-in";
        mask.fillStyle = gradient;
        mask.fillRect(0,0,w,h);
      }
    }
    patch.globalCompositeOperation = "copy";
    patch.drawImage(source,0,0);
    patch.globalCompositeOperation = "destination-in";
    patch.drawImage(matte,0,0);
    ctx.drawImage(patch.canvas,x,y);
  }
  function paint(source, region, mediaTime) {
    const frames = bank;
    if (!frames) throw new Error("人物画面不可用");
    const index = (region.first_frame + Math.round(mediaTime * frames.fps)) % frames.count;
    frames.prefetch(index);
    const image = frames.get(index);
    if (!image) { canvas.misses++; return false; }
    ctx.drawImage(image, 0, 0);
    drawMouth(source, region);
    canvas.bodyFrame = index;
    canvas.mediaTime = mediaTime;
    canvas.frameCount++;
    return true;
  }

  // Retry an evicted/failed Range request with the same source frame, once per recovery.
  async function recover(region, mediaTime, signal) {
    const index = (region.first_frame + Math.round(mediaTime * region.frames_per_second)) % region.loop_frames;
    const frames = await getBank();
    try {
      await frames.prepare(index, 8);
    } catch (error) {
      if (signal.aborted || lifetime.signal.aborted) throw aborted();
      if (!rebuilding) rebuilding = (async () => {
        frames.close();
        bank = null;
        const fresh = await getBank();
        validate(fresh, region);
        return fresh;
      })().finally(() => { rebuilding = null; });
      await (await rebuilding).prepare(index, 8);
    }
    if (signal.aborted) throw aborted();
  }

  function close() {
    lifetime.abort();
    bank?.close();
    bank = null;
    verified = false;
  }

  return {canvas, prime, prepare, paint, recover, close, get ready() { return verified && headReady(); }};
}
