import hashlib
import json

import pytest

from birdfy_collector import cli, redact, settings
from birdfy_collector.settings import PREFIX

BASE = {PREFIX + "BIRDFY_EMAIL": "user@example.com", PREFIX + "BIRDFY_PASSWORD": "pw-one"}
NOPATH = {"options_path": "/nonexistent/options.json", "system_tz": lambda: None}


def load(extra=None, **kw):
    kw = {**NOPATH, **kw}
    return settings.load({**BASE, **(extra or {})}, **kw)


def keys(problems):
    return {p.key for p in problems}


def test_defaults():
    s = load()
    assert not s.errors
    assert (s.collection_interval, s.keep_unmarked_days, s.min_free_gb) == (60, 90, 5)
    assert (s.mqtt_port, s.mqtt_tls, s.listen_port, s.data_dir) == (1883, False, 8099, "/data")
    assert (s.ai_provider, s.ai_daily_limit, s.log_level) == ("none", 25, "info")
    assert s.time_zone == "UTC" and s.listen_address == "0.0.0.0" and s.page_access is None
    assert not s.app_mode and not s.ai_usable


def test_env_beats_file_beats_default(tmp_path):
    cfg = tmp_path / "c.toml"
    cfg.write_text('collection_interval = 30\nmin_free_gb = 7\nbirdfy_email = "file@example.com"\n')
    env = {PREFIX + "CONFIG_FILE": str(cfg), PREFIX + "COLLECTION_INTERVAL": "45"}
    s = load(env)
    assert s.collection_interval == 45  # env over file
    assert s.min_free_gb == 7  # file over default
    assert s.keep_unmarked_days == 90  # default
    assert s.birdfy_email == "user@example.com"  # env over file


def test_secret_file_from_env_and_toml(tmp_path):
    pwf = tmp_path / "pw"
    pwf.write_text("from-file\n")
    s = settings.load({PREFIX + "BIRDFY_EMAIL": "a@example.com",
                       PREFIX + "BIRDFY_PASSWORD_FILE": str(pwf)}, **NOPATH)
    assert s.birdfy_password == "from-file" and not s.errors
    cfg = tmp_path / "c.toml"
    cfg.write_text(f'birdfy_email = "a@example.com"\nbirdfy_password_file = "{pwf}"\n')
    s = settings.load({PREFIX + "CONFIG_FILE": str(cfg)}, **NOPATH)
    assert s.birdfy_password == "from-file" and not s.errors


def test_missing_secret_file_and_double_set_are_errors(tmp_path):
    s = load({PREFIX + "MQTT_PASSWORD_FILE": str(tmp_path / "nope")})
    assert "mqtt_password" in keys(s.errors)
    f = tmp_path / "f"
    f.write_text("x")
    s = load({PREFIX + "BIRDFY_PASSWORD_FILE": str(f)})
    assert "birdfy_password" in keys(s.errors)


def test_non_secret_file_suffix_is_unknown():
    s = load({PREFIX + "BIRDFY_EMAIL_FILE": "/x"})
    assert PREFIX + "BIRDFY_EMAIL_FILE" in keys(s.errors)


def test_required_credentials_named():
    s = settings.load({}, **NOPATH)
    assert {"birdfy_email", "birdfy_password"} <= keys(s.errors)


def test_unknown_env_and_toml_keys_are_errors_naming_them(tmp_path):
    cfg = tmp_path / "c.toml"
    cfg.write_text("bogus_key = 1\n")
    s = load({PREFIX + "NOPE": "1", PREFIX + "CONFIG_FILE": str(cfg)})
    assert PREFIX + "NOPE" in keys(s.errors) and "bogus_key" in keys(s.errors)
    assert "bogus_key" in "\n".join(settings.describe(p) for p in s.errors)


def test_bad_toml_and_missing_config_file(tmp_path):
    bad = tmp_path / "b.toml"
    bad.write_text("= nope")
    assert "config_file" in keys(load({PREFIX + "CONFIG_FILE": str(bad)}).errors)
    assert "config_file" in keys(load({PREFIX + "CONFIG_FILE": str(tmp_path / "none")}).errors)


@pytest.mark.parametrize("key,val", [
    ("COLLECTION_INTERVAL", "14"), ("COLLECTION_INTERVAL", "abc"), ("KEEP_UNMARKED_DAYS", "-1"),
    ("MQTT_PORT", "70000"), ("MQTT_TLS", "maybe"), ("PAGE_ACCESS", "open"), ("LOG_LEVEL", "loud"),
    ("TIME_ZONE", "Mars/Base"), ("LISTEN_PORT", "0"),
])
def test_invalid_values_name_their_setting(key, val):
    s = load({PREFIX + key: val})
    assert key.lower() in keys(s.errors)


def test_interval_minimum_is_inclusive():
    assert load({PREFIX + "COLLECTION_INTERVAL": "15"}).collection_interval == 15


def test_bool_and_time_zone_sources():
    assert load({PREFIX + "MQTT_TLS": "Yes"}).mqtt_tls is True
    assert load({"TZ": "Europe/London"}).time_zone == "Europe/London"
    assert load(system_tz=lambda: "Asia/Tokyo").time_zone == "Asia/Tokyo"
    assert load({"TZ": "Europe/London", PREFIX + "TIME_ZONE": "America/Denver"}).time_zone \
        == "America/Denver"


def test_page_access_rules():
    assert not load().errors  # not needed for non-serving commands
    assert "page_access" in keys(load(need_page=True).errors)
    s = load({PREFIX + "PAGE_ACCESS": "password"})
    assert "page_password" in keys(s.errors)
    assert not load({PREFIX + "PAGE_ACCESS": "password", PREFIX + "PAGE_PASSWORD": "p"}).errors
    s = load({PREFIX + "PAGE_ACCESS": "proxy-header"})
    assert {"proxy_header_name", "proxy_header_value", "page_origin"} <= keys(s.errors)


def test_listen_address_defaults():
    proxy = {PREFIX + "PAGE_ACCESS": "proxy-header", PREFIX + "PROXY_HEADER_NAME": "X-U",
             PREFIX + "PROXY_HEADER_VALUE": "v", PREFIX + "PAGE_ORIGIN": "https://example.com"}
    s = load(proxy)
    assert not s.errors and s.listen_address == "127.0.0.1"
    assert load({**proxy, PREFIX + "LISTEN_ADDRESS": "10.0.0.5"}).listen_address == "10.0.0.5"
    assert load({PREFIX + "PAGE_ACCESS": "ingress"}).listen_address == "0.0.0.0"


def test_app_mode_reads_options_and_fixes_values(tmp_path):
    opts = tmp_path / "options.json"
    opts.write_text(json.dumps({
        "birdfy_email": "app@example.com", "birdfy_password": "app-pw", "collection_interval": 20,
        "page_access": "password", "data_dir": "/elsewhere", "listen_address": "1.2.3.4",
        "mystery": "x", "mqtt_host": "",
    }))
    s = settings.load({"SUPERVISOR_TOKEN": "t"}, options_path=str(opts), system_tz=lambda: None)
    assert s.app_mode and not s.errors
    assert (s.birdfy_email, s.collection_interval) == ("app@example.com", 20)
    assert (s.page_access, s.data_dir, s.listen_address) == ("ingress", "/data", "0.0.0.0")
    assert s.mqtt_host is None
    assert "mystery" in keys(s.warnings)  # unknown App option: warning only
    assert "page_access" in keys(s.warnings)  # not on the form, ignored


def test_app_mode_env_beats_options(tmp_path):
    opts = tmp_path / "o.json"
    opts.write_text(json.dumps({"birdfy_email": "a@example.com", "birdfy_password": "x",
                                "collection_interval": 20}))
    s = settings.load({"SUPERVISOR_TOKEN": "t", PREFIX + "COLLECTION_INTERVAL": "99"},
                      options_path=str(opts), system_tz=lambda: None)
    assert s.collection_interval == 99


def test_ai_mistakes_are_warnings_never_errors():
    def ai(**e):
        return load({PREFIX + k.upper(): v for k, v in e.items()}, which=lambda n: None)

    s = ai(ai_provider="openai-compatible")
    assert not s.errors and {"ai_url", "ai_model"} <= keys(s.warnings) and not s.ai_usable
    s = ai(ai_provider="openai-compatible", ai_url="https://example.com/v1", ai_model="m")
    assert not s.warnings and s.ai_usable
    s = ai(ai_provider="anthropic")
    assert not s.errors and "ai_key" in keys(s.warnings) and s.ai_model == "claude-opus-5-5"
    s = ai(ai_provider="claude-cli")
    assert not s.errors and "ai_provider" in keys(s.warnings) and not s.ai_usable
    s = load({PREFIX + "AI_PROVIDER": "claude-cli"}, which=lambda n: "/bin/claude")
    assert s.ai_usable and s.ai_model == "claude-opus-5-5" and not s.warnings
    s = ai(ai_provider="skynet", ai_daily_limit="lots")
    assert not s.errors and {"ai_provider", "ai_daily_limit"} <= keys(s.warnings)
    assert s.ai_provider == "none" and s.ai_daily_limit == 25


def test_load_registers_secrets_and_md5(tmp_path):
    load({PREFIX + "MQTT_PASSWORD": "mq-secret", PREFIX + "AI_KEY": "ai-secret"})
    md5 = hashlib.md5(b"pw-one").hexdigest()
    out = redact.redact(f"mq-secret ai-secret pw-one {md5}")
    assert "mq-secret" not in out and "ai-secret" not in out
    assert "pw-one" not in out and md5 not in out


def test_problem_text_never_holds_secret_values():
    s = load({PREFIX + "MQTT_PASSWORD": "leak-me", PREFIX + "MQTT_PORT": "bad",
              PREFIX + "AI_PROVIDER": "anthropic"})
    text = "\n".join(settings.describe(p) for p in s.errors + s.warnings)
    assert "leak-me" not in text and "pw-one" not in text


def test_cli_exits_2_with_one_problem_per_line(capsys):
    code = cli.main(["check-config"], env={PREFIX + "COLLECTION_INTERVAL": "1"}, **NOPATH)
    out = capsys.readouterr().out.splitlines()
    assert code == 1  # check-config reports through stdout and exits non-zero
    assert any(l.startswith("error: birdfy_email") for l in out)
    assert any(l.startswith("error: collection_interval") for l in out)


def test_cli_discovers_commands_and_exits_2_on_settings_errors(tmp_path, monkeypatch, capsys):
    from birdfy_collector import commands

    mod = tmp_path / "zz_probe.py"
    mod.write_text(
        "NAME='probe'\nHELP='h'\n"
        "def add_arguments(p): p.add_argument('--n', type=int, default=3)\n"
        "def run(args, s): print('ran', args.n, s.birdfy_email); return 0\n")
    monkeypatch.setattr(commands, "__path__", [*commands.__path__, str(tmp_path)])
    assert cli.main(["probe", "--n", "5"], env=BASE, **NOPATH) == 0
    assert "ran 5 user@example.com" in capsys.readouterr().out
    assert cli.main(["probe"], env={}, **NOPATH) == 2
    err = capsys.readouterr().err.splitlines()
    assert len(err) == 2 and err[0].startswith("birdfy_email:")


def test_check_config_exit_zero_when_valid(capsys):
    assert cli.main(["check-config"], env=BASE, **NOPATH) == 0
    assert "pw-one" not in capsys.readouterr().out
