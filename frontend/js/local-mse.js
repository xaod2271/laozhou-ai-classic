// The local encoder emits constrained-baseline AVC and AAC-LC in one fMP4.
const codec = 'video/mp4; codecs="avc1.42c028,mp4a.40.2"';

function update(buffer, signal, action) {
  return new Promise((resolve, reject) => {
    const cleanup = () => {
      buffer.removeEventListener('updateend', done);
      buffer.removeEventListener('error', fail);
      signal.removeEventListener('abort', fail);
    };
    const done = () => { cleanup(); resolve(); };
    const fail = () => { cleanup(); reject(new Error('媒体数据未能写入')); };
    if (signal.aborted) { fail(); return; }
    buffer.addEventListener('updateend', done, {once:true});
    buffer.addEventListener('error', fail, {once:true});
    signal.addEventListener('abort', fail, {once:true});
    try { action(); } catch (error) { cleanup(); reject(error); }
  });
}

// A live MSE playback may evict consumed frames. Replay uses the finalized MP4 URL.
export function localLiveVideo(url, turnSignal) {
  if (!window.MediaSource?.isTypeSupported(codec) || turnSignal.aborted) return null;
  const media = new MediaSource();
  const controller = new AbortController();
  const signal = controller.signal;
  const objectURL = URL.createObjectURL(media);
  let node;
  const player = {url:objectURL, failed:false, attach, dispose};

  function attach(video) { node = video; }

  function dispose() {
    turnSignal.removeEventListener('abort', dispose);
    media.removeEventListener('sourceopen', load);
    media.removeEventListener('sourceclose', stop);
    controller.abort();
    URL.revokeObjectURL(objectURL);
  }

  function stop() { controller.abort(); }

  async function load() {
    let reader;
    try {
      const buffer = media.addSourceBuffer(codec);
      const response = await fetch(url, {signal});
      if (!response.ok || !response.body) throw new Error('口型视频未能读取');
      reader = response.body.getReader();
      while (!signal.aborted) {
        const {done, value} = await reader.read();
        if (done) break;
        // Leave older data in the finalized video file; bound SourceBuffer memory for long turns.
        if (buffer.buffered.length && node.currentTime - buffer.buffered.start(0) > 12) {
          await update(buffer, signal, () => buffer.remove(0, node.currentTime - 6));
        }
        // Large replies can encode faster than they are played. Let fetch apply backpressure.
        while (!signal.aborted && buffer.buffered.length &&
               buffer.buffered.end(buffer.buffered.length - 1) - node.currentTime > 8) {
          await new Promise(resolve => setTimeout(resolve, 100));
        }
        if (!signal.aborted) await update(buffer, signal, () => buffer.appendBuffer(value));
      }
      if (!signal.aborted && media.readyState === 'open') media.endOfStream();
    } catch {
      if (!signal.aborted) {
        player.failed = true;
        // Settle the actual player's error handler, including unsupported decoders.
        try { if (media.readyState === 'open') media.endOfStream('decode'); } catch {}
        if (node?.getAttribute('src') === objectURL) node.dispatchEvent(new Event('error'));
      }
    } finally {
      if (reader) await reader.cancel().catch(() => {});
    }
  }

  turnSignal.addEventListener('abort', dispose, {once:true});
  media.addEventListener('sourceopen', load, {once:true});
  media.addEventListener('sourceclose', stop, {once:true});
  return player;
}
