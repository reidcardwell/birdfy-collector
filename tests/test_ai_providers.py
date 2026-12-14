"""One shared set of tests, run against all three providers."""

import asyncio
import base64
import io
import json
import os
import stat
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from aiohttp import web
from PIL import Image

from birdfy_collector.ai import answer, base
from birdfy_collector.ai.base import ProviderError, get_provider

KEY = "sk-test-SECRET-0123456789"
BODY_MARKER = "UPSTREAM-BODY-MARKER"
GOOD = json.dumps({"birds": [{"species": "Northern Cardinal", "sex": "male",
                              "confidence": 0.9, "reasons": "red crest"}]})
TEXTS = {"good": GOOD, "fenced": f"```json\n{GOOD}\n```", "malformed": "I think it is a cardinal"}
KINDS = ["openai-compatible", "anthropic", "claude-cli"]


def jpeg(size=(64, 48), exif=False):
    buf = io.BytesIO()
    im = Image.new("RGB", size, (30, 120, 60))
    if exif:
        e = Image.Exif()
        e[0x010F] = "SecretCameraMaker"
        im.save(buf, "JPEG", exif=e)
    else:
        im.save(buf, "JPEG")
    return buf.getvalue()


def settings_for(kind, url=None, key=KEY, model="test-model"):
    values = {"ai_provider": kind, "ai_url": url, "ai_model": model, "ai_key": key,
              "ai_usable": True, "warnings": []}
    return SimpleNamespace(**values)


class Rig:
    """A fake service for one provider kind. `mode` is good, fenced, malformed, refusal,
    error or timeout. `requests` holds what the provider sent."""

    def __init__(self, kind):
        self.kind, self.requests = kind, []

    def images(self) -> list[bytes]:
        raise NotImplementedError


class WebRig(Rig):
    mode = "good"

    async def start(self, aiohttp_server):
        app = web.Application()
        path = "/v1/chat/completions" if self.kind == "openai-compatible" else "/v1/messages"
        app.router.add_post(path, self.handle)
        self.server = await aiohttp_server(app)
        base_url = str(self.server.make_url("/v1"))
        if self.kind == "anthropic":
            base_url = str(self.server.make_url(""))
        self.settings = settings_for(self.kind, url=base_url)
        return self

    async def handle(self, request):
        self.requests.append({"headers": {k.lower(): v for k, v in request.headers.items()}, "body": await request.json()})
        if self.mode == "error":
            return web.Response(status=500, text=f"{BODY_MARKER} {KEY}")
        if self.mode == "timeout":
            await asyncio_sleep(30)
        text = TEXTS.get(self.mode, "")
        if self.kind == "openai-compatible":
            msg = {"role": "assistant", "content": text}
            finish = "stop"
            if self.mode == "refusal":
                msg, finish = {"role": "assistant", "content": None,
                               "refusal": f"{BODY_MARKER} no"}, "stop"
            return web.json_response({"choices": [{"message": msg, "finish_reason": finish}]})
        stop = "refusal" if self.mode == "refusal" else "end_turn"
        content = [] if self.mode == "refusal" else [{"type": "text", "text": text}]
        return web.json_response({
            "id": "msg_1", "type": "message", "role": "assistant", "model": "test-model",
            "content": content, "stop_reason": stop, "stop_sequence": None,
            "usage": {"input_tokens": 1, "output_tokens": 1}})

    def images(self):
        body = self.requests[-1]["body"]
        content = body["messages"][0]["content"]
        out = []
        for part in content:
            if part["type"] == "image_url":
                out.append(base64.b64decode(part["image_url"]["url"].split(",", 1)[1]))
            elif part["type"] == "image":
                out.append(base64.b64decode(part["source"]["data"]))
        return out


async def asyncio_sleep(seconds):
    import asyncio
    await asyncio.sleep(seconds)


FAKE_CLAUDE = """\
#!{python}
import json, os, shutil, subprocess, sys
rec = {rec!r}
mode = {mode!r}
prompt = sys.stdin.read()
folder = os.getcwd()
files = sorted(os.listdir(folder))
os.makedirs(rec + "/photos", exist_ok=True)
for f in files:
    shutil.copy(os.path.join(folder, f), rec + "/photos/" + f)
json.dump({{"argv": sys.argv[1:], "env": dict(os.environ), "cwd": folder, "files": files,
           "prompt": prompt}}, open(rec + "/call.json", "w"))
if mode == "error":
    print("{marker}")
    sys.exit(3)
if mode == "timeout":
    child = subprocess.Popen(["sleep", "60"])
    open(rec + "/child.pid", "w").write(str(child.pid))
    child.wait()
texts = {texts!r}
out = {{"type": "result", "is_error": mode == "refusal",
       "result": "{marker}" if mode == "refusal" else texts.get(mode, "")}}
print(json.dumps(out))
"""


class CliRig(Rig):
    def __init__(self, kind, tmp_path, monkeypatch):
        super().__init__(kind)
        self.tmp, self.mp = tmp_path, monkeypatch
        self.rec = tmp_path / "rec"
        self.bin = tmp_path / "bin"
        self.bin.mkdir()
        self.settings = settings_for(kind, key=None)

    @property
    def mode(self):
        return self._mode

    @mode.setter
    def mode(self, mode):
        self._mode = mode
        script = self.bin / "claude"
        script.write_text(FAKE_CLAUDE.format(python=sys.executable, rec=str(self.rec), mode=mode,
                                             texts=TEXTS, marker=BODY_MARKER))
        script.chmod(script.stat().st_mode | stat.S_IXUSR)
        self.mp.setenv("PATH", f"{self.bin}:{os.environ['PATH']}")

    @property
    def call(self):
        return json.loads((self.rec / "call.json").read_text())

    def images(self):
        return [p.read_bytes() for p in sorted((self.rec / "photos").iterdir())]


@pytest.fixture(params=KINDS)
async def rig(request, aiohttp_server, tmp_path, monkeypatch):
    monkeypatch.setattr(base, "TIMEOUT", 1.5)
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path / "tmp"))
    (tmp_path / "tmp").mkdir()
    if request.param == "claude-cli":
        r = CliRig(request.param, tmp_path, monkeypatch)
    else:
        r = await WebRig(request.param).start(aiohttp_server)
    r.mode = "good"
    return r


def provider_of(rig):
    provider, why = get_provider(rig.settings)
    assert why is None
    if rig.settings.ai_provider == "anthropic":  # make() never sends ai_url; tests inject it
        from birdfy_collector.ai.anthropic_api import AnthropicAPI
        return AnthropicAPI(rig.settings.ai_model, rig.settings.ai_key, rig.settings.ai_url)
    return provider


async def run(rig, mode, photos=None):
    rig.mode = mode
    provider = provider_of(rig)
    return answer.check_answer(await provider.ask(photos or [jpeg()], answer.PROMPT))


# ---- the shared set (AC14) ----

async def test_good_answer(rig):
    result = await run(rig, "good")
    assert result["birds"][0]["species"] == "Northern Cardinal"
    assert result["no_bird"] is False


async def test_fenced_answer(rig):
    assert (await run(rig, "fenced"))["birds"][0]["sex"] == "male"


async def test_malformed_text(rig):
    with pytest.raises(ProviderError, match="expected format"):
        await run(rig, "malformed")


async def test_refusal(rig):
    with pytest.raises(ProviderError) as e:
        await run(rig, "refusal")
    assert BODY_MARKER not in str(e.value)


async def test_server_error(rig):
    with pytest.raises(ProviderError) as e:
        await run(rig, "error")
    msg = str(e.value)
    assert BODY_MARKER not in msg and KEY not in msg
    assert "500" in msg or "exit 3" in msg


async def test_timeout(rig):
    started = time.monotonic()
    with pytest.raises(ProviderError, match="no answer within"):
        await run(rig, "timeout")
    assert time.monotonic() - started < 10


async def test_prompt_and_model_are_sent(rig):
    await run(rig, "good")
    if rig.kind == "claude-cli":
        assert answer.PROMPT in rig.call["prompt"]
        argv = rig.call["argv"]
        assert argv[argv.index("--model") + 1] == "test-model"
    else:
        body = rig.requests[-1]["body"]
        assert body["model"] == "test-model"
        texts = [p["text"] for p in body["messages"][0]["content"] if p["type"] == "text"]
        assert answer.PROMPT in texts


async def test_photos_are_scaled_limited_and_stripped(rig):
    photos = [jpeg((3200, 1800), exif=True)] + [jpeg((100, 80)) for _ in range(5)]
    assert b"SecretCameraMaker" in photos[0]
    await run(rig, "good", photos)
    sent = rig.images()
    assert len(sent) == 4
    first = Image.open(io.BytesIO(sent[0]))
    assert first.format == "JPEG" and first.size == (1600, 900)
    for raw in sent:
        assert b"SecretCameraMaker" not in raw
        assert not Image.open(io.BytesIO(raw)).getexif()


async def test_error_never_holds_the_key(rig):
    for mode in ("error", "refusal", "malformed"):
        with pytest.raises(ProviderError) as e:
            await run(rig, mode)
        assert KEY not in str(e.value) and KEY not in repr(e.value)


# ---- per provider details ----

async def test_openai_request_and_key(aiohttp_server):
    rig = await WebRig("openai-compatible").start(aiohttp_server)
    await provider_of(rig).ask([jpeg()], "describe")
    req = rig.requests[0]
    assert req["headers"]["authorization"] == f"Bearer {KEY}"
    parts = req["body"]["messages"][0]["content"]
    assert parts[0] == {"type": "text", "text": "describe"}
    assert parts[1]["image_url"]["url"].startswith("data:image/jpeg;base64,")

    rig2 = await WebRig("openai-compatible").start(aiohttp_server)
    rig2.settings = settings_for("openai-compatible", url=rig2.settings.ai_url, key=None)
    await provider_of(rig2).ask([jpeg()], "describe")
    assert "authorization" not in rig2.requests[0]["headers"]


async def test_anthropic_request(aiohttp_server):
    rig = await WebRig("anthropic").start(aiohttp_server)
    await provider_of(rig).ask([jpeg()], "describe")
    req = rig.requests[0]
    assert req["headers"]["authorization"] == f"Bearer {KEY}"
    content = req["body"]["messages"][0]["content"]
    assert content[0]["source"]["media_type"] == "image/jpeg"
    assert content[-1] == {"type": "text", "text": "describe"}


async def test_anthropic_cut_off_answer(aiohttp_server):
    async def handle(request):
        return web.json_response({
            "id": "m", "type": "message", "role": "assistant", "model": "x",
            "content": [{"type": "text", "text": '{"birds": ['}], "stop_reason": "max_tokens",
            "stop_sequence": None, "usage": {"input_tokens": 1, "output_tokens": 1}})
    app = web.Application()
    app.router.add_post("/v1/messages", handle)
    server = await aiohttp_server(app)
    provider = provider_of(SimpleNamespace(settings=settings_for("anthropic",
                                                                 url=str(server.make_url("")))))
    with pytest.raises(ProviderError, match="cut off"):
        await provider.ask([jpeg()], "x")


async def test_openai_cut_off_answer(aiohttp_server):
    async def handle(request):
        return web.json_response({"choices": [{"message": {"content": "{"},
                                               "finish_reason": "length"}]})
    app = web.Application()
    app.router.add_post("/v1/chat/completions", handle)
    server = await aiohttp_server(app)
    provider = provider_of(SimpleNamespace(
        settings=settings_for("openai-compatible", url=str(server.make_url("/v1")))))
    with pytest.raises(ProviderError, match="cut off"):
        await provider.ask([jpeg()], "x")


async def test_cli_runs_isolated_and_cleans_up(tmp_path, monkeypatch):
    rig = CliRig("claude-cli", tmp_path, monkeypatch)
    (tmp_path / "tmp").mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path / "tmp"))
    for name in ("ANTHROPIC_API_KEY", "BIRDFY_AI_KEY", "AWS_SECRET_ACCESS_KEY", "GITHUB_TOKEN"):
        monkeypatch.setenv(name, "TOP-SECRET-VALUE")
    rig.mode = "good"
    await provider_of(rig).ask([jpeg(), jpeg()], "describe")
    call = rig.call
    for flag in ("-p", "--restricted", "--strict-mcp-config", "--no-session-persistence"):
        assert flag in call["argv"]
    argv = call["argv"]
    assert argv[argv.index("--tools") + 1] == "Read"
    assert argv[argv.index("--output-format") + 1] == "json"
    assert set(call["env"]) <= {"PATH", "HOME", "USER", "LANG", "TMPDIR"}
    assert "TOP-SECRET-VALUE" not in json.dumps(call)
    assert call["files"] == ["photo1.jpg", "photo2.jpg"]
    assert call["cwd"].startswith(str(tmp_path / "tmp"))
    assert not Path(call["cwd"]).exists()
    assert list((tmp_path / "tmp").iterdir()) == []


@pytest.mark.parametrize("mode", ["error", "refusal", "malformed", "timeout"])
async def test_cli_folder_is_removed_on_every_outcome(tmp_path, monkeypatch, mode):
    rig = CliRig("claude-cli", tmp_path, monkeypatch)
    (tmp_path / "tmp").mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path / "tmp"))
    monkeypatch.setattr(base, "TIMEOUT", 1.5)
    rig.mode = mode
    try:
        await run(rig, mode)
    except ProviderError:
        pass
    assert not Path(rig.call["cwd"]).exists()
    assert list((tmp_path / "tmp").iterdir()) == []


async def test_cli_timeout_kills_the_process_group(tmp_path, monkeypatch):
    rig = CliRig("claude-cli", tmp_path, monkeypatch)
    monkeypatch.setattr(base, "TIMEOUT", 1.5)
    with pytest.raises(ProviderError):
        await run(rig, "timeout")
    pid = int((rig.rec / "child.pid").read_text())
    for _ in range(50):
        try:
            state = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0]
        except FileNotFoundError:
            return
        if state == "Z":
            return
        await asyncio.sleep(0.1)
    pytest.fail("the child of `claude` survived the timeout")


async def test_cli_missing_program(tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", str(tmp_path))
    with pytest.raises(ProviderError, match="could not run"):
        await provider_of(SimpleNamespace(settings=settings_for("claude-cli", key=None))).ask(
            [jpeg()], "x")


# ---- base ----

def test_get_provider_gives_the_reason():
    warning = SimpleNamespace(key="ai_key", message="needs an API key; AI is off until fixed")
    s = SimpleNamespace(ai_usable=False, ai_provider="anthropic", warnings=[warning])
    assert get_provider(s) == (None, "needs an API key; AI is off until fixed")
    s = SimpleNamespace(ai_usable=False, ai_provider="none", warnings=[])
    assert get_provider(s) == (None, "no AI provider is set up")


async def test_no_photos_and_unreadable_photos(tmp_path, monkeypatch):
    provider = provider_of(SimpleNamespace(settings=settings_for("claude-cli", key=None)))
    with pytest.raises(ProviderError, match="no photos"):
        await provider.ask([], "x")
    with pytest.raises(ProviderError, match="could not be read"):
        await provider.ask([b"not an image"], "x")


def test_ai_test_command(monkeypatch, capsys, tmp_path):
    from birdfy_collector.commands import ai_test

    assert ai_test.SAMPLE.exists()
    Image.open(ai_test.SAMPLE).verify()

    class Fake(base.Provider):
        name, answer = "fake", GOOD

        async def _call(self, images, prompt):
            assert len(images) == 1
            return self.answer

    fake = Fake("m")
    monkeypatch.setattr(base, "get_provider", lambda s: (fake, None))
    assert ai_test.run(None, None) == 0
    out = capsys.readouterr().out
    assert "fake" in out and "Northern Cardinal" in out and "not accuracy" in out
    fake.answer = "nonsense"
    assert ai_test.run(None, None) == 1
    monkeypatch.setattr(base, "get_provider", lambda s: (None, "no AI provider is set up"))
    assert ai_test.run(None, None) == 1
    assert "no AI provider is set up" in capsys.readouterr().out


def test_anthropic_ignores_a_leftover_ai_url():
    provider, why = get_provider(settings_for("anthropic", url="https://old.example.test/v1"))
    assert why is None
    assert "old.example.test" not in str(provider.client.base_url)
