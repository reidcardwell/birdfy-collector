"""The one provider interface. Nothing outside a provider's own module knows which one is in use."""

import asyncio
import importlib
import io

from PIL import Image, ImageOps

TIMEOUT = 120
MAX_PHOTOS = 4
MAX_SIDE = 1600
MODULES = {"openai-compatible": "openai_compatible", "anthropic": "anthropic_api",
           "claude-cli": "claude_cli"}


class ProviderError(Exception):
    """A failed AI call. The reason is short and safe to show: never a key or a response body."""


def prepare_photos(photos: list[bytes]) -> list[bytes]:
    """At most 4 photos, scaled to 1600 px on the long side, saved again as JPEG with no metadata."""
    out = []
    for raw in photos[:MAX_PHOTOS]:
        try:
            with Image.open(io.BytesIO(raw)) as im:
                im = ImageOps.exif_transpose(im).convert("RGB")
                im.thumbnail((MAX_SIDE, MAX_SIDE))
                buf = io.BytesIO()
                im.save(buf, "JPEG", quality=85)
        except Exception:  # noqa: BLE001 - any decode failure is the same answer
            raise ProviderError("a photo could not be read as an image") from None
        out.append(buf.getvalue())
    if not out:
        raise ProviderError("there are no photos to send")
    return out


class Provider:
    name = ""

    def __init__(self, model: str | None):
        self.model = model

    async def ask(self, photos: list[bytes], prompt: str) -> str:
        images = await asyncio.to_thread(prepare_photos, photos)
        try:
            return await asyncio.wait_for(self._call(images, prompt), TIMEOUT)
        except TimeoutError:
            raise ProviderError(f"no answer within {TIMEOUT} seconds") from None

    async def _call(self, images: list[bytes], prompt: str) -> str:
        raise NotImplementedError


def get_provider(settings) -> tuple[Provider | None, str | None]:
    """Returns (provider, None), or (None, the reason there is none)."""
    if not settings.ai_usable:
        why = next((p.message for p in getattr(settings, "warnings", [])
                    if p.key.startswith("ai_")), None)
        return None, why or "no AI provider is set up"
    module = MODULES.get(settings.ai_provider)
    if module is None:
        return None, "no AI provider is set up"
    return importlib.import_module(f"{__package__}.{module}").make(settings), None
