"""The Anthropic API, through its official SDK."""

import base64

import anthropic

from birdfy_collector import redact
from birdfy_collector.ai.base import Provider, ProviderError


class AnthropicAPI(Provider):
    name = "anthropic"

    def __init__(self, model, key, url=None):
        super().__init__(model)
        redact.register(key)
        self.client = anthropic.AsyncAnthropic(api_key=key, base_url=url or None, max_retries=0)

    async def _call(self, images, prompt):
        content = [{"type": "image", "source": {"type": "base64", "media_type": "image/jpeg",
                                                "data": base64.b64encode(i).decode()}}
                   for i in images] + [{"type": "text", "text": prompt}]
        try:
            msg = await self.client.messages.create(
                model=self.model, max_tokens=1024,
                messages=[{"role": "user", "content": content}])
        except anthropic.APIStatusError as e:
            raise ProviderError(f"the Anthropic API returned HTTP {e.status_code}") from None
        except anthropic.APIError:
            raise ProviderError("could not reach the Anthropic API") from None
        if msg.stop_reason == "refusal":
            raise ProviderError("the AI refused")
        if msg.stop_reason == "max_tokens":
            raise ProviderError("the answer was cut off")
        text = "".join(b.text for b in msg.content if b.type == "text")
        if not text.strip():
            raise ProviderError("the AI sent an empty answer")
        return text


def make(settings):
    return AnthropicAPI(settings.ai_model, settings.ai_key, settings.ai_url)
