"""Synthetic webhook adapter. No live repository access."""
import asyncio
import hashlib
import hmac
import json

class EventReceiver:
    def __init__(self, dispatcher, secret):
        if not secret:
            raise ValueError("Webhook secret required")
        self.dispatcher = dispatcher
        self.secret = secret
        self.dispatch_lock = asyncio.Lock()

    async def receive(self, delivery, body, signature):
        expected = "sha256=" + hmac.new(
            self.secret, body, hashlib.sha256).hexdigest()
        if not hmac.compare_digest(expected, signature):
            raise PermissionError("Invalid signature")
        event = json.loads(body)
        if event.get("action") != "ready":
            return False
        key = event["task"]
        if not isinstance(key, str) or not key or not delivery:
            raise ValueError("Missing task or delivery")
        accepted = await self.dispatcher.submit(delivery, key)
        if accepted:
            async with self.dispatch_lock:
                await self.dispatcher.dispatch()
        return accepted
