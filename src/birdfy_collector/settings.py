"""The one place settings are defined, read and checked."""

import hashlib
import json
import os
import shutil
import tomllib
from collections import namedtuple
from zoneinfo import ZoneInfo

from birdfy_collector import redact

PREFIX = "BIRDFY_COLLECTOR_"
APP_OPTIONS_PATH = "/data/options.json"
DEFAULT_AI_MODEL = "claude-opus-5-5"

Spec = namedtuple("Spec", "key type default secret form desc")
Problem = namedtuple("Problem", "key message fix")

PAGE_ACCESS = ("ingress", "password", "proxy-header")
AI_PROVIDERS = ("none", "openai-compatible", "anthropic", "claude-cli")
LOG_LEVELS = ("debug", "info", "warning", "error")
CHOICES = {"page_access": PAGE_ACCESS, "ai_provider": AI_PROVIDERS, "log_level": LOG_LEVELS}

# key, type, default, secret, on the App form, description
SETTINGS = [
    Spec("birdfy_email", str, None, False, True, "Birdfy account email (required)."),
    Spec("birdfy_password", str, None, True, True, "Birdfy account password (required)."),
    Spec("collection_interval", int, 60, False, True, "Minutes between collections (min 15)."),
    Spec("keep_unmarked_days", int, 90, False, True, "Days to keep unmarked photos; 0 is forever."),
    Spec("min_free_gb", int, 5, False, True, "Stop saving photos below this much free disk (GB)."),
    Spec("time_zone", str, None, False, True, "IANA time zone; default TZ, system, then UTC."),
    Spec("mqtt_host", str, None, False, True, "MQTT broker host; empty turns MQTT off."),
    Spec("mqtt_port", int, 1883, False, True, "MQTT broker port."),
    Spec("mqtt_username", str, None, False, True, "MQTT user name."),
    Spec("mqtt_password", str, None, True, True, "MQTT password."),
    Spec("mqtt_tls", bool, False, False, True, "Use TLS for MQTT."),
    Spec("page_access", str, None, False, False, "Page access: ingress, password or proxy-header."),
    Spec("page_password", str, None, True, False, "Password for page_access=password."),
    Spec("proxy_header_name", str, None, False, False, "Header a trusted proxy sets."),
    Spec("proxy_header_value", str, None, True, False, "Value that header must carry."),
    Spec("page_origin", str, None, False, False, "Public origin of the page, for proxy-header."),
    Spec("listen_address", str, None, False, False, "Address the page listens on."),
    Spec("listen_port", int, 8099, False, False, "Port the page listens on."),
    Spec("data_dir", str, "/data", False, False, "Where photos and the database live."),
    Spec("ai_provider", str, "none", False, True, "AI: none, openai-compatible, anthropic, claude-cli."),
    Spec("ai_url", str, None, False, True, "AI service address (openai-compatible)."),
    Spec("ai_model", str, None, False, True, "AI model name."),
    Spec("ai_key", str, None, True, True, "AI service key."),
    Spec("ai_daily_limit", int, 25, False, True, "Most automatic AI calls per day."),
    Spec("log_level", str, "info", False, True, "debug, info, warning or error."),
]
BY_KEY = {s.key: s for s in SETTINGS}
APP_FORCED = {"page_access": "ingress", "data_dir": "/data", "listen_address": "0.0.0.0"}
MINIMUMS = {"collection_interval": 15, "keep_unmarked_days": 0, "min_free_gb": 0,
            "mqtt_port": 1, "listen_port": 1, "ai_daily_limit": 0}
MAXIMUMS = {"mqtt_port": 65535, "listen_port": 65535}
TRUE = {"1", "true", "yes", "on"}
FALSE = {"0", "false", "no", "off"}


class Settings:
    """Attribute access to values, plus `errors`, `warnings`, `app_mode`, `ai_usable`."""

    def __init__(self, values, errors, warnings, app_mode, ai_usable):
        self.values = values
        self.errors = errors
        self.warnings = warnings
        self.app_mode = app_mode
        self.ai_usable = ai_usable

    def __getattr__(self, name):
        try:
            return self.__dict__["values"][name]
        except KeyError:
            raise AttributeError(name) from None


def describe(problem):
    """One line: setting name, what is wrong, how to fix. Never holds a secret value."""
    return f"{problem.key}: {problem.message}. Fix: {problem.fix}."


def env_name(key):
    return PREFIX + key.upper()


def _fix(key):
    return f"set {env_name(key)} (or `{key}` in the config file or App options)"


def _blank(v):
    return v is None or (isinstance(v, str) and v.strip() == "")


def _read_secret_file(key, path, errors):
    try:
        with open(path, encoding="utf-8") as f:
            return f.read().rstrip("\r\n")
    except OSError as e:
        errors.append(Problem(key, f"cannot read the secret file ({e.strerror})",
                              f"make the file named by {key}_file readable"))
        return None


def _system_zone():
    try:
        link = os.readlink("/etc/localtime")
        if "zoneinfo/" in link:
            return link.split("zoneinfo/", 1)[1]
    except OSError:
        pass
    return None


def _coerce(spec, raw, errors, warnings):
    """Return the typed value, or None after recording a problem."""
    bucket = warnings if spec.key.startswith("ai_") else errors
    key = spec.key
    shown = "" if spec.secret else f" ({raw!r})"
    try:
        if spec.type is bool:
            if isinstance(raw, bool):
                return raw
            low = str(raw).strip().lower()
            if low in TRUE | FALSE:
                return low in TRUE
            raise ValueError("must be true or false")
        if spec.type is int:
            if isinstance(raw, bool):
                raise ValueError("must be a whole number")
            try:
                n = int(str(raw).strip())
            except ValueError:
                raise ValueError("must be a whole number") from None
            if key in MINIMUMS and n < MINIMUMS[key]:
                raise ValueError(f"must be at least {MINIMUMS[key]}")
            if key in MAXIMUMS and n > MAXIMUMS[key]:
                raise ValueError(f"must be at most {MAXIMUMS[key]}")
            return n
        val = str(raw).strip()
        if key in CHOICES:
            val = val.lower()
            if val not in CHOICES[key]:
                raise ValueError("must be one of " + ", ".join(CHOICES[key]))
        return val
    except ValueError as e:
        bucket.append(Problem(key, f"invalid value{shown}: {e}", _fix(key)))
        return None


def _from_env(env, errors):
    """Env layer: key -> value, secrets resolved through _FILE."""
    out, files = {}, {}
    for name, value in env.items():
        if not name.startswith(PREFIX):
            continue
        rest = name[len(PREFIX):].lower()
        if rest == "config_file":
            continue
        if rest in BY_KEY:
            out[rest] = value
        elif rest.endswith("_file") and rest[:-5] in BY_KEY and BY_KEY[rest[:-5]].secret:
            files[rest[:-5]] = value
        else:
            errors.append(Problem(name, "unknown setting in the environment",
                                  f"remove {name}; see the settings list"))
    return _merge_files(out, files, errors)


def _merge_files(direct, files, errors):
    for key, path in files.items():
        if _blank(path):
            continue
        if not _blank(direct.get(key)):
            errors.append(Problem(key, "set both directly and through a _file setting",
                                  f"keep only one of {key} and {key}_file"))
            continue
        val = _read_secret_file(key, path, errors)
        if val is not None:
            direct[key] = val
    return direct


def _from_toml(path, errors):
    try:
        with open(path, "rb") as f:
            data = tomllib.load(f)
    except OSError as e:
        errors.append(Problem("config_file", f"cannot read {path} ({e.strerror})",
                              f"fix the path in {PREFIX}CONFIG_FILE"))
        return {}
    except tomllib.TOMLDecodeError as e:
        errors.append(Problem("config_file", f"not valid TOML ({e})", "fix the file syntax"))
        return {}
    out, files = {}, {}
    for key, value in data.items():
        if key in BY_KEY:
            out[key] = value
        elif key.endswith("_file") and key[:-5] in BY_KEY and BY_KEY[key[:-5]].secret:
            files[key[:-5]] = value
        else:
            errors.append(Problem(key, "unknown setting in the config file",
                                  f"remove `{key}` from {path}"))
    return _merge_files(out, files, errors)


def _from_app(path, errors, warnings):
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            raise TypeError("not an object")
    except FileNotFoundError:
        return {}
    except (OSError, ValueError, TypeError) as e:
        errors.append(Problem("options", f"cannot read {path} ({e})", "re-save the App options"))
        return {}
    out = {}
    for key, value in data.items():
        if key in BY_KEY and BY_KEY[key].form:
            out[key] = value
        else:
            warnings.append(Problem(key, "unknown App option ignored", f"remove `{key}`"))
    return out


def load(env, *, need_page=False, options_path=APP_OPTIONS_PATH, which=shutil.which,
         system_tz=_system_zone) -> Settings:
    errors, warnings = [], []
    app_mode = not _blank(env.get("SUPERVISOR_TOKEN"))
    file_layer = {}
    if not _blank(env.get(PREFIX + "CONFIG_FILE")):
        file_layer = _from_toml(env[PREFIX + "CONFIG_FILE"], errors)
    if app_mode:
        file_layer.update(_from_app(options_path, errors, warnings))
    env_layer = _from_env(env, errors)

    raw = {}
    for layer in (file_layer, env_layer):
        raw.update({k: v for k, v in layer.items() if not _blank(v)})
    if app_mode:
        raw.update(APP_FORCED)

    values = {}
    for spec in SETTINGS:
        if spec.key in raw:
            val = _coerce(spec, raw[spec.key], errors, warnings)
            values[spec.key] = spec.default if val is None else val
        else:
            values[spec.key] = spec.default

    for spec in SETTINGS:
        if spec.secret:
            redact.register(values[spec.key])
    if values["birdfy_password"]:
        redact.register(hashlib.md5(values["birdfy_password"].encode()).hexdigest())

    for key in ("birdfy_email", "birdfy_password"):
        if not values[key] and not any(p.key == key for p in errors):
            errors.append(Problem(key, "is required", _fix(key)))

    if "time_zone" not in raw:
        values["time_zone"] = env.get("TZ") or system_tz() or "UTC"
    try:
        ZoneInfo(values["time_zone"])
    except (ValueError, OSError, KeyError):
        errors.append(Problem("time_zone", "is not a known time zone",
                              "use a name such as Europe/London"))
        values["time_zone"] = "UTC"

    access = values["page_access"]
    if access is None and need_page:
        errors.append(Problem("page_access", "is required to serve the page",
                              f"{_fix('page_access')} to one of {', '.join(PAGE_ACCESS)}"))
    if access == "password" and not values["page_password"]:
        errors.append(Problem("page_password", "is required when page_access is password",
                              _fix("page_password")))
    if access == "proxy-header":
        for key in ("proxy_header_name", "proxy_header_value", "page_origin"):
            if not values[key]:
                errors.append(Problem(key, "is required when page_access is proxy-header",
                                      _fix(key)))
    if "listen_address" not in raw:
        values["listen_address"] = "127.0.0.1" if access == "proxy-header" else "0.0.0.0"

    ai_usable = _check_ai(values, warnings, which)
    return Settings(values, errors, warnings, app_mode, ai_usable)


def _check_ai(values, warnings, which):
    provider = values["ai_provider"]
    if any(p.key == "ai_provider" for p in warnings):
        values["ai_provider"] = provider = "none"
    if provider in ("anthropic", "claude-cli") and not values["ai_model"]:
        values["ai_model"] = DEFAULT_AI_MODEL

    def need(key, why):
        if not values[key]:
            warnings.append(Problem(key, f"{why}; AI is off until fixed", _fix(key)))
            return False
        return True

    if provider == "openai-compatible":
        return all([need("ai_url", "needs the service address"),
                    need("ai_model", "needs a model name")])
    if provider == "anthropic":
        return need("ai_key", "needs an API key")
    if provider == "claude-cli":
        if which("claude") is None:
            warnings.append(Problem("ai_provider", "claude-cli needs the `claude` program on the "
                                    "PATH; AI is off until fixed",
                                    "install Claude Code or pick another ai_provider"))
            return False
        return True
    return False
