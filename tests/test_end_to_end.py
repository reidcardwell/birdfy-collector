"""The whole program, running, with a unique canary in every secret and every serial. Nothing
may carry a canary out: not the logs, stdout, stderr, MQTT, the page, a stored error or the
diagnostics (AC20). The fake Birdfy server, a fake broker client and a fake AI provider stand in
for every outside service; nothing here reaches a real one."""

import asyncio
import hashlib
import json
import logging
import socket
import time
from types import SimpleNamespace

import aiohttp
import pytest
from aiohttp import web
from fake_birdfy import FakeBirdfy, LocalResolver
from test_ai_service import GOOD, Fake
from test_mqtt import FakeClient, until
from test_service import Clock, add_event

from birdfy_collector import cli, redact
from birdfy_collector import db as dbm
from birdfy_collector.ai import base
from birdfy_collector.api import BirdfyApi, BirdfyError, Endpoints, hash_password
from birdfy_collector.ids import public_id
from birdfy_collector.parts import mqtt as mqtt_part
from birdfy_collector.service import Service
from birdfy_collector.session import SessionStore
from birdfy_collector.settings import load

TAG = "ZQCANARY7"
PASSWORD = f"pw-{TAG}-birdfy"
MD5 = hashlib.md5(PASSWORD.encode()).hexdigest()
TOKEN = f"tok-{TAG}-session"
SIGNATURE = f"sig{TAG}link"
AI_KEY = f"sk-{TAG}-ai"
MQTT_PASSWORD = f"mq-{TAG}-broker"
PAGE_PASSWORD = f"pg-{TAG}-page"
EMAIL = f"owner.{TAG.lower()}@example.test"
SERIALS = (f"{TAG}FEEDERAAA1", f"{TAG}FEEDERBBB2")
CANARIES = {"password": PASSWORD, "md5": MD5, "token": TOKEN, "link signature": SIGNATURE,
            "ai key": AI_KEY, "mqtt password": MQTT_PASSWORD, "page password": PAGE_PASSWORD,
            "serial a": SERIALS[0], "serial b": SERIALS[1]}
SIGNED_LINK = f"https://photos.example.test/p.jpg?X-Amz-Signature={SIGNATURE}"
HOUR = 3600
COLLECTED = "SELECT COUNT(*) FROM run WHERE job = 'collect' AND finished IS NOT NULL"


class Cloud(FakeBirdfy):
    """The fake Birdfy with a canary session token and link signature. `hold` makes a photo
    download wait (until the client goes away) so a test can stop the program inside one."""

    def __init__(self):
        super().__init__()
        self.hold = False
        self.holding, self.release = asyncio.Event(), asyncio.Event()

    async def _login(self, request):
        self._note(request)
        body = await request.json()
        if body.get("username") != self.email or body.get("password") != self.password_hash:
            return web.json_response({"ret": 1001, "msg": "bad credentials"}, status=401)
        self.logins += 1
        self.token = TOKEN
        self.known_tokens.add(TOKEN)
        return web.json_response({"ret": 0, "token": TOKEN, "userID": self.user_id,
                                  "region": self.region,
                                  "localEndpoint": "https://localweb.nvts.co"})

    def photo_url(self, name):
        return f"http://127.0.0.1:{self.port}/photo/{name}?X-Amz-Signature={SIGNATURE}"

    async def _photo(self, request):
        if self.hold:
            self.holding.set()
            await self.release.wait()
        return await super()._photo(request)


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class Program:
    """A running service on the fake cloud, as `serve` would build it."""

    def __init__(self, data_dir, cloud, http, *, mqtt=True, ai=True):
        self.cloud, self.dir, self.port, self.http = cloud, data_dir, free_port(), http
        self.env = {
            "BIRDFY_COLLECTOR_BIRDFY_EMAIL": EMAIL, "BIRDFY_COLLECTOR_BIRDFY_PASSWORD": PASSWORD,
            "BIRDFY_COLLECTOR_DATA_DIR": str(data_dir), "BIRDFY_COLLECTOR_MIN_FREE_GB": "0",
            "BIRDFY_COLLECTOR_KEEP_UNMARKED_DAYS": "0", "BIRDFY_COLLECTOR_TIME_ZONE": "UTC",
            "BIRDFY_COLLECTOR_PAGE_ACCESS": "password",
            "BIRDFY_COLLECTOR_PAGE_PASSWORD": PAGE_PASSWORD,
            "BIRDFY_COLLECTOR_LISTEN_ADDRESS": "127.0.0.1",
            "BIRDFY_COLLECTOR_LISTEN_PORT": str(self.port),
        }
        if mqtt:
            self.env.update({"BIRDFY_COLLECTOR_MQTT_HOST": "broker.test",
                             "BIRDFY_COLLECTOR_MQTT_USERNAME": "ha",
                             "BIRDFY_COLLECTOR_MQTT_PASSWORD": MQTT_PASSWORD})
        if ai:
            self.env.update({"BIRDFY_COLLECTOR_AI_PROVIDER": "openai-compatible",
                             "BIRDFY_COLLECTOR_AI_URL": "http://ai.example.test/v1",
                             "BIRDFY_COLLECTOR_AI_MODEL": "model-x",
                             "BIRDFY_COLLECTOR_AI_KEY": AI_KEY})
        self.settings = load(self.env)
        assert not self.settings.errors, self.settings.errors
        self.clock = Clock(time.time())
        self.origin = f"http://127.0.0.1:{self.port}"

    async def start(self):
        self.db = dbm.connect(self.dir)
        self.api = BirdfyApi(self.http, EMAIL, hash_password(PASSWORD),
                             SessionStore(self.dir, EMAIL), Endpoints("http", self.cloud.port))
        self.svc = Service(self.settings, self.db, self.clock, self.api, backoff=(0.05,))
        self.task = asyncio.create_task(self.svc.run())
        await self.svc.started.wait()
        self.browser = aiohttp.ClientSession(cookie_jar=aiohttp.CookieJar(unsafe=True))

    async def stop(self):
        self.svc.stop()
        await asyncio.wait_for(self.task, 15)
        await self.browser.close()
        self.db.close()

    def one(self, sql, *args):
        return self.db.execute(sql, args).fetchone()[0]

    async def post(self, path, body):
        resp = await self.browser.post(self.origin + path, json=body,
                                       headers={"Origin": self.origin})
        return resp.status, await resp.json()

    async def get(self, path):
        resp = await self.browser.get(self.origin + path)
        return resp.status, await resp.text()

    async def log_in(self):
        for _ in range(100):  # the page may still be starting
            try:
                resp = await self.browser.post(
                    self.origin + "/login", data={"password": PAGE_PASSWORD},
                    headers={"Origin": self.origin}, allow_redirects=False)
                assert resp.status == 303
                return
            except aiohttp.ClientConnectionError:
                await asyncio.sleep(0.05)
        raise AssertionError("the page never started")

    async def collect_next(self, runs):
        """Move the clock past the interval, let the schedule collect, wait for the run to end."""
        self.clock.t += 2 * HOUR
        self.svc.wake()
        await until(lambda: self.one(COLLECTED) == runs, 15)


@pytest.fixture
async def world(tmp_path, monkeypatch, capsys):
    cloud = await Cloud().start()
    cloud.email, cloud.password_hash = EMAIL, MD5
    broker = SimpleNamespace(client=FakeClient(), refuse_first=False, tries=0)

    def make_client(_):  # a first try may be refused, as a wrong broker password is
        broker.tries += 1
        if broker.refuse_first and broker.tries == 1:
            raise RuntimeError(f"broker refused {MQTT_PASSWORD} for user ha")
        return broker.client

    provider = Fake()
    monkeypatch.setattr(mqtt_part, "make_client", make_client)
    monkeypatch.setattr(base, "get_provider", lambda settings: (provider, None))
    root = logging.getLogger()
    saved = root.handlers[:], root.level
    # The fake cloud's own access log is not the program's: it prints the signed link it served.
    access_log = logging.getLogger("aiohttp.access")
    quiet = access_log.level
    access_log.setLevel(logging.WARNING)
    made = []
    async with aiohttp.ClientSession(
            connector=aiohttp.TCPConnector(resolver=LocalResolver())) as http:
        async def make(**kwargs):
            made.append(Program(tmp_path, cloud, http, **kwargs))
            redact.setup_logging("debug")
            return made[-1]

        yield SimpleNamespace(cloud=cloud, provider=provider, make=make, capsys=capsys,
                              broker=broker)
        for program in made:
            if getattr(program, "task", None) and not program.task.done():
                await program.stop()
    root.handlers[:] = saved[0]
    root.setLevel(saved[1])
    access_log.setLevel(quiet)
    cloud.release.set()
    await cloud.stop()


def feeders_in_cloud(cloud, events=3):
    for serial in SERIALS:
        cloud.add_feeder(serial, name=f"Yard {serial[-4:]}", events=events, photos_per_event=2)


def stored_text(db):
    """Every row a failure may have written to: runs, AI checks, Keep requests, settings (the
    serial column is the visit key and is meant to be there)."""
    out = []
    for table in ("run", "ai_check", "keep_request", "setting"):
        out += [json.dumps({k: v for k, v in dict(r).items() if k not in ("serial", "key")}, default=str)
                for r in db.execute(f"SELECT * FROM {table}")]
    return "\n".join(out)


def tree(path):
    return "\n".join(str(p.relative_to(path)) for p in path.rglob("*"))


def assert_no_canary(**sources):
    for source, text in sources.items():
        for name, canary in CANARIES.items():
            assert canary not in text, f"the {name} leaked into {source}"


def temp_files(path):
    return [p for p in path.rglob("*") if p.name.endswith(".tmp")]


# --- AC20: nothing gets out --------------------------------------------------------------


async def test_no_canary_leaves_the_program(world, tmp_path):
    cloud, provider, client = world.cloud, world.provider, world.broker.client
    world.broker.refuse_first = True
    feeders_in_cloud(cloud)
    program = await world.make()
    await program.start()
    try:
        await until(lambda: program.one("SELECT COUNT(*) FROM photo WHERE status = 'saved'") == 12)
        await until(lambda: world.broker.tries >= 2 and hasattr(client, "on_connect"), 10)
        client.connect()
        await until(lambda: "birdfy_collector/state" in client.sent)

        # keep, through the MQTT handler
        client.receive(f"birdfy_collector/{public_id(SERIALS[0])}/keep/set", "latest")
        await until(lambda: program.one("SELECT COUNT(*) FROM keep_request") == 1)

        # correct, through the page
        await program.log_in()
        first = program.one("SELECT MIN(id) FROM photo")
        status, _ = await program.post(
            "/actions/correct", {"visit": first, "mode": "species",
                                 "species": [{"species": "Blue Jay", "sex": ""}]})
        assert status == 200

        # ask the fake AI: an exception that holds the key, a provider error that holds it, a win
        assert (await program.post("/actions/ai/switch", {"switch": "ai_help", "on": True}))[0] == 200
        for failure in (Exception(f"upstream rejected key {AI_KEY}"),
                        base.ProviderError(f"bad key {AI_KEY}"), None):
            provider.error, provider.reply = failure, GOOD
            assert (await program.post("/actions/ai/ask", {"visit": first}))[0] == 200
            await until(lambda: program.one(
                "SELECT COUNT(*) FROM ai_check WHERE status IN ('queued', 'running')") == 0, 15)
        assert program.one("SELECT COUNT(*) FROM ai_check WHERE status = 'done'") == 1
        assert len(provider.calls) == 3

        # maintenance ran when the program started
        await until(lambda: program.one("SELECT COUNT(*) FROM run WHERE job = 'maintain'") == 1)

        # failures that put canaries into exceptions: a link download, a login, a wrong password
        for serial in SERIALS:
            add_event(cloud, serial, f"{serial[-4:].lower()}-new", int(program.clock()) - 100)
        real_download, real_feeders = program.api.download, program.api.feeders

        async def bad_download(url):
            raise RuntimeError(f"download of {SIGNED_LINK} failed, session {TOKEN}")

        async def bad_login():
            raise BirdfyError(f"login of {EMAIL} with {PASSWORD} ({MD5}) gave {TOKEN}")

        runs = program.one(COLLECTED)
        program.api.download = bad_download
        await program.collect_next(runs + 1)
        program.api.download, program.api.feeders = real_download, bad_login
        await program.collect_next(runs + 2)
        program.api.feeders = real_feeders
        cloud.password_hash, cloud.token = "0" * 32, None  # the real thing: a refused login
        await program.collect_next(runs + 3)

        # a wrong broker password, as the broker answers it
        client.on_connect(client, None, {}, SimpleNamespace(is_failure=True), None)
        await asyncio.sleep(0.2)

        pages = [(await program.get(p))[1] for p in ("/", f"/view/{first}", "/login")]
        mqtt_text = "\n".join(f"{t} {p}" for t, p, _ in client.log)
        stored = stored_text(program.db)
        assert "***" in stored  # the failures reached the rows, redacted
    finally:
        await program.stop()

    out = world.capsys.readouterr()
    assert "***" in out.err  # the failures reached the log, redacted
    assert cli.main(["diagnostics"], env=program.env) == 0
    diagnostics = world.capsys.readouterr()
    assert json.loads(diagnostics.out)["database"]["state"] == "ok"
    assert_no_canary(**{"the log (stderr)": out.err, "stdout": out.out, "MQTT": mqtt_text,
                        "the page": "\n".join(pages), "stored errors": stored,
                        "the diagnostics": diagnostics.out + diagnostics.err,
                        "file names": tree(tmp_path)})
    assert EMAIL not in diagnostics.out and "Yard" not in diagnostics.out
    assert str(tmp_path) not in diagnostics.out


# --- AC13, AC17: no broker, AI off ---------------------------------------------------------


async def test_without_a_broker_and_with_ai_off_everything_else_works(world):
    cloud, provider = world.cloud, world.provider
    feeders_in_cloud(cloud, events=2)
    program = await world.make(mqtt=False, ai=False)
    await program.start()
    try:
        await until(lambda: program.one("SELECT COUNT(*) FROM photo WHERE status = 'saved'") == 8)
        await program.log_in()
        status, page = await program.get("/")
        assert status == 200 and "ask-ai" not in page
        first = program.one("SELECT MIN(id) FROM photo")
        assert (await program.post("/actions/correct", {
            "visit": first, "mode": "species",
            "species": [{"species": "Blue Jay", "sex": ""}]}))[0] == 200
        assert (await program.post("/actions/ai/ask", {"visit": first}))[0] in (404, 409)
        await until(lambda: program.one("SELECT COUNT(*) FROM run WHERE job = 'maintain'") == 1)
        await asyncio.sleep(0.3)
        assert program.svc.exit_code == 0
    finally:
        await program.stop()
    assert provider.calls == []


# --- a stop in the middle of a download --------------------------------------------------------


async def test_stopping_during_a_download_and_starting_again_finishes_the_collection(
        world, tmp_path):
    cloud = world.cloud
    feeders_in_cloud(cloud, events=2)
    cloud.hold = True
    first = await world.make(mqtt=False, ai=False)
    await first.start()
    try:
        await asyncio.wait_for(cloud.holding.wait(), 15)
    finally:
        await first.stop()  # the program is told to stop while photos are on their way
    assert temp_files(tmp_path) == []

    cloud.hold = False
    second = await world.make(mqtt=False, ai=False)
    second.clock.t = first.clock.t + 2 * HOUR  # a restart some time later
    await second.start()
    try:
        await until(lambda: second.one(COLLECTED) >= 1, 15)
        await until(lambda: second.one(  # its thread cannot be cancelled by a stop
            "SELECT COUNT(*) FROM run WHERE job = 'maintain' AND finished IS NOT NULL") == 1, 15)
        assert second.one("SELECT COUNT(*) FROM visit") == 4
        assert second.one("SELECT COUNT(*) FROM photo") == 8
        assert second.one("SELECT COUNT(*) FROM photo WHERE status = 'saved'") == 8
    finally:
        await second.stop()
    on_disk = list((tmp_path / "photos").rglob("*.jpeg"))
    assert len(on_disk) == 8 and len({p.name for p in on_disk}) == 8
    assert temp_files(tmp_path) == []
