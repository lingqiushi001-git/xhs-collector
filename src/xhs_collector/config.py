import ast
import json
import os
import re
from dataclasses import dataclass
from importlib.resources import files
from pathlib import Path
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from .contract import Code, CollectorError
from .layout import Layout
from .platform.paths import PrivatePaths, canonical_path, private_home, valid_profile

DEFAULTS = {
    "version": 2,
    "runtime": {"profile": "default", "output_dir": None, "timezone": "Asia/Shanghai"},
    "layout": {"preset": "standard"},
    "browser": {"channel": "auto", "executable": None, "headless": False},
    "capabilities": {
        "video_transcript": "dd", "image_extract": "dd", "summary": "openai_compat",
    },
    "dispatch": {
        "daily_call_cap": 36, "batch_max_notes": 12, "min_image_quota_per_batch": 3,
        "interval_video_sec": [45, 60], "interval_image_sec": [30, 45],
        "breaker_consecutive_empty": 3, "cooldown_minutes": 60,
    },
    "llm": {"base_url": None, "model": None, "api_key_env": "XHS_LLM_API_KEY"},
    "sync": {"default_mode": "incremental", "safety_min_ratio": 0.95},
}
SCHEMA = json.loads(files("xhs_collector").joinpath("config.schema.json").read_text("utf-8"))
ENV_KEYS = {
    ("runtime", "profile"): "XHS_PROFILE",
    ("runtime", "output_dir"): "XHS_OUTPUT_DIR",
    ("runtime", "timezone"): "XHS_TIMEZONE",
    ("layout", "preset"): "XHS_LAYOUT",
}
PLACEHOLDER = re.compile(r"\$\{(XHS_[A-Z0-9_]+)\}")
SCALAR_PART = re.compile(r'''"(?:[^"\\]|\\.)*"|'(?:[^']|'')*'|(?:^|\s)#.*$''')


def _invalid(reason):
    return CollectorError(Code.CONFIG_INVALID, reason)


def validate_max_pages(max_pages, mode):
    if max_pages is not None and (type(max_pages) is not int or max_pages <= 0 or mode != "incremental"):
        raise _invalid("INVALID_MAX_PAGES")


def _scalar(raw):
    if raw.startswith('"'):
        return json.loads(raw)
    if raw.startswith("'"):
        if not re.fullmatch(r"'(?:[^']|'')*'", raw):
            raise ValueError("invalid quoted value")
        return raw[1:-1].replace("''", "'")
    if raw in ("null", "~"):
        return None
    if raw in ("true", "false"):
        return raw == "true"
    if re.fullmatch(r"[-+]?(?:[0-9]+(?:\.[0-9]+)?|\.[0-9]+)(?:[eE][-+]?[0-9]+)?", raw):
        return float(raw) if re.search(r"[.eE]", raw) else int(raw)
    if raw.startswith("["):
        value = ast.literal_eval(raw)
        if not isinstance(value, list):
            raise ValueError("expected a list")
        return value
    if not raw or raw[0] in "&*!>|{@`":
        raise ValueError("unsupported scalar")
    return raw


def read_config(path):
    with path.open("r", encoding="utf-8-sig") as stream:
        source = stream.read(65537)
    if len(source) > 65536:
        raise ValueError("configuration too large")
    if source.lstrip().startswith("{"):
        def unique_pairs(pairs):
            result = dict(pairs)
            if len(pairs) != len(result):
                raise ValueError("duplicate key")
            return result
        return json.loads(source, object_pairs_hook=unique_pairs)
    root = {}
    section = None
    indent = None
    for line in source.splitlines():
        for token in SCALAR_PART.finditer(line):
            if token.group().lstrip().startswith("#"):
                line = line[:token.start()].rstrip()
                break
        if not line.strip() or line.strip() in ("---", "..."):
            continue
        match = re.fullmatch(r"( *)([a-z_][a-z_0-9]*):(?: +(.*?))? *", line)
        if not match:
            raise ValueError("invalid configuration line")
        padding, key, raw = match.groups()
        if not padding:
            section = {} if not raw else None
            target = root
            indent = None
        elif section is None or (indent is not None and indent != padding):
            raise ValueError("invalid indentation")
        else:
            indent = padding
            target = section
        if key in target:
            raise ValueError("duplicate key")
        target[key] = _scalar(raw) if raw else section if target is root else None
    return root


def _validate(value, schema):
    types = {"object": dict, "array": list, "string": str, "integer": int,
             "number": (int, float), "boolean": bool, "null": type(None)}
    expected = schema.get("type")
    if isinstance(expected, str):
        expected = [expected]
    if expected and not any(
        type(value) in (types[name] if isinstance(types[name], tuple) else (types[name],))
        for name in expected
    ):
        raise ValueError("invalid type")
    if "const" in schema and (type(value) is not type(schema["const"]) or value != schema["const"]):
        raise ValueError("invalid version")
    if "enum" in schema and value not in schema["enum"]:
        raise ValueError("invalid choice")
    if isinstance(value, dict):
        properties = schema["properties"]
        if value.keys() - properties.keys() or set(schema.get("required", ())) - value.keys():
            raise ValueError("invalid configuration keys")
        for key, item in value.items():
            _validate(item, properties[key])
        if value.get("preset") == "custom" and set(schema["then"]["required"]) - value.keys():
            raise ValueError("custom layout mappings are required")
    if isinstance(value, str):
        if len(value) < schema.get("minLength", 0):
            raise ValueError("empty string")
        if "pattern" in schema and not re.fullmatch(schema["pattern"], value):
            raise ValueError("invalid field format")
    if isinstance(value, list):
        if not schema["minItems"] <= len(value) <= schema["maxItems"]:
            raise ValueError("invalid number of list values")
        for item in value:
            _validate(item, schema["items"])
    if type(value) in (int, float):
        if not schema.get("minimum", -float("inf")) <= value <= schema.get("maximum", float("inf")):
            raise ValueError("number outside allowed range")


@dataclass(frozen=True)
class Config:
    values: dict
    paths: PrivatePaths
    layout: Layout
    source_exists: bool
    output_configured: bool


def _load(args, env):
    home = private_home(env).resolve()
    profile_override = getattr(args, "profile", None) or env.get("XHS_PROFILE")
    selection = profile_override if profile_override is not None else "default"
    initial_paths = PrivatePaths(home, selection)
    source = getattr(args, "config", None)
    path = Path(source).expanduser() if source else initial_paths.config
    try:
        document = read_config(path)
    except FileNotFoundError:
        if source is not None:
            raise
        document = {}
        source_exists = False
    else:
        source_exists = True
        if type(document) is not dict or document.get("version") != 2 or document.keys() - DEFAULTS:
            raise ValueError("invalid configuration document")
    values = {"version": document.get("version", 2)}
    for section in DEFAULTS.keys() - {"version"}:
        updates = document.get(section, {})
        if type(updates) is not dict or updates.keys() - SCHEMA["properties"][section]["properties"].keys():
            raise ValueError("invalid configuration section")
        merged = {**DEFAULTS[section], **updates}
        for key, rule in SCHEMA["properties"][section]["properties"].items():
            env_key = ENV_KEYS.get((section, key), f"XHS_{section.upper()}_{key.upper()}")
            if key in merged and isinstance(merged[key], str):
                match = PLACEHOLDER.fullmatch(merged[key])
                if match:
                    if match[1].endswith(("TOKEN", "KEY", "SECRET", "PASSWORD")):
                        raise ValueError("credential substitution forbidden")
                    merged[key] = env.get(match[1]) or None
            if env_key in env:
                raw = env[env_key]
                merged[key] = raw if rule.get("type") in (None, "string", ["string", "null"]) else _scalar(raw)
        values[section] = merged

    cli_keys = {
        "runtime": {"profile": "profile", "output_dir": "output_dir", "timezone": "timezone"},
        "layout": {"preset": "layout", "video_dir": "video_dir", "image_dir": "image_dir",
                   "ledger_md": "ledger_md", "ledger_xlsx": "ledger_xlsx"},
        "browser": {"channel": "browser_channel", "executable": "browser_executable",
                    "headless": "headless"},
        "sync": {"default_mode": "mode", "safety_min_ratio": "safety_min_ratio"},
    }
    for section, keys in cli_keys.items():
        for key, name in keys.items():
            override = getattr(args, name, None)
            if override is not None:
                values[section][key] = override
    _validate(values, SCHEMA)
    validate_max_pages(getattr(args, "max_pages", None), values["sync"]["default_mode"])

    profile = values["runtime"]["profile"]
    if not valid_profile(profile) or (not source and profile != selection):
        raise ValueError("profile mismatch")
    paths = PrivatePaths(home, profile)
    ZoneInfo(values["runtime"]["timezone"])
    dispatch = values["dispatch"]
    if dispatch["min_image_quota_per_batch"] > dispatch["batch_max_notes"] or any(
        dispatch[key][0] > dispatch[key][1] for key in ("interval_video_sec", "interval_image_sec")
    ):
        raise ValueError("invalid dispatch limits")
    base_url = values["llm"]["base_url"]
    if base_url:
        url = urlsplit(base_url)
        if url.scheme not in ("http", "https") or not url.hostname or url.username or url.password or url.query or url.fragment:
            raise ValueError("invalid model endpoint")
    configured = values["runtime"]["output_dir"]
    root = Path(configured).expanduser().resolve() if configured else Path.cwd()
    if configured:
        local, output = canonical_path(home), canonical_path(root)
        if output.is_relative_to(local) or local.is_relative_to(output):
            raise ValueError("private and output directories overlap")
    return Config(values, paths, Layout.from_config(root, values["layout"]), source_exists, bool(configured))


def load_config(args, env=None):
    try:
        return _load(args, os.environ if env is None else env)
    except (OSError, RuntimeError, ValueError, KeyError, SyntaxError, TypeError):
        raise _invalid("CONFIG_VALIDATION_FAILED") from None


def write_initial_config(config):
    path = config.paths.config
    values = config.values
    text = "\n".join((
        "version: 2",
        "runtime:",
        f"  profile: {values['runtime']['profile']}",
        "  output_dir: ${XHS_OUTPUT_DIR}",
        f"  timezone: {json.dumps(values['runtime']['timezone'], ensure_ascii=False)}",
        "layout:",
        f"  preset: {values['layout']['preset']}",
        *(f"  {key}: {json.dumps(value, ensure_ascii=False)}"
          for key, value in values["layout"].items() if key != "preset"),
        "",
    ))
    try:
        with path.open("x", encoding="utf-8", newline="\n") as stream:
            stream.write(text)
    except FileExistsError:
        return False
    return True
