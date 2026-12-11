"""Local audio-driven talking-head renderer. The FastAPI app owns one worker process."""
import json
import hashlib
import os
import sys
import time
import wave
from concurrent.futures import ThreadPoolExecutor
from fractions import Fraction
from functools import lru_cache
from math import ceil, gcd
from pathlib import Path
from hashlib import sha256
import tempfile

from backend.paths import AVATAR_DIR, MEDIA_DIR, PROJECT_ROOT

# Keep ONNX/CoreML native diagnostics off the JSON control channel.
if __name__ == "__main__":
    PROTOCOL = os.fdopen(os.dup(sys.stdout.fileno()), "w", encoding="utf-8", buffering=1)
    os.dup2(sys.stderr.fileno(), sys.stdout.fileno())
else:
    PROTOCOL = sys.stdout

# A manager using a different project root may supply its own avatar assets.
ROOT = Path(os.environ.get("ZHOU_WORKER_ROOT") or PROJECT_ROOT)
ASSETS = ROOT / AVATAR_DIR.relative_to(PROJECT_ROOT)
SOURCE_DIR = ROOT / MEDIA_DIR.relative_to(PROJECT_ROOT)
if sys.platform == "darwin":
    sys.path.insert(0, str(ASSETS / "runtime"))
os.environ["OPENBLAS_NUM_THREADS"] = "1"
os.environ["OMP_NUM_THREADS"] = "1"
os.environ["VECLIB_MAXIMUM_THREADS"] = "1"

import av
import cv2
import numpy as np
import onnxruntime as ort
from scipy import signal

FPS = 30
BATCH = 8
cv2.setNumThreads(2)


class RenderCancelled(Exception):
    pass


@lru_cache()
def mel_filterbank():
    """Slaney scale and area normalization used by the Wav2Lip checkpoint."""
    log_step = np.log(6.4) / 27
    step = 200 / 3
    mel_max = 15 + np.log(7600 / 1000) / log_step
    mel = np.linspace(55 / step, mel_max, 82)
    edges = mel * step
    edges[mel >= 15] = 1000 * np.exp(log_step * (mel[mel >= 15] - 15))
    bins = np.fft.rfftfreq(800, 1 / 16000)
    delta = edges[:, None] - bins
    ramp = np.diff(edges)[:, None]
    return (np.maximum(0, np.minimum(-delta[:-2] / ramp[:-1], delta[2:] / ramp[1:]))
            * (2 / (edges[2:] - edges[:-2]))[:, None]).astype(np.float32)


def load_wav(path):
    with wave.open(str(path), "rb") as wav:
        rate, channels = wav.getframerate(), wav.getnchannels()
        if wav.getsampwidth() != 2 or channels not in (1, 2) or not 8000 <= rate <= 96000:
            raise ValueError("配音需要 16 位 PCM WAV")
        # Some speech services use a streaming header with an unspecified frame count.
        raw = wav.readframes(min(wav.getnframes(), rate * 180 + 1))
    pcm = np.frombuffer(raw, dtype="<i2")
    if not pcm.size or pcm.size % channels or len(pcm) > rate * channels * 180:
        raise ValueError("配音为空或超出单句时长")
    pcm = pcm.reshape(-1, channels).mean(axis=1, dtype=np.float32) / 32768
    return rate, pcm


def mel_spectrogram(pcm, rate):
    factor = gcd(16000, rate)
    samples = signal.resample_poly(pcm, 16000 // factor, rate // factor)
    samples = signal.lfilter([1., -.97], [1.], samples)
    samples = np.pad(samples, 400, mode="reflect" if samples.size > 1 else "constant")
    windows = np.lib.stride_tricks.sliding_window_view(samples, 800)[::200]
    result = np.full((80, len(windows) + 16), -4, np.float32)
    hann = signal.get_window("hann", 800)
    for start in range(0, len(windows), 256):
        block = windows[start:start + 256]
        spectrum = np.abs(np.fft.rfft(block * hann, axis=1)).T
        mel = mel_filterbank() @ spectrum
        decibels = 20 * np.log10(np.maximum(mel, 1e-5)) - 20
        result[:, start:start + len(block)] = np.clip(8 * (decibels + 100) / 100 - 4, -4, 4)
    return result


class WavInput:
    def __init__(self, path):
        self.rate, self.samples = load_wav(path)
        self.mel = mel_spectrogram(self.samples, self.rate)
        self.frames = ceil(len(self.samples) * FPS / self.rate)

    def block(self, start):
        count = min(BATCH, self.frames - start)
        if count <= 0:
            return None
        steps = [int(80 * min(start + j, self.frames - 1) / FPS) for j in range(BATCH)]
        return (count, np.stack([self.mel[:, step:step + 16] for step in steps]),
                self.samples[start * self.rate // FPS:(start + count) * self.rate // FPS])


class StreamingInput:
    """Read PCM on a globally aligned spectrogram grid, with real right-hand context."""
    def __init__(self, path, done, cancel, rate):
        if rate != 24000:
            raise ValueError("实时口型需要 24 kHz 单声道 PCM")
        self.path, self.done, self.cancel, self.rate = path, done, cancel, rate

    def block(self, start):
        hop = self.rate // 80
        first_step = start * 80 // FPS
        last_step = (start + BATCH - 1) * 80 // FPS
        # 16 mel bins per prediction plus the half FFT window and resampler edge.
        needed = (last_step + 19) * hop
        while True:
            if self.cancel.exists():
                raise RenderCancelled()
            # The writer publishes done after closing its raw file.
            final = self.done.exists()
            samples = self.path.stat().st_size // 2
            if final or samples >= needed:
                break
            time.sleep(.012)
        frames = ceil(samples * FPS / self.rate)
        count = min(BATCH, frames - start)
        if count <= 0:
            return None
        first_sample = max(0, first_step - 4) * hop
        with self.path.open("rb") as raw:
            raw.seek(first_sample * 2)
            data = raw.read((min(needed, samples) - first_sample) * 2)
        pcm = np.frombuffer(data, dtype="<i2").astype(np.float32) / 32768
        mel = mel_spectrogram(pcm, self.rate)
        steps = [min(start+j, frames-1) * 80 // FPS - first_sample // hop for j in range(BATCH)]
        begin = start * self.rate // FPS - first_sample
        end = (start + count) * self.rate // FPS - first_sample
        return count, np.stack([mel[:, step:step+16] for step in steps]), pcm[begin:end]


# The graph rewrite only applies to this exact Wav2Lip checkpoint. Both
# files retain their own names so that unsupported devices use the original.
ORIGINAL_SHA = "8e804de2ae264fdfad607339846dabcc728d84191e2fc3433b156c40c83f906c"
FUSED_SHA = "b69159a204891373098098138388f8692023ca7a9d740a768d870a5c058fe51c"


def matching_digest(path, expected):
    try:
        with path.open("rb") as stream:
            return hashlib.file_digest(stream, "sha256").hexdigest() == expected
    except OSError:
        return False


def model_candidates(use_coreml):
    original = ASSETS / "wav2lip_gan_96.onnx"
    if use_coreml and "CoreMLExecutionProvider" in ort.get_available_providers():
        fused = Path(os.environ.get("ZHOU_LIP_MODEL") or ASSETS / "wav2lip_gan_96_coreml.onnx")
        if fused.is_file() and matching_digest(original, ORIGINAL_SHA) and matching_digest(fused, FUSED_SHA):
            yield fused, True, "fused-b69159a2"
        yield original, True, None
    yield original, False, None


def create_session(model, use_coreml, cache_key):
    options = ort.SessionOptions()
    options.intra_op_num_threads = 4
    options.inter_op_num_threads = 1
    options.log_severity_level = 3
    options.add_free_dimension_override_by_name("batch", BATCH)
    providers = ["CPUExecutionProvider"]
    if use_coreml and "CoreMLExecutionProvider" in ort.get_available_providers():
        cache = Path(os.environ.get("ZHOU_MODEL_CACHE") or ROOT / "data" / "zhou-coreml")
        if cache_key:
            cache = cache / cache_key
        cache = cache / f"batch-{BATCH}"
        cache.mkdir(parents=True, exist_ok=True)
        providers.insert(0, ("CoreMLExecutionProvider", {
            "ModelFormat": "MLProgram", "MLComputeUnits": "ALL", "ModelCacheDirectory": str(cache),
        }))
    return ort.InferenceSession(str(model), options, providers=providers)


class TalkingHead:
    def __init__(self):
        self.source = Path(os.environ.get("ZHOU_SOURCE_VIDEO") or SOURCE_DIR / "老周1.mp4")
        if not self.source.is_file():
            raise FileNotFoundError("请将老周1.mp4 放在 assets/source 目录内，或设置 ZHOU_SOURCE_VIDEO")
        with np.load(ASSETS / "face-bank.npz", allow_pickle=False) as bank:
            self.faces = bank["faces"]
            self.plates = bank["rois"]
            self.features = bank["features"]
            self.boxes = bank["boxes"]
            self.transforms = bank["warp"]
            self.cx, self.cy = bank["mouth"].tolist()
        self.count = len(self.faces)
        self.feature_power = (self.features ** 2).mean(axis=1)
        self.indices = np.arange(self.count)
        self.distance = np.minimum(.065, np.sqrt(abs(self.indices)) * .013)
        self.y, self.x = np.mgrid[:116, :170].astype(np.float32)
        radius = np.sqrt(((self.x - 85) / 80) ** 2 + ((self.y - 51) / 49) ** 2)
        alpha = np.clip((1.13 - radius) / .42, 0, 1)
        self.mask = alpha ** 2 * (3 - 2 * alpha)
        self.skin_ring = (radius > .83) & (radius < 1.03) & (self.y > 24)
        use_coreml = sys.platform == "darwin" and os.environ.get("ZHOU_PROVIDER", "coreml").lower() != "cpu"
        last_error = None
        for model, coreml, cache_key in model_candidates(use_coreml):
            try:
                self.session = create_session(model, coreml, cache_key)
                self.predict([0] * BATCH, np.full((BATCH,80,16), -4, dtype=np.float32))
                break
            except Exception as exc:
                last_error = exc
                self.session = None
        else:
            raise RuntimeError("口型模型初始化失败") from last_error
        self.donor_gray = [cv2.cvtColor(roi, cv2.COLOR_BGR2GRAY) for roi in self.plates]
        self.warp_alpha = [cv2.warpAffine(self.mask, inv, (int(x2-x1),int(y2-y1)))[..., None]
                           for inv, (x1,y1,x2,y2) in zip(self.transforms,self.boxes)]
        self.region = None
        self.region_info = None
        try:
            self.region = self.prepare_region()
            self.region_info = dict(x=816, y=432, width=288, height=240, full_width=1920,
                                    full_height=1062, frames_per_second=FPS, loop_frames=self.count)
        except (OSError, ValueError, cv2.error) as exc:
            print(f"局部口型底片不可用，使用全画幅 ({type(exc).__name__})", file=sys.stderr)
        self.pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="lip-inference")

    def prepare_region(self):
        # The box is aligned with H.264 macroblocks and 4:2:0 chroma. Keep
        # undisturbed skin around every frame's tracked feathered mask.
        x, y, w, h = 816, 432, 288, 240
        if not np.all((self.boxes[:, :2] >= [x+8, y+8]) &
                      (self.boxes[:, 2:] <= [x+w-8, y+h-8])):
            raise ValueError("人物素材与局部口型范围不匹配")
        cache = Path(os.environ.get("ZHOU_MODEL_CACHE") or ROOT / "data" / "zhou-coreml")
        cache.mkdir(parents=True, exist_ok=True)
        stat = self.source.stat()
        # Keep the original default asset's cache key after moving it under assets/source.
        source_id = ROOT / "老周1.mp4" if self.source == SOURCE_DIR / "老周1.mp4" else self.source.resolve()
        identity = f"{source_id}:{stat.st_size}:{stat.st_mtime_ns}:{self.count}:{x},{y},{w},{h}"
        key = sha256(identity.encode()).hexdigest()[:20]
        path = cache / f"mouth-{key}.npy"
        shape = (self.count, h, w, 3)
        if path.is_file():
            try:
                array = np.load(path, mmap_mode="r", allow_pickle=False)
                if array.shape == shape and array.dtype == np.uint8:
                    return array
            except (OSError, ValueError, EOFError):
                pass
        # Each cache is derived from the same original 60fps frames (2*n);
        # publishing is atomic even if two local servers start concurrently.
        with tempfile.NamedTemporaryFile(dir=cache, prefix="mouth-", suffix=".tmp", delete=False) as tmp:
            scratch = Path(tmp.name)
        camera = cv2.VideoCapture(str(self.source))
        try:
            array = np.lib.format.open_memmap(scratch, mode="w+", dtype=np.uint8, shape=shape)
            for i in range(self.count):
                ok, frame = camera.read()
                if not ok or frame.shape[:2] != (1062, 1920):
                    raise ValueError("人物素材与局部口型底片不匹配")
                array[i] = frame[y:y+h, x:x+w]
                camera.grab()
            array.flush()
            del array
            os.replace(scratch, path)
        finally:
            camera.release()
            scratch.unlink(missing_ok=True)
        return np.load(path, mmap_mode="r", allow_pickle=False)

    def predict(self, positions, mels):
        faces = self.faces[positions]
        masked = faces.copy()
        masked[:, 48:] = 0
        tensor = np.concatenate((masked, faces), axis=3).transpose(0, 3, 1, 2).astype(np.float32) / 255
        output = self.session.run(None, {"target": np.ascontiguousarray(tensor),
                                         "source": np.ascontiguousarray(mels[:, None])})[0]
        predictions = []
        for image in output:
            face = np.clip(image.transpose(1, 2, 0) * 255, 0, 255).astype(np.uint8)
            aligned = cv2.resize(face, (320, 320), interpolation=cv2.INTER_CUBIC)
            predictions.append(aligned[self.cy - 48:self.cy + 68, self.cx - 85:self.cx + 85].copy())
        return predictions

    def composite(self, frame, predicted, pos, previous, origin=(0, 0)):
        # Transfer detail only from real patches of this particular person.
        # Only the lower-face ROI is regenerated; eyes, glasses, shoulders and room retain the source pixels.
        grey = cv2.cvtColor(predicted, cv2.COLOR_BGR2GRAY)
        feature = cv2.resize(grey[22:79, 16:154].astype(np.float32), (35, 16),
                             interpolation=cv2.INTER_AREA)
        feature = ((feature - feature.mean()) / max(23, feature.std())).ravel()
        costs = self.feature_power - (2 / feature.size) * (self.features @ feature)
        if previous is not None:
            costs += self.distance[np.minimum(abs(self.indices - previous - 1), self.count - 1)]
        selected = int(costs.argmin())
        donor = self.plates[selected]
        patch = predicted.astype(np.float32)
        difference = self.plates[pos].astype(np.float32) - patch
        patch += np.clip(np.median(difference[self.skin_ring], axis=0), -15, 15) * .8
        grey = cv2.cvtColor(np.uint8(np.clip(patch, 0, 255)), cv2.COLOR_BGR2GRAY)
        flow = cv2.calcOpticalFlowFarneback(grey, self.donor_gray[selected],
                                            None, .5, 3, 19, 4, 5, 1.1, 0)
        donor = cv2.remap(donor, self.x + flow[:, :, 0], self.y + flow[:, :, 1],
                          cv2.INTER_LINEAR, borderMode=cv2.BORDER_REPLICATE).astype(np.float32)
        low = cv2.GaussianBlur(donor, (0, 0), 5)
        soft = cv2.GaussianBlur(patch, (0, 0), 4)
        compatibility = np.exp(-np.square(cv2.cvtColor(soft - low, cv2.COLOR_BGR2GRAY) / 45))[..., None]
        patch += (low - soft) * compatibility * .44 + (donor - low) * (.28 + .52 * compatibility)
        x1, y1, x2, y2 = self.boxes[pos]
        size = (int(x2 - x1), int(y2 - y1))
        inverse = self.transforms[pos]
        tone = cv2.warpAffine(patch * self.mask[..., None], inverse, size)
        alpha = self.warp_alpha[pos]
        target = frame[y1-origin[1]:y2-origin[1], x1-origin[0]:x2-origin[0]]
        target[:] = np.clip(target * (1 - alpha) + tone, 0, 255).astype(np.uint8)
        return selected

    def render(self, source, output, offset, cancel, progressive=None, region_only=False):
        if cancel.exists():
            raise RenderCancelled()
        rate = source.rate
        first_pos = offset % self.count
        camera = None if region_only else cv2.VideoCapture(str(self.source))
        if camera is not None and not camera.isOpened():
            raise ValueError("无法读取老周1.mp4")
        origin = (self.region_info["x"], self.region_info["y"]) if region_only else (0, 0)
        def read_frame(index):
            pos = (first_pos + index) % self.count
            if region_only:
                return self.region[pos].copy()
            if index and pos == 0:
                camera.set(cv2.CAP_PROP_POS_FRAMES, 0)
            ok, frame = camera.read()
            if not ok:
                raise ValueError("老周1.mp4 与人脸模板不匹配")
            camera.grab()
            return frame
        temporary = progressive or output.with_name(output.name + ".partial")
        def infer(start):
            block = source.block(start)
            if block is None:
                return None
            count, mels, samples = block
            positions = [(first_pos + start + min(j, count - 1)) % self.count for j in range(BATCH)]
            return count, self.predict(positions, mels), samples

        future = None
        try:
            if camera is not None and first_pos:
                camera.set(cv2.CAP_PROP_POS_FRAMES, first_pos * 2)
            previous = None
            # Stream complete, independently decodable chunks as they are encoded.
            # fMP4 never rewrites data already read by a browser.
            options = {"movflags": "delay_moov+default_base_moof+frag_keyframe",
                       "frag_duration": "100000" if region_only else "180000", "flush_packets": "1"} if progressive else {}
            with temporary.open("wb", buffering=0) as sink, av.open(
                    sink, "w", format="mp4", options=options, buffer_size=8192) as mux:
                video = mux.add_stream("libx264", rate=FPS)
                video.width, video.height = (self.region.shape[2], self.region.shape[1]) if region_only else (1920, 1062)
                video.pix_fmt = "yuv420p"
                video.options = {"crf": "12" if region_only else "17", "preset": "ultrafast", "threads": "3", "g": "12",
                                 "keyint_min": "12", "sc_threshold": "0", "bf": "0", "tune": "zerolatency"}
                audio = mux.add_stream("aac", rate=rate)
                audio.layout, audio.bit_rate = "mono", 96000
                # Preserve packet order while encoding the previous HD frame in parallel
                # with mouth compositing. Only one frame can be outstanding.
                def encode_frame(frame, i, begin, samples):
                    vf = av.VideoFrame.from_ndarray(frame, format="bgr24")
                    vf.pts, vf.time_base = i, Fraction(1, FPS)
                    for packet in video.encode(vf):
                        mux.mux(packet)
                    if samples.size:
                        af = av.AudioFrame.from_ndarray(samples[None], format="fltp", layout="mono")
                        af.pts, af.sample_rate, af.time_base = begin, rate, Fraction(1, rate)
                        for packet in audio.encode(af):
                            mux.mux(packet)

                with ThreadPoolExecutor(max_workers=1, thread_name_prefix="video-encoder") as encoder, \
                        ThreadPoolExecutor(max_workers=1,thread_name_prefix="plate-decoder") as decoder:
                    decoded = decoder.submit(read_frame, 0)
                    encoded = None
                    future = self.pool.submit(infer, 0)
                    frame_count = 0
                    while future is not None:
                        block = future.result()
                        if block is None:
                            break
                        count, predictions, pcm = block
                        batch_start = frame_count * rate // FPS
                        future = self.pool.submit(infer, frame_count + BATCH) if count == BATCH else None
                        for j in range(count):
                            i = frame_count
                            frame_count += 1
                            if cancel.exists():
                                raise RenderCancelled()
                            pos = (first_pos + i) % self.count
                            frame = decoded.result()
                            decoded = decoder.submit(read_frame, i + 1)
                            previous = self.composite(frame, predictions[j], pos, previous, origin)
                            begin, end = i * rate // FPS, (i + 1) * rate // FPS
                            samples = pcm[begin - batch_start:end - batch_start]
                            if encoded is not None:
                                encoded.result()
                            encoded = encoder.submit(encode_frame, frame, i, begin, samples)
                    if encoded is not None:
                        encoded.result()
                for stream in (video, audio):
                    for packet in stream.encode():
                        mux.mux(packet)
            if cancel.exists():
                raise RenderCancelled()
            os.replace(temporary, output)
        finally:
            if camera is not None:
                camera.release()
            if future is not None:
                future.cancel()
            temporary.unlink(missing_ok=True)
        return frame_count


def emit(result):
    print(json.dumps(result, ensure_ascii=False), file=PROTOCOL, flush=True)


def run():
    try:
        head = TalkingHead()
    except Exception as exc:
        print(f"老周口型引擎启动失败：{type(exc).__name__}: {exc}", file=sys.stderr)
        emit({"ready": False, "error": "老周模型或视频运行环境不可用"})
        return
    emit({"ready": True, "region": head.region_info})
    for line in sys.stdin:
        try:
            job = json.loads(line)
            progressive = Path(job["progressive"]) if job.get("progressive") else None
            cancel = Path(job["cancel"])
            if "pcm" in job:
                source = StreamingInput(Path(job["pcm"]), Path(job["eof"]), cancel, job["rate"])
            else:
                source = WavInput(Path(job["wav"]))
            count = head.render(source, Path(job["output"]), int(job["offset"]), cancel, progressive, bool(job.get("region_only")))
            emit({"ok": True, "frames": count})
        except RenderCancelled:
            emit({"cancelled": True})
        except Exception as exc:
            print(f"老周视频合成失败：{type(exc).__name__}: {exc}", file=sys.stderr)
            emit({"error": "这句配音的视频未能生成"})
    head.pool.shutdown(wait=True, cancel_futures=True)


if __name__ == "__main__":
    run()
