"""Manage the local, reusable Lao Zhou render process and temporary MP4 clips."""
import asyncio
from contextlib import suppress
from dataclasses import dataclass, field
import fcntl
import io
import math
import struct
import wave
from hashlib import sha256
import json
import logging
import os
from pathlib import Path
import shutil
import sys
import tempfile
import time
from uuid import UUID, uuid4

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse, StreamingResponse
from starlette.background import BackgroundTask

from backend.paths import AVATAR_DIR, PROJECT_ROOT


log = logging.getLogger("uvicorn.error")


class ZhouVideoError(Exception):
    """The caller can continue with the original TTS audio."""


class VideoInterrupted(ZhouVideoError):
    """The turn was superseded; the caller should stop producing events."""


def _new_future():
    future = asyncio.get_running_loop().create_future()
    # Consumers may leave after an interruption instead of awaiting both milestones.
    future.add_done_callback(lambda f: None if f.cancelled() else f.exception())
    return future


@dataclass
class VideoTicket:
    first_fragment: asyncio.Future = field(default_factory=_new_future)
    early: asyncio.Future = field(default_factory=_new_future)
    complete: asyncio.Future = field(default_factory=_new_future)


@dataclass
class RenderJob:
    turn: str
    wav: bytes
    offset: int
    duration: float
    progressive: bool
    ticket: VideoTicket = field(default_factory=VideoTicket)
    token: str = field(default_factory=lambda: uuid4().hex)
    cancelled: asyncio.Event = field(default_factory=asyncio.Event)
    cancel_file: Path | None = None
    partial: Path | None = None
    available: int = 0
    source: "PCMStream | None" = None
    estimated_seconds: float = 0.
    region_only: bool = False
    region: dict | None = None

    def media(self, frames, progressive):
        result = {"video_url": f"/api/zhou/clips/{self.token}.mp4", "frames": frames,
                  "duration": self.duration, "progressive": progressive}
        if self.region is not None:
            result["region"] = self.region
        if self.source is not None:
            result["audio_url"] = self.source.audio_url
        return result


class PCMStream:
    """A single provider audio stream, retained independently of video encoding."""
    def __init__(self, manager, job, rate):
        self.manager, self.job, self.rate = manager, job, rate
        self.first_fragment = job.ticket.first_fragment
        self.early, self.complete = job.ticket.early, job.ticket.complete
        self.audio_ready = _new_future()
        self.audio_url = f"/api/zhou/audio/{job.token}.wav"
        self.folder = Path(tempfile.mkdtemp(prefix="input-", dir=manager.work))
        self.raw = self.folder / "voice.pcm"
        self.eof = self.folder / "done"
        self.writer = self.raw.open("xb", buffering=0)
        self.size = 0
        self.first_audio_at = None
        self.render_finished = False

    def estimate_duration(self, seconds):
        self.job.estimated_seconds = min(180., max(0., seconds))

    async def feed(self, data):
        if self.writer.closed or self.job.cancelled.is_set():
            raise VideoInterrupted("配音流已关闭")
        if self.size + len(data) > self.rate * 2 * 180:
            raise ZhouVideoError("连续配音超过三分钟")
        if self.first_audio_at is None:
            self.first_audio_at = time.monotonic()
        self.writer.write(data)
        self.size += len(data)

    async def finish_audio(self):
        if self.audio_ready.done():
            await asyncio.shield(self.audio_ready)
            return self.job.duration
        if not self.size or self.size % 2:
            await self.abort()
            raise ZhouVideoError("配音流为空或样本不完整")
        self.writer.close()
        try:
            # Copy the exact PCM to a seekable fallback. Publish atomically before EOF.
            tmp = self.folder / "complete.wav"
            with self.raw.open("rb") as inp, wave.open(str(tmp), "wb") as wav:
                wav.setparams((1, 2, self.rate, self.size // 2, "NONE", "not compressed"))
                while block := inp.read(131072):
                    wav.writeframesraw(block)
            target = self.manager.cache / (self.job.token + ".wav")
            tmp.replace(target)
            self.job.duration = self.size / (2 * self.rate)
            self.eof.touch()
            self.audio_ready.set_result(target)
        except BaseException:
            await self.abort()
            raise
        self._release()
        return self.job.duration

    async def abort(self):
        self.writer.close()
        if not self.audio_ready.done():
            self.audio_ready.set_exception(VideoInterrupted("配音流已中断"))
        self.manager._cancel(self.job)
        self._release()

    def _release(self):
        if self.audio_ready.done() and self.render_finished:
            self.manager.sources.pop(self.job.token, None)
            shutil.rmtree(self.folder, ignore_errors=True)


def _duration(wav_bytes):
    try:
        with wave.open(io.BytesIO(wav_bytes)) as w:
            raw_bytes = len(w.readframes(w.getnframes()))
            return raw_bytes / (w.getframerate() * w.getnchannels() * w.getsampwidth())
    except (EOFError, wave.Error, ValueError, ZeroDivisionError):
        return 0.0


class Fragments:
    """Only publish complete moof/mdat pairs, never a file write in progress."""

    def __init__(self):
        self.offset = self.ready = self.count = 0
        self.ftyp = self.moov = self.moof = False
        self.frames = self.pending_frames = 0

    @staticmethod
    def sample_count(moof):
        # The muxer adds video as track 1. Count actual video samples, since
        # an AAC packet can move a duration-triggered fragment boundary.
        def children(data):
            pos = 0
            while pos + 8 <= len(data):
                size, kind = struct.unpack_from(">I4s", data, pos)
                if size < 8 or pos + size > len(data):
                    break
                yield kind, data[pos + 8:pos + size]
                pos += size
        for kind, traf in children(moof):
            if kind != b"traf":
                continue
            track, samples = 0, 0
            for box, payload in children(traf):
                if len(payload) >= 8 and box == b"tfhd":
                    track = struct.unpack_from(">I", payload, 4)[0]
                if len(payload) >= 8 and box == b"trun":
                    samples += struct.unpack_from(">I", payload, 4)[0]
            if track == 1:
                return samples
        return 0

    def scan(self, path):
        try:
            stream = path.open("rb")
        except FileNotFoundError:
            return
        with stream:
            length = os.fstat(stream.fileno()).st_size
            while self.offset + 8 <= length:
                stream.seek(self.offset)
                size, kind = struct.unpack(">I4s", stream.read(8))
                header = 8
                if size == 1:
                    if self.offset + 16 > length:
                        return
                    size, = struct.unpack(">Q", stream.read(8))
                    header = 16
                if size < header or self.offset + size > length:
                    return
                self.offset += size
                if kind == b"ftyp":
                    self.ftyp = True
                elif kind == b"moov":
                    self.moov = True
                elif kind == b"moof":
                    self.moof = True
                    self.pending_frames = self.sample_count(stream.read(size - header)) if size < 65536 else 0
                elif kind == b"mdat" and self.ftyp and self.moov and self.moof:
                    self.moof = False
                    self.ready = self.offset
                    self.count += 1
                    self.frames += self.pending_frames


class ZhouVideo:
    def __init__(self, root_path, *, python=None, cache_dir=None, audio_only=False,
                 ttl_seconds=3600, max_cache_bytes=384 * 1024 * 1024):
        self.root = Path(root_path).resolve()
        self.avatar_dir = self.root / AVATAR_DIR.relative_to(PROJECT_ROOT)
        self.audio_only = audio_only
        self.python = str(python or os.environ.get("ZHOU_PYTHON") or sys.executable)
        project_hash = sha256(str(self.root).encode()).hexdigest()[:16]
        self.cache = Path(cache_dir or (Path(tempfile.gettempdir()) / f"people-zhou-{os.getuid()}-{project_hash}"))
        self.ttl = ttl_seconds
        self.max_bytes = max_cache_bytes
        self.state = "stopped"
        self.proc = None
        self.lock = asyncio.Lock()
        self.jobs = {}
        self.sources = {}
        self.interrupted = {}
        self.tasks = set()
        self.warmup = self.cleaner = None
        self.work = self.lease = None
        self.retry_after = 0.0
        self.render_ratio = self.region_ratio = 1.0
        self.region_info = None

    def _open_cache(self):
        self.cache.mkdir(mode=0o700, parents=True, exist_ok=True)
        if self.cache.is_symlink() or self.cache.stat().st_uid != os.getuid():
            raise OSError("视频缓存目录不可用")
        # Each live server owns a lock on its scratch directory. A restart can
        # remove abandoned input WAVs without disturbing another live process.
        with (self.cache / "workers.lock").open("ab") as registry:
            fcntl.flock(registry, fcntl.LOCK_EX)
            for sub in self.cache.glob("work-*"):
                if not sub.is_dir() or sub.is_symlink():
                    continue
                try:
                    with (sub / "lease").open("rb") as lease:
                        fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        shutil.rmtree(sub, ignore_errors=True)
                except (BlockingIOError, FileNotFoundError):
                    pass
            self.work = Path(tempfile.mkdtemp(prefix="work-", dir=self.cache))
            self.lease = (self.work / "lease").open("xb")
            fcntl.flock(self.lease, fcntl.LOCK_EX)
        self._prune()

    def _prune(self):
        cutoff = time.time() - self.ttl
        clips = []
        for path in (*self.cache.glob("*.mp4"), *self.cache.glob("*.wav")):
            try:
                st = path.stat()
                if st.st_mtime < cutoff:
                    path.unlink(missing_ok=True)
                else:
                    clips.append((st.st_mtime, st.st_size, path))
            except FileNotFoundError:
                continue
        size = sum(entry[1] for entry in clips)
        for _, length, path in sorted(clips):
            if size <= self.max_bytes:
                break
            path.unlink(missing_ok=True)
            size -= length

    async def start(self):
        if self.state != "stopped":
            return
        self._open_cache()
        self.state = "audio" if self.audio_only else "warming"
        if not self.audio_only:
            self.warmup = asyncio.create_task(self._warm_initial())
        self.cleaner = asyncio.create_task(self._maintenance())

    def idle_path(self):
        optimized = self.root / "device" / "avatar" / "idle.mp4"
        if self.audio_only and optimized.is_file():
            return optimized
        return self.avatar_dir / "listening.mp4"

    def cache_pcm(self, pcm, sample_rate):
        """Publish complete fallback audio only, inside this account's media cache."""
        token = uuid4().hex
        target = self.cache / (token + ".wav")
        with tempfile.NamedTemporaryFile(dir=self.work, delete=False) as output:
            temp = Path(output.name)
            try:
                with wave.open(output, "wb") as wav:
                    wav.setparams((1, 2, sample_rate, 0, "NONE", "not compressed"))
                    wav.writeframes(pcm)
                output.flush()
                os.replace(temp, target)
            finally:
                temp.unlink(missing_ok=True)
        return "/api/zhou/audio/" + target.name

    async def _maintenance(self):
        while True:
            await asyncio.sleep(60)
            try:
                await asyncio.to_thread(self._prune)
            except OSError as exc:
                log.warning("整理临时视频失败 (%s)", type(exc).__name__)

    async def _receive(self):
        line = await self.proc.stdout.readline()
        if not line:
            raise BrokenPipeError("老周渲染进程已退出")
        data = json.loads(line)
        if not isinstance(data, dict):
            raise ValueError("老周渲染进程响应无效")
        return data

    async def _stop_worker(self):
        process, self.proc = self.proc, None
        if not process:
            return
        if process.returncode is None:
            with suppress(ProcessLookupError):
                process.terminate()
        try:
            await asyncio.wait_for(process.wait(), 2.5)
        except TimeoutError:
            with suppress(ProcessLookupError):
                process.kill()
            await process.wait()

    async def _ensure_worker(self):
        if self.audio_only:
            raise ZhouVideoError("设备使用本地音频驱动口型")
        if self.proc and self.proc.returncode is None:
            return
        if time.monotonic() < self.retry_after:
            raise ZhouVideoError("本机视频模型暂时不可用，请稍后再试")
        await self._stop_worker()
        self.state = "warming"
        try:
            worker_env = os.environ.copy()
            worker_env["ZHOU_WORKER_ROOT"] = str(self.root)
            if worker_env.get("LAOZHOU_DEVICE") == "1":
                cache_root = Path(worker_env.get("XDG_CACHE_HOME") or Path.home() / ".cache")
                worker_env.setdefault("ZHOU_MODEL_CACHE", str(cache_root / "laozhou" / "renderer"))
            # The assets and cache may live outside the checkout containing the worker code.
            if self.root != PROJECT_ROOT:
                search_path = worker_env.get("PYTHONPATH")
                worker_env["PYTHONPATH"] = os.pathsep.join(filter(None, (str(PROJECT_ROOT), search_path)))
            self.proc = await asyncio.create_subprocess_exec(
                self.python, "-u", "-m", "backend.avatar.zhou_worker", cwd=self.root, env=worker_env,
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            )
            response = await asyncio.wait_for(self._receive(), timeout=120)
            self.region_info = response.get("region")
            if response.get("ready") is not True:
                raise ValueError("视频模型加载失败")
        except (OSError, ValueError, TimeoutError) as exc:
            await self._stop_worker()
            self.retry_after = time.monotonic() + 6
            self.state = "unavailable"
            log.warning("老周视频模型启动失败 (%s)", type(exc).__name__)
            raise ZhouVideoError("老周视频模型暂时不可用") from exc
        self.state = "ready"

    async def _warm_initial(self):
        async with self.lock:
            with suppress(ZhouVideoError):
                await self._ensure_worker()

    async def close(self):
        self.state = "closing"
        for source in list(self.sources.values()):
            await source.abort()
        for job in list(self.jobs.values()):
            self._cancel(job)
        tasks = [t for t in [self.warmup, self.cleaner, *self.tasks] if t]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        await self._stop_worker()
        if self.work:
            shutil.rmtree(self.work, ignore_errors=True)
        if self.lease:
            self.lease.close()
        self.work = self.lease = None
        self.interrupted.clear()
        self.state = "stopped"

    def _cancel(self, job):
        job.cancelled.set()
        job.wav = b""
        if job.cancel_file:
            with suppress(FileNotFoundError):
                job.cancel_file.touch()
        for future in (job.ticket.first_fragment, job.ticket.early, job.ticket.complete):
            if not future.done():
                future.set_exception(VideoInterrupted("该轮已打断"))

    async def interrupt_deleted(self, turn_ids):
        # Finished historical turns have no worker to cancel.
        active = {job.turn for job in self.jobs.values()}
        active.update(source.job.turn for source in self.sources.values())
        for turn in active.intersection(turn_ids):
            await self.interrupt(turn)

    async def interrupt(self, turn_id):
        turn = str(UUID(str(turn_id)))
        now = time.monotonic()
        self.interrupted = {key: stamp for key, stamp in self.interrupted.items()
                            if stamp > now - 3600}
        if len(self.interrupted) >= 2048:
            self.interrupted.pop(next(iter(self.interrupted)))
        self.interrupted[turn] = now
        for source in list(self.sources.values()):
            if source.job.turn == turn:
                await source.abort()
        for job in list(self.jobs.values()):
            if job.turn == turn:
                self._cancel(job)

    def _submit(self, wav_bytes, turn_id, index, offset, progressive, *, stream_rate=None, region_only=False):
        turn = str(UUID(str(turn_id)))
        if turn in self.interrupted:
            raise VideoInterrupted("该轮已打断")
        if self.state in {"stopped", "closing"}:
            raise ZhouVideoError("本机视频服务尚未就绪")
        if (stream_rate is None and not wav_bytes) or len(wav_bytes) > 24 * 1024 * 1024 or not isinstance(index, int) or index < 1:
            raise ZhouVideoError("配音数据或句子编号无效")
        if len(self.jobs.keys() | self.sources.keys()) >= 16:
            raise ZhouVideoError("本机视频队列繁忙")
        job = RenderJob(turn, wav_bytes, max(0, int(offset)), _duration(wav_bytes) if wav_bytes else 0., progressive)
        job.region_only = region_only
        if stream_rate is not None:
            job.source = PCMStream(self, job, stream_rate)
            self.sources[job.token] = job.source
        self.jobs[job.token] = job
        task = asyncio.create_task(self._run_job(job))
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)
        return job

    async def begin_stream(self, turn_id, index, offset=0, sample_rate=24000, estimated_seconds=0., *, region_only=False):
        if sample_rate != 24000:
            raise ZhouVideoError("实时配音需要 24 kHz 单声道 PCM")
        job = self._submit(b"", turn_id, index, offset, True, stream_rate=sample_rate, region_only=region_only)
        job.estimated_seconds = min(180., max(0., estimated_seconds))
        return job.source

    async def begin_render(self, wav_bytes, turn_id, index, offset=0, *, region_only=False):
        return self._submit(wav_bytes, turn_id, index, offset, True, region_only=region_only).ticket

    async def render(self, wav_bytes, turn_id, index, offset=0):
        job = self._submit(wav_bytes, turn_id, index, offset, False)
        try:
            return await asyncio.shield(job.ticket.complete)
        except asyncio.CancelledError:
            self._cancel(job)
            raise

    async def _watch_fragments(self, job):
        fragments = Fragments()
        # Observe both the audio runway and the renderer, especially when the
        # provider hasn't sent the last PCM chunk yet and duration is unknown.
        seen = 0
        anchor = None
        while not job.cancelled.is_set():
            fragments.scan(job.partial)
            job.available = fragments.ready
            if fragments.count > seen and not job.ticket.early.done():
                seen = fragments.count
                if not job.ticket.first_fragment.done():
                    job.ticket.first_fragment.set_result(job.media(fragments.frames, True))
                media = fragments.frames / 30 if fragments.frames else seen * .4
                open_source = job.source and not job.source.audio_ready.done()
                audio = job.source.size / (2 * job.source.rate) if open_source else job.duration
                estimate = max(audio, job.estimated_seconds) if open_source else job.duration
                # Use throughput over completed renders; a single delayed packet
                # in a tiny starting fragment is a poor estimate of sustained speed.
                if job.region:
                    lead = .27 + estimate * (1 - 1 / max(1., self.region_ratio))
                    audio_reserve = .25
                else:
                    # Native HD playback keeps its original conservative runway.
                    # Use real frame timestamps for the longer-window RTF sample.
                    if open_source:
                        estimate = max(estimate, audio + 1.)
                    now = time.monotonic()
                    if anchor is None:
                        anchor = media, now
                    observed = self.render_ratio
                    elapsed_media = media - anchor[0]
                    if elapsed_media >= 1.2:
                        observed = max(observed, (now - anchor[1]) / elapsed_media)
                    reserve = min(1.6, .45 + .05 * estimate)
                    lead = reserve + estimate * (1 - 1 / max(1.04, observed))
                    audio_reserve = .35
                if not open_source and estimate < 2.:
                    lead = min(.4, estimate)
                safe = media + .001 >= min(estimate, lead) and (not open_source or audio >= media+audio_reserve)
                if safe:
                    job.ticket.early.set_result(job.media(math.ceil(job.duration * 30), True))
            await asyncio.sleep(.03)

    async def _worker_reply(self, job):
        # If cancelled, drain the acknowledgement while the lock is held. This
        # prevents a late reply from being mistaken for the next sentence.
        answer = asyncio.create_task(self._receive())
        cancelled = asyncio.create_task(job.cancelled.wait())
        monitor = asyncio.create_task(self._watch_fragments(job)) if job.progressive else None
        try:
            completed, _ = await asyncio.wait((answer, cancelled), timeout=15 if job.progressive else 150,
                                              return_when=asyncio.FIRST_COMPLETED)
            if not completed and job.available:
                completed, _ = await asyncio.wait((answer, cancelled), timeout=135,
                                                  return_when=asyncio.FIRST_COMPLETED)
            if not completed:
                raise TimeoutError()
            if cancelled in completed and not answer.done():
                return await asyncio.wait_for(answer, timeout=2.5)
            return answer.result()
        finally:
            tasks = [cancelled, answer] + ([monitor] if monitor else [])
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    async def _run_job(self, job):
        result = ZhouVideoError("生成视频失败")
        try:
            async with self.lock:
                if job.cancelled.is_set():
                    return
                await self._ensure_worker()
                if job.cancelled.is_set():
                    return
                self.state = "rendering"
                with tempfile.TemporaryDirectory(dir=self.work) as td:
                    folder = Path(td)
                    wav, output = folder / "input.wav", folder / "output.mp4"
                    job.cancel_file = folder / "cancel"
                    job.partial = folder / "live.mp4"
                    started = time.monotonic()
                    request = {"output": str(output), "offset": job.offset, "cancel": str(job.cancel_file)}
                    if job.region_only and self.region_info:
                        job.region = dict(self.region_info, first_frame=job.offset % self.region_info["loop_frames"])
                        request["region_only"] = True
                    if job.source is not None:
                        source = job.source
                        request.update(pcm=str(source.raw), eof=str(source.eof), rate=source.rate)
                    else:
                        wav.write_bytes(job.wav)
                        job.wav = b""
                        request["wav"] = str(wav)
                    if job.progressive:
                        request["progressive"] = str(job.partial)
                    try:
                        self.proc.stdin.write((json.dumps(request) + "\n").encode())
                        await self.proc.stdin.drain()
                        answer = await self._worker_reply(job)
                    except (OSError, ValueError, TimeoutError) as exc:
                        await self._stop_worker()
                        self.state = "unavailable"
                        raise ZhouVideoError("本机视频进程中断，可重试") from exc
                    self.state = "ready"
                    if job.cancelled.is_set() or answer.get("cancelled"):
                        raise VideoInterrupted("该轮已打断")
                    frames = answer.get("frames")
                    if answer.get("ok") is not True or type(frames) is not int or frames <= 0:
                        raise ZhouVideoError("本机口型生成失败")
                    if not output.is_file() or not 0 < output.stat().st_size <= self.max_bytes:
                        raise ZhouVideoError("视频输出文件无效")
                    filename = job.token + ".mp4"
                    output.replace(self.cache / filename)
                    self._prune()
                    if job.duration > .5:
                        render_start = max(started, job.source.first_audio_at or started) if job.source else started
                        elapsed_ratio = (time.monotonic() - render_start) / job.duration
                        if job.region:
                            self.region_ratio = .5 * self.region_ratio + .5 * elapsed_ratio
                        else:
                            self.render_ratio = .5 * self.render_ratio + .5 * elapsed_ratio
                    result = job.media(frames, False)
        except ZhouVideoError as exc:
            result = exc
        except Exception as exc:
            log.warning("本机视频任务失败 (%s)", type(exc).__name__)
        finally:
            if self.state == "rendering":
                self.state = "ready" if self.proc and self.proc.returncode is None else "unavailable"
            self.jobs.pop(job.token, None)
            job.cancel_file = None
            if job.source is not None:
                job.source.render_finished = True
                job.source._release()
            for future in (job.ticket.first_fragment, job.ticket.early, job.ticket.complete):
                if not future.done():
                    if isinstance(result, Exception):
                        future.set_exception(result)
                    else:
                        future.set_result(result)

    def clip(self, token):
        path = self.cache / (token.hex + ".mp4")
        try:
            if path.stat().st_mtime >= time.time() - self.ttl:
                return path
        except FileNotFoundError:
            pass
        raise HTTPException(404, "视频已过期或不存在")


    def progressive_stream(self, token, method):
        job = self.jobs.get(token.hex)
        if not job or not job.available or job.cancelled.is_set() or not job.partial:
            raise HTTPException(404, "视频已过期或不存在")
        headers = {"Cache-Control": "private, no-store", "Accept-Ranges": "none",
                   "X-Accel-Buffering": "no"}
        if method == "HEAD":
            return StreamingResponse(iter(()), media_type="video/mp4", headers=headers)
        # Open immediately. POSIX keeps this descriptor readable through the
        # worker/manager atomic renames that publish the completed clip.
        try:
            stream = job.partial.open("rb")
        except FileNotFoundError:
            try:
                stream = (job.partial.parent / "output.mp4").open("rb")
            except FileNotFoundError as exc:
                raise HTTPException(404, "视频暂不可用") from exc

        async def chunks():
            sent = 0
            with stream:
                while True:
                    complete = job.ticket.complete
                    if job.cancelled.is_set() or (complete.done() and complete.exception()):
                        # Do not turn a truncated sentence into a successful end of playback.
                        raise OSError("视频生成中断")
                    limit = os.fstat(stream.fileno()).st_size if complete.done() else job.available
                    if sent < limit:
                        data = stream.read(min(128 * 1024, limit - sent))
                        if not data:
                            raise OSError("视频数据不完整")
                        sent += len(data)
                        yield data
                    elif complete.done():
                        return
                    else:
                        await asyncio.sleep(.035)
        return StreamingResponse(chunks(), media_type="video/mp4", headers=headers,
                                 background=BackgroundTask(stream.close))


def make_video_router():
    router = APIRouter()

    def asset(request, name, media_type):
        path = request.app.state.zhou.avatar_dir / name
        if not path.is_file():
            raise HTTPException(404, "老周人物素材未找到")
        return FileResponse(path, media_type=media_type, headers={"Cache-Control": "private, no-cache"})

    @router.api_route("/zhou/idle.mp4", methods=["GET", "HEAD"])
    async def idle(request: Request):
        path = request.app.state.zhou.idle_path()
        if not path.is_file():
            raise HTTPException(404, "本地待机素材未找到")
        return FileResponse(path, media_type="video/mp4", headers={"Cache-Control": "private, no-cache"})

    @router.api_route("/zhou/poster.jpg", methods=["GET", "HEAD"])
    async def poster(request: Request):
        return asset(request, "poster.jpg", "image/jpeg")

    @router.api_route("/api/zhou/clips/{token}.mp4", methods=["GET", "HEAD"])
    async def clip(token: UUID, request: Request):
        manager = request.app.state.zhou
        try:
            path = manager.clip(token)
        except HTTPException:
            return manager.progressive_stream(token, request.method)
        return FileResponse(path, media_type="video/mp4", headers={
            "Cache-Control": f"private, max-age={manager.ttl}, immutable"
        })

    @router.api_route("/api/zhou/audio/{token}.wav", methods=["GET", "HEAD"])
    async def audio(token: UUID, request: Request):
        manager = request.app.state.zhou
        source = manager.sources.get(token.hex)
        path = manager.cache / (token.hex + ".wav")
        if source:
            try:
                path = await asyncio.shield(source.audio_ready)
            except ZhouVideoError as exc:
                raise HTTPException(410, "配音已中断") from exc
        if not path.is_file() or path.stat().st_mtime < time.time() - manager.ttl:
            raise HTTPException(404, "配音已过期或不存在")
        return FileResponse(path, media_type="audio/wav", headers={
            "Cache-Control": f"private, max-age={manager.ttl}, immutable"
        })

    @router.get("/api/zhou/status")
    async def status(request: Request):
        manager = request.app.state.zhou
        state = manager.state
        if manager.proc and manager.proc.returncode is not None and state in {"ready", "rendering"}:
            state = "unavailable"
        return {"state": state, "ready": state in {"ready", "rendering"}, "pending": len(manager.jobs)}

    return router
