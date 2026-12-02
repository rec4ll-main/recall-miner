"""Hosted generation request/response contract for the approved providers (Chutes, Engy).

No discovery, retries or logging. Each provider has a fixed endpoint: an operator chooses a
provider by name, never a URL."""
from dataclasses import dataclass, field
import math
import os
import re
import stat


class HostedProviderError(RuntimeError):
    """Safe to return without exposing credentials, prompts or provider bodies."""


SECRET_MAX_BYTES = 16384
_SECRET_OPEN_FLAGS = os.O_RDONLY | os.O_NONBLOCK | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOCTTY", 0)


def read_secret_file(path):
    """Read an operator-provisioned credential file; callers mask every error.

    Only a regular file of at most SECRET_MAX_BYTES that no group/other can
    write. O_NONBLOCK keeps a FIFO from blocking startup; fstat on the opened
    descriptor (not the path) decides. A symlink is followed only when the
    runtime UID cannot write the directory holding the link. A read-only mount
    stays an operator obligation, reported by secret_file_facts().
    """
    if os.path.islink(path) and os.access(os.path.dirname(os.path.abspath(path)), os.W_OK):
        raise ValueError("credential symlink in a runtime-writable directory")
    fd = os.open(path, _SECRET_OPEN_FLAGS)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise ValueError("credential is not a regular file")
        if st.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
            raise ValueError("credential writable by group/other")
        if st.st_size > SECRET_MAX_BYTES:
            raise ValueError("oversize")
        raw = os.read(fd, SECRET_MAX_BYTES + 1)
    finally:
        os.close(fd)
    if len(raw) > SECRET_MAX_BYTES:
        raise ValueError("oversize")
    return raw.decode("utf-8").rstrip("\r\n")


def secret_file_facts(path):
    """Non-secret facts for an operator preflight; never reads the content."""
    fd = os.open(path, _SECRET_OPEN_FLAGS)
    try:
        st = os.fstat(fd)
        read_only_mount = bool(os.fstatvfs(fd).f_flag & os.ST_RDONLY)
    finally:
        os.close(fd)
    return {"regular": stat.S_ISREG(st.st_mode), "mode": oct(stat.S_IMODE(st.st_mode)),
            "uid": st.st_uid, "gid": st.st_gid, "runtime_uid": os.geteuid(),
            "read_only_mount": read_only_mount, "symlink": os.path.islink(path),
            "size_ok": st.st_size <= SECRET_MAX_BYTES}


# The approved hosted providers and their fixed OpenAI-compatible endpoints.
APPROVED_ENDPOINTS = {"chutes": "https://llm.chutes.ai/v1", "engy": "https://api.engy.ai/v1"}
PROVIDER_LABELS = {"chutes": "Chutes", "engy": "Engy"}
DEFAULT_PROVIDER = "chutes"
DEFAULT_CHUTES_MODEL = "Qwen/Qwen3.8-27B-TEE"
DEFAULT_ENGY_MODEL = "qwen3.8-27b"
# Engy model ids are single names; the miner advertises them as "engy/<id>".
_ENGY_MODEL_RE = re.compile(r"[A-Za-z0-9_.-]{1,128}")


def generation_providers(env):
    """(providers, ignored) from GENERATION_PROVIDERS, an ordered comma-separated list such as
    "engy,chutes". providers: the approved names in order (case-insensitive, trimmed, duplicates
    dropped); the first serves requests, the next one takes a request the first cannot answer.
    ignored: entries that are not approved providers (each shortened to 32 characters). An empty
    list means chutes."""
    providers, ignored = [], []
    for part in (env.get("GENERATION_PROVIDERS") or "").split(","):
        name = part.strip().lower()
        if not name:
            continue
        if name not in APPROVED_ENDPOINTS:
            if name[:32] not in ignored:
                ignored.append(name[:32])
        elif name not in providers:
            providers.append(name)
    if not providers and not ignored:
        providers = [DEFAULT_PROVIDER]
    return providers, ignored


def generation_provider(env):
    """The primary provider: the first approved entry of GENERATION_PROVIDERS (default chutes),
    or None when the list names no approved provider."""
    providers, _ = generation_providers(env)
    return providers[0] if providers else None


def engy_model(env):
    """The Engy model id from ENGY_MODEL (default qwen3.8-27b)."""
    return (env.get("ENGY_MODEL") or "").strip() or DEFAULT_ENGY_MODEL


def advertised_model(provider, env):
    """The model id the miner advertises for this provider: CHUTES_MODEL for Chutes,
    engy/<ENGY_MODEL> for Engy (an honest name, never the Chutes model)."""
    if provider == "engy":
        return "engy/" + engy_model(env)
    return env.get("CHUTES_MODEL", DEFAULT_CHUTES_MODEL)


@dataclass(frozen=True)
class ChutesConfig:
    """One hosted provider's settings. The name is historical: it serves every approved
    provider (HostedConfig is the same class)."""
    enabled: bool = False
    model: str = ""
    api_key: str = field(default="", repr=False)
    schema_mode: str = "none"
    base_url: str = "https://llm.chutes.ai/v1"
    provider: str = "chutes"
    # Model id sent to and returned by the provider when it differs from the advertised one
    # (Engy: "qwen3.8-27b" for the advertised "engy/qwen3.8-27b"). Empty: the advertised id.
    upstream_model: str = ""

    @property
    def request_model(self):
        return self.upstream_model or self.model

    @classmethod
    def from_env(cls, env, provider=None):
        """Settings for `provider` (default: the first entry of GENERATION_PROVIDERS, else chutes).

        The credential is read only when GEN_CHUTES_ENABLED=true (the hosted sidecar), from
        that provider's key file: CHUTES_API_KEY_FILE or ENGY_API_KEY_FILE."""
        enabled = env.get("GEN_CHUTES_ENABLED", "").lower() == "true"
        name = provider if provider is not None else generation_provider(env)
        if name not in APPROVED_ENDPOINTS:
            raise HostedProviderError("unapproved hosted provider")
        if name == "engy":
            upstream = engy_model(env)
            if not _ENGY_MODEL_RE.fullmatch(upstream):
                raise HostedProviderError("invalid Engy model id")
            key = ""
            if enabled and env.get("ENGY_API_KEY_FILE"):
                try:
                    key = read_secret_file(env["ENGY_API_KEY_FILE"])
                except Exception:
                    raise HostedProviderError("Engy credential file unavailable") from None
            return cls(enabled, advertised_model("engy", env), key, "none",
                       APPROVED_ENDPOINTS["engy"], "engy", upstream)
        enabled=env.get("GEN_CHUTES_ENABLED", "").lower() == "true"
        key=env.get("CHUTES_API_KEY", "")
        if enabled and env.get("CHUTES_API_KEY_FILE"):
            if key:raise HostedProviderError("choose one Chutes credential source")
            try:
                key=read_secret_file(env['CHUTES_API_KEY_FILE'])
            except Exception:
                raise HostedProviderError("Chutes credential file unavailable") from None
        return cls(enabled,
                   env.get("CHUTES_MODEL", DEFAULT_CHUTES_MODEL), key,
                   env.get("CHUTES_SCHEMA_MODE", "none"))

    def request(self, messages, max_tokens, temperature, *, response_schema=None,
                require_complete=False):
        if not self.enabled:
            raise HostedProviderError("hosted provider disabled")
        # Concrete model only: routing aliases/pools would change the evaluated model.
        if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", self.model):
            raise HostedProviderError("explicit concrete hosted model ID required")
        if not self.api_key or any(c.isspace() for c in self.api_key):
            raise HostedProviderError("hosted credential missing or invalid")
        if APPROVED_ENDPOINTS.get(self.provider) != self.base_url:
            raise HostedProviderError("unapproved hosted endpoint")
        if self.schema_mode not in ("none", "json_schema"):
            raise HostedProviderError("unsupported hosted schema capability")
        if require_complete:
            # Complete/schema semantics are provider-neutral; alternate hosted
            # profile verification/admission is not wired into the controller.
            raise HostedProviderError("controlled hosted capability not verified")
        if response_schema is not None and self.schema_mode != "json_schema":
            raise HostedProviderError("hosted JSON schema capability not configured")
        if not isinstance(messages, list) or not messages:
            raise HostedProviderError("invalid hosted messages")
        normalized = []
        for message in messages:
            if (not isinstance(message, dict) or message.get("role") not in ("system", "user", "assistant")
                    or not isinstance(message.get("content"), str)):
                raise HostedProviderError("invalid hosted message")
            normalized.append({"role": message["role"], "content": message["content"]})
        if max_tokens is not None and (isinstance(max_tokens, bool) or not isinstance(max_tokens, int) or max_tokens <= 0):
            raise HostedProviderError("invalid requested token budget")
        temp = 0.0 if temperature is None else temperature
        if isinstance(temp, bool) or not isinstance(temp, (int, float)) or not math.isfinite(temp) or not 0 <= temp <= 2:
            raise HostedProviderError("invalid hosted temperature")
        payload = {"model": self.request_model, "messages": normalized,
                   "temperature": temp, "stream": False}
        if max_tokens is not None:
            payload["max_tokens"] = max_tokens
        if response_schema is not None:
            if not isinstance(response_schema, dict) or not (response_schema.get("type") == "object" or isinstance(response_schema.get("anyOf"),list)):
                raise HostedProviderError("invalid requested JSON schema")
            payload["response_format"] = {"type": "json_schema", "json_schema": {
                "name": "recall_response", "strict": True, "schema": response_schema}}
        return payload, {"Authorization": "Bearer " + self.api_key}


HostedConfig = ChutesConfig


# Finish reasons accepted as proof that generation ended: "stop" is the pinned
# contract's completion; "length" is the observed Chutes token-limit terminal.
# Any other or unknown value is not terminal proof and the attempt stays held.
TERMINAL_FINISH_REASONS = frozenset(("stop", "length"))


def provider_terminal_usage(out):
    """(prompt, completion) tokens when the envelope shows a finished generation, else None.

    Every choice has a recognized terminal finish_reason and usage is reported,
    so the provider's work for this request ended. Says nothing about
    acceptance, model or cost.
    """
    if not isinstance(out, dict):
        return None
    choices, usage = out.get("choices"), out.get("usage")
    if not isinstance(choices, list) or not choices or not all(
            isinstance(c, dict) and c.get("finish_reason") in TERMINAL_FINISH_REASONS for c in choices):
        return None
    if not isinstance(usage, dict):
        return None
    counts = (usage.get("prompt_tokens"), usage.get("completion_tokens"))
    if any(isinstance(n, bool) or not isinstance(n, int) or n < 0 for n in counts):
        return None
    return counts


def completed_hosted_text(out, expected_model):
    if not isinstance(out, dict) or out.get("model") != expected_model:
        raise HostedProviderError("hosted model identity missing or mismatched")
    choices = out.get("choices")
    if not isinstance(choices, list) or len(choices) != 1 or not isinstance(choices[0], dict):
        raise HostedProviderError("invalid hosted choices")
    choice = choices[0]
    message = choice.get("message")
    if choice.get("finish_reason") != "stop" or not isinstance(message, dict):
        raise HostedProviderError("hosted generation incomplete")
    if message.get("tool_calls") or message.get("refusal"):
        raise HostedProviderError("unsupported hosted completion")
    text = message.get("content")
    # Never substitute reasoning_content for the final answer; embedded traces
    # are rejected, not heuristically stripped into an apparently valid answer.
    if not isinstance(text, str) or not text.strip() or re.search(r"</?(?:think|analysis)\b", text, re.I):
        raise HostedProviderError("hosted final content missing or invalid")
    usage = out.get("usage")
    if not isinstance(usage, dict):
        raise HostedProviderError("hosted usage missing")
    counts = [usage.get(k) for k in ("prompt_tokens", "completion_tokens")]
    if any(isinstance(n, bool) or not isinstance(n, int) or n < 0 for n in counts):
        raise HostedProviderError("invalid hosted usage")
    return text.strip(), *counts
