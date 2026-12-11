// Feed compressed source keyframe groups to one VideoDecoder. Keep only the
// exact presentation frames the foreground can use, plus one group ahead.
export async function createBodyFrames({indexUrl="/zhou/body/index.json", packUrl="/zhou/body/source.mp4", signal}={}) {
  if (!window.VideoDecoder || !window.EncodedVideoChunk) throw new Error("当前浏览器无法硬件解码人物原片");
  const manifest = await fetch(indexUrl, {signal, cache:"no-cache"});
  if (!manifest.ok) throw new Error("原片索引尚未准备好");
  const {width,height,count,fps,stride,offsets,sizes,file_size,keys,codec,description,source_sha256} = await manifest.json();
  if (width !== 1920 || height !== 1062 || fps !== 30 || !Number.isInteger(count) || count < 12 ||
      ![1,2].includes(stride) || !Array.isArray(offsets) || offsets.length !== count * stride ||
      !Number.isSafeInteger(file_size) || !Array.isArray(sizes) || sizes.length !== offsets.length ||
      offsets.some((n,i) => !Number.isSafeInteger(n) || n < 0 || !Number.isSafeInteger(sizes[i])
        || sizes[i] < 1 || n+sizes[i] > (offsets[i+1] ?? file_size)) ||
      !Array.isArray(keys) || keys[0] !== 0 || keys.some((n,i) => !Number.isInteger(n) || n % stride ||
        n >= count * stride || n < 0 || (i && (n <= keys[i-1] || n-keys[i-1] > 32)))) throw new Error("原片索引不符");
  const config = {codec, codedWidth:width, codedHeight:height, hardwareAcceleration:"prefer-hardware",
    optimizeForLatency:true, description:Uint8Array.from(atob(description), c => c.charCodeAt(0))};
  if (!(await VideoDecoder.isConfigSupported(config)).supported) throw new Error("本机原片解码器不可用");
  // Load the 27 MB original file once during page startup. A slow Range request
  // on a busy render cannot starve the next keyframe group in the middle of speech.
  const response = await fetch(packUrl, {signal});
  if (!response.ok || file_size > 96*1024*1024) throw new Error("原片读取失败");
  let compressed = await response.arrayBuffer();
  if (compressed.byteLength !== file_size) throw new Error("原片文件不完整");
  const digest = Array.from(new Uint8Array(await crypto.subtle.digest("SHA-256",compressed)),
    n => n.toString(16).padStart(2,"0")).join("");
  if (digest !== source_sha256) throw new Error("原片与口型模型不匹配");
  const lookAhead = 48;
  const images = new Map(), done = new Set(), waiters = new Set();
  const groupOf = new Array(count);
  for (let g=0; g<keys.length; g++) {
    const end = (keys[g+1] ?? count*stride) / stride;
    for (let i=keys[g]/stride; i<end; i++) groupOf[i]=g;
  }
  const frameIndex = i => ((i%count)+count)%count;
  const range = (i,n) => Array.from({length:n}, (_,k)=>frameIndex(i+k));
  let head=0, extra=[], lastPrefetch=-Infinity, running=false, error, closed=false, elapsed=0, decoded=0;
  const durationUs=1e6/(fps*stride);
  const decoder = new VideoDecoder({output(frame) {
    const physical = Math.round(frame.timestamp / durationUs);
    if (closed || physical % stride) { frame.close(); return; }
    const i = physical / stride;
    images.get(i)?.close();
    images.set(i, frame);
  }, error(reason) { close(reason); }});
  decoder.configure(config);

  function wanted() {
    const indices = [...range(head,lookAhead),...extra];
    for (const w of waiters) indices.push(...w.frames);
    return [...new Set(indices.map(i=>groupOf[i]))];
  }
  function prune(groups) {
    const keep = new Set(groups);
    for (const g of done) if (!keep.has(g)) {
      done.delete(g);
      for (let i=keys[g]/stride; i<(keys[g+1]??count*stride)/stride; i++) {
        images.get(i)?.close();
        images.delete(i);
      }
    }
  }
  async function decodeGroup(g) {
    const start=keys[g], end=keys[g+1]??count*stride;
    const startMs=performance.now();
    for(let p=start;p<end;p++) {
      decoder.decode(new EncodedVideoChunk({type:p===start?'key':'delta',
        timestamp:Math.round(p*durationUs),duration:Math.round((p+1)*durationUs)-Math.round(p*durationUs),
        data:new Uint8Array(compressed,offsets[p],sizes[p])}));
    }
    await decoder.flush();
    if (closed) return;
    for(let i=start/stride;i<end/stride;i++) if(!images.has(i)) throw new Error("原片解码少了一帧");
    elapsed+=performance.now()-startMs;
    decoded+=(end-start)/stride;
    done.add(g);
  }
  function pump() {
    if(running || closed) return;
    running=true;
    void (async()=>{
      for (;;) {
        for (const w of waiters) if(w.frames.every(i=>images.has(i))) { waiters.delete(w); w.resolve(); }
        const targets=wanted();
        prune(targets);
        const next=targets.find(g=>!done.has(g));
        if(next===undefined) break;
        await decodeGroup(next);
        if(closed) break;
      }
    })().catch(close).finally(()=>{
      running=false;
      if(!closed && (waiters.size || wanted().some(g=>!done.has(g)))) pump();
    });
  }
  function prepare(i,minAhead=8) {
    if(closed) return Promise.reject(error);
    const frames=range(frameIndex(i),Math.max(1,Math.min(lookAhead,Math.trunc(minAhead))));
    if(performance.now()-lastPrefetch<500) extra=frames;
    else { head=frames[0]; extra=[]; }
    return new Promise((resolve,reject)=>{
      waiters.add({frames,resolve,reject});
      pump();
    });
  }
  function prefetch(i) {
    lastPrefetch=performance.now();
    const next=frameIndex(i);
    if(extra.includes(next))extra=[];
    if(next!==head){head=next;pump();}
  }
  function abort(){close(signal?.reason);}
  function close(reason) {
    if(closed)return;
    closed=true;
    error=reason || new DOMException("原片解码已取消","AbortError");
    compressed=null;
    if(decoder.state!=="closed")decoder.close();
    for(const f of images.values())f.close();
    images.clear();
    for(const w of waiters)w.reject(error);
    waiters.clear();
    signal?.removeEventListener("abort",abort);
  }
  if(signal?.aborted)abort();
  else signal?.addEventListener("abort",abort,{once:true});
  return {width,height,count,fps,get:i=>images.get(frameIndex(i))||null,prepare,prefetch,close,
    get stats(){return {native:true,ready:images.size,meanDecodeMs:decoded?elapsed/decoded:0,decoded};}};
}
