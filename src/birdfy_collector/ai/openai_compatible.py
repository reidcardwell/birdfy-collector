"""Any address that speaks the chat completions format with image input."""

import base64

import aiohttp

from birdfy_collector import redact
from birdfy_collector.ai.base import Provider, ProviderError


class OpenAICompatible(Provider):
    name = "openai-compatible"

    def __init__(self, url, model, key):
        super().__init__(model)
        self.url = url.rstrip("/") + "/chat/completions"
        self.key = key
        redact.register(key)

    async def _call(self, images, prompt):
        parts = [{"type": "text", "text": prompt}] + [
            {"type": "image_url",
             "image_url": {"url": "data:image/jpeg;base64," + base64.b64encode(i).decode()}}
            for i in images]
        body = {"model": self.model, "max_tokens": 1024,
                "messages": [{"role": "user", "content": parts}]}
        headers = {"Authorization": f"Bearer {self.key}"} if self.key else {}
        try:
            async with aiohttp.ClientSession() as http, \
                    http.post(self.url, json=body, headers=headers) as resp:
                if resp.status != 200:
                    raise ProviderError(f"the AI service returned HTTP {resp.status}")
                data = await resp.json(content_type=None)
        except aiohttp.ClientError:
            raise ProviderError("could not reach the AI service") from None
        except ValueError:
            raise ProviderError("the AI service sent something unreadable") from None
        try:
            choice = data["choices"][0]
            msg = choice["message"]
            finish, content = choice.get("finish_reason"), msg.get("content")
        except (KeyError, IndexError, TypeError, AttributeError):
            raise ProviderError("the AI service sent something unexpected") from None
        if msg.get("refusal") or finish == "content_filter":
            raise ProviderError("the AI service refused")
        if finish == "length":
            raise ProviderError("the answer was cut off")
        if isinstance(content, list):
            content = "".join(p.get("text", "") for p in content if isinstance(p, dict))
        if not isinstance(content, str) or not content.strip():
            raise ProviderError("the AI service sent an empty answer")
        return content


def make(settings):
    return OpenAICompatible(settings.ai_url, settings.ai_model, settings.ai_key)
