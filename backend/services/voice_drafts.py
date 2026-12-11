"""Short-lived, read-only LLM preparation for one confirmed microphone segment."""
import asyncio
import json
from contextlib import aclosing
from uuid import uuid4


def snapshot(payload):
    # model_deltas adds a speaking instruction in place after this comparison point.
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


class VoiceDraft:
    def __init__(self, text):
        self.text = text
        self.token = str(uuid4())
        self.signature = None
        self.failed = False
        self.queue = asyncio.Queue(maxsize=16)
        self.task = self.expiry = None

    async def produce(self, prepare):
        try:
            payload, generate = await prepare(self.text)
            self.signature = snapshot(payload)
            async with aclosing(generate(payload)) as stream:
                async for delta in stream:
                    await self.queue.put(delta)
            await self.queue.put(None)
        except Exception as exc:
            self.failed = True
            await self.queue.put(exc)

    async def deltas(self):
        while (value := await self.queue.get()) is not None:
            if isinstance(value, Exception):
                raise value
            yield value

    def cancel(self):
        if self.expiry:
            self.expiry.cancel()
        if self.task and not self.task.done():
            self.task.cancel()


class DraftBroker:
    def __init__(self):
        self.pending = {}
        self.tasks = set()

    def start(self, text, prepare):
        if len(self.pending) >= 4:
            return None
        draft = VoiceDraft(text)
        self.pending[draft.token] = draft
        draft.task = asyncio.create_task(draft.produce(prepare))
        self.tasks.add(draft.task)
        draft.task.add_done_callback(self.tasks.discard)
        # Even if the browser disappears without sending a final request, release the connection.
        draft.expiry = asyncio.get_running_loop().call_later(3, self.discard, draft.token)
        return draft.token

    def discard(self, token):
        draft = self.pending.pop(token, None)
        if draft:
            draft.cancel()

    def claim(self, token, text, payload):
        draft = self.pending.pop(str(token), None)
        if not draft:
            return None
        draft.expiry.cancel()
        if draft.failed or draft.text != text or draft.signature != snapshot(payload):
            draft.cancel()
            return None
        return draft

    def discard_pending(self):
        for token in list(self.pending):
            self.discard(token)

    async def close(self):
        self.discard_pending()
        tasks = list(self.tasks)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
