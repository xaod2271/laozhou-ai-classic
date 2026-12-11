"""One continuous Bailian TTS task for a stream of text. Outputs mono, signed 16-bit PCM."""
import asyncio
import json
from struct import iter_unpack
from contextlib import aclosing, suppress
from uuid import uuid4

from backend.integrations.bailian_socket import open_bailian_socket
from websockets.asyncio.client import connect
from websockets.exceptions import WebSocketException


VOICE_URL = "wss://dashscope.aliyuncs.com/api-ws/v1/inference"
VOICE_MODEL = "qwen-audio-3.0-tts-flash"
SAMPLE_RATE = 24000


class VoiceStreamError(Exception):
    """Safe to display or log; upstream payloads may contain text or private identifiers."""


class WordClock:
    """Read Bailian's cumulative word lists on this single synthesis task's PCM clock."""
    def __init__(self):
        self.sentence = self.word_index = -1
        self.said = ""
        self.pending = []
        self.last_end = 0

    def update(self, output, elapsed=None):
        if not isinstance(output, dict):
            return
        sentence = output.get("sentence")
        if not isinstance(sentence, dict):
            return
        number = sentence.get("index")
        if type(number) is not int or number < self.sentence:
            return
        if number != self.sentence:
            self.sentence, self.word_index, self.said = number, -1, ""
        words = sentence.get("words")
        for word in words if isinstance(words, list) else ():
            if not isinstance(word, dict):
                continue
            index, end = word.get("end_index"), word.get("end_time")
            text = word.get("text")
            if (type(index) is int and index > self.word_index and type(end) is int
                    and end > 0 and end >= self.last_end and isinstance(text, str) and text):
                self.pending.append({"end": end / 1000, "text": text})
                self.word_index, self.last_end = index, end
                self.said += text
        if output.get("type") == "sentence-end" and elapsed is not None:
            # Some voices omit the last word or have no word annotations. Only
            # release the missing suffix once the actual sentence audio has ended.
            text = output.get("normalized_text") or output.get("original_text")
            if isinstance(text, str) and text.startswith(self.said) and len(text) > len(self.said):
                end = max(self.last_end / 1000, elapsed)
                self.pending.append({"end": end, "text": text[len(self.said):]})
                self.said = text
                self.last_end = round(end * 1000)

    def take(self):
        pending, self.pending = self.pending, []
        return pending


class TimedPCM(bytes):
    """Carry synthesis annotations through both cold and preconnected voice streams."""
    def __new__(cls, data, cues):
        block = super().__new__(cls, data)
        block.cues = cues
        return block


async def trim_leading_quiet(chunks, *, on_trim=None):
    """Omit only near-digital silence before the first sound, never an interior pause."""
    window = SAMPLE_RATE // 50 * 2  # 20 ms of 16-bit mono
    pending = bytearray()
    quiet = 0
    decided = False
    async for block in chunks:
        if decided:
            yield block
            continue
        pending.extend(block)
        while len(pending) >= quiet + window:
            section = pending[quiet:quiet + window]
            if any(abs(value) > 8 for (value,) in iter_unpack("<h", section)):
                decided = True
                break
            quiet += window
            if quiet >= 18 * window:
                decided = True
                break
        if decided:
            # Keep at least 60 ms before the earliest voice or breath.
            skipped = max(0, quiet - 3 * window)
            if on_trim is not None:
                on_trim(skipped / (2 * SAMPLE_RATE))
            yield bytes(pending[skipped:])
            pending.clear()
    if pending:
        yield bytes(pending)


async def stream_voice(texts, *, api_key, voice, instruction, standby=None):
    """Open immediately, accept ordered text fragments, and yield PCM chunks on one audio clock."""
    if not api_key or not voice:
        raise VoiceStreamError("请先配置百炼密钥和音色")
    if standby is not None:
        prepared = standby.take(texts, api_key, voice, instruction)
        if prepared is not None:
            async with aclosing(prepared) as audio:
                async for block in audio:
                    yield block
            return
    task_id = str(uuid4())

    def message(action, payload):
        return json.dumps({
            "header": {"action": action, "task_id": task_id, "streaming": "duplex"},
            "payload": payload,
        }, ensure_ascii=False)

    def event(packet):
        # Only the type and synthesis metadata leave this parser.
        try:
            message = json.loads(packet)
            header = message["header"]
            if header["task_id"] != task_id:
                raise ValueError()
            return header["event"], message.get("payload", {}).get("output")
        except (KeyError, ValueError, TypeError, UnicodeError):
            raise VoiceStreamError("百炼流式配音返回了无效事件") from None

    try:
        async with open_bailian_socket(connect, VOICE_URL, additional_headers={"Authorization": "Bearer " + api_key},
                           compression=None, open_timeout=6, close_timeout=1) as ws:
            await ws.send(message("run-task", {
                "task_group": "audio", "task": "tts", "function": "SpeechSynthesizer",
                "model": VOICE_MODEL,
                "parameters": {"text_type": "PlainText", "voice": voice, "instruction": instruction,
                               "format": "pcm", "sample_rate": SAMPLE_RATE, "word_timestamp_enabled": True},
                "input": {},
            }))
            first = await asyncio.wait_for(ws.recv(), 8)
            if not isinstance(first, str) or event(first)[0] != "task-started":
                raise VoiceStreamError("百炼未能启动流式配音")

            text_complete = False

            async def feed_text():
                nonlocal text_complete
                async for text in texts:
                    if text:
                        # The service buffers incomplete sentences and accepts multiple inputs per task.
                        await ws.send(message("continue-task", {"input": {"text": text}}))
                text_complete = True
                await ws.send(message("finish-task", {"input": {}}))

            async def receive_audio(output):
                carry = b""
                received = 0
                clock = WordClock()
                while True:
                    packet = await asyncio.wait_for(ws.recv(), 40)
                    if isinstance(packet, bytes):
                        block = carry + packet
                        end = len(block) - len(block) % 2
                        carry = block[end:]
                        if end:
                            received += end
                            cues = clock.take()
                            await output.put(TimedPCM(block[:end], cues) if cues else block[:end])
                    else:
                        kind, details = event(packet)
                        if kind == "result-generated":
                            clock.update(details, received / (2 * SAMPLE_RATE))
                        if kind == "task-failed":
                            raise VoiceStreamError("百炼流式配音任务失败")
                        if kind == "task-finished":
                            if not text_complete or carry or not received:
                                raise VoiceStreamError("百炼返回的配音不完整")
                            final = clock.take()
                            if final:
                                await output.put(TimedPCM(b"", final))
                            await output.put(None)
                            return

            output = asyncio.Queue(maxsize=12)

            async def run(action, *args):
                try:
                    await action(*args)
                except Exception as exc:
                    await output.put(exc)

            sender = asyncio.create_task(run(feed_text))
            receiver = asyncio.create_task(run(receive_audio, output))
            finished = False
            try:
                while True:
                    item = await output.get()
                    if isinstance(item, Exception):
                        raise item
                    if item is None:
                        finished = True
                        break
                    yield item
            finally:
                sender.cancel()
                receiver.cancel()
                await asyncio.gather(sender, receiver, return_exceptions=True)
                if not finished:
                    with suppress(OSError, WebSocketException, TimeoutError):
                        await asyncio.wait_for(ws.send(message("finish-task", {"input": {"directive": "cancel"}})), .3)
    except (OSError, TimeoutError, WebSocketException):
        raise VoiceStreamError("连接百炼流式配音服务失败或超时") from None


class _WaitingVoice:
    """Allow the normal protocol to handshake while its text producer is still empty."""

    def __init__(self, api_key, voice, instruction):
        self.config = (api_key, voice, instruction)
        self.input = asyncio.get_running_loop().create_future()
        self.audio = stream_voice(self._text(), api_key=api_key, voice=voice, instruction=instruction)
        self.first = asyncio.create_task(anext(self.audio))
        self.timer = None

    async def _text(self):
        texts = await self.input
        async for part in texts:
            yield part

    async def close(self):
        if not self.first.done():
            self.first.cancel()
        await asyncio.gather(self.first, return_exceptions=True)
        await self.audio.aclose()

    async def use(self, texts):
        # A freshly claimed idle socket can have expired at the provider already.
        # Preserve tokens independently of its sender, in order, until first audio.
        # The application bounds each synthesis group to a few hundred characters.
        parts = []
        changed = asyncio.Event()

        async def collect():
            try:
                async for part in texts:
                    parts.append(part)
                    changed.set()
            finally:
                changed.set()

        collected = asyncio.create_task(collect())

        async def from_start():
            index = 0
            while True:
                while index < len(parts):
                    yield parts[index]
                    index += 1
                if collected.done():
                    await collected
                    return
                changed.clear()
                await changed.wait()

        try:
            self.input.set_result(from_start())
            try:
                first = await self.first
            except VoiceStreamError:
                await self.close()
                api_key, voice, instruction = self.config
                retry = stream_voice(from_start(), api_key=api_key, voice=voice, instruction=instruction)
                async with aclosing(retry):
                    async for block in retry:
                        yield block
            else:
                yield first
                async for block in self.audio:
                    yield block
        finally:
            if not collected.done():
                collected.cancel()
            await asyncio.gather(collected, return_exceptions=True)
            await self.close()


class WarmVoice:
    """At most one authenticated, empty speech task, prepared only on microphone use."""

    def __init__(self, ttl=12.0):
        self.ttl = ttl
        self.slot = None
        self.closing = set()
        self.closed = False

    def _drop(self, slot):
        if self.slot is not slot:
            return
        self.slot = None
        slot.timer.cancel()
        cleanup = asyncio.create_task(slot.close())
        self.closing.add(cleanup)
        cleanup.add_done_callback(self.closing.discard)

    def prepare(self, *, api_key, voice, instruction):
        if self.closed or not api_key or not voice:
            return
        if self.slot is not None:
            if self.slot.config == (api_key, voice, instruction):
                return
            self._drop(self.slot)
        slot = _WaitingVoice(api_key, voice, instruction)
        self.slot = slot
        # The upstream has its own idle limit. Expire the empty task first, even
        # when the tab disappears. While idle there is no transcript or audio.
        slot.timer = asyncio.get_running_loop().call_later(self.ttl, self._drop, slot)
        slot.first.add_done_callback(lambda _: self._drop(slot))

    def take(self, texts, api_key, voice, instruction):
        slot = self.slot
        if slot is None or slot.config != (api_key, voice, instruction):
            return None
        if slot.first.done() or asyncio.get_running_loop().time() >= slot.timer.when():
            self._drop(slot)
            return None
        self.slot = None
        slot.timer.cancel()
        return slot.use(texts)

    async def close(self):
        self.closed = True
        if self.slot is not None:
            self._drop(self.slot)
        if self.closing:
            await asyncio.gather(*list(self.closing), return_exceptions=True)
