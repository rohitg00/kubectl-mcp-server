import json
import logging
import os
import re
import subprocess
import shutil
import sys
from typing import Any, List

import yaml

_log_file = os.environ.get("MCP_LOG_FILE")
_log_level = logging.DEBUG if os.environ.get("MCP_DEBUG", "").lower() in ("1", "true") else logging.INFO

_handlers: List[logging.Handler] = []
if _log_file:
    try:
        os.makedirs(os.path.dirname(_log_file), exist_ok=True)
        _handlers.append(logging.FileHandler(_log_file))
    except (OSError, ValueError):
        _handlers.append(logging.StreamHandler(sys.stderr))
else:
    _handlers.append(logging.StreamHandler(sys.stderr))

logging.basicConfig(
    level=_log_level,
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    handlers=_handlers
)

for handler in logging.root.handlers[:]:
    if isinstance(handler, logging.StreamHandler) and handler.stream == sys.stdout:
        logging.root.removeHandler(handler)

logger = logging.getLogger("mcp-server")


def get_logger(name: str = "mcp-server") -> logging.Logger:
    return logging.getLogger(name)


REDACTED = "[REDACTED]"
_LAST_APPLIED = "kubectl.kubernetes.io/last-applied-configuration"
_JWT = re.compile(r"eyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]+")
_BEARER = re.compile(r"(Bearer\s+)[A-Za-z0-9._~+/=-]{16,}")
# Kubeconfig credential fields. kind/vind get-kubeconfig tools return a full
# kubeconfig (cluster-admin client key for kind) as read-only tools; the
# Secret-kind redaction below never fires on it because a kubeconfig does
# not contain the word "secret", so these fields need their own pass.
_KUBECONFIG_CREDENTIAL_KEYS = frozenset({"client-certificate-data", "client-key-data"})
# YAML node properties may precede a value: client-key-data: &key !!str <value>
_YAML_PROPS = r"(?:(?:&[^\s]+|!(?:<[^>\s]+>|!?[A-Za-z]+))[ \t]+)*"
# Inline form, for text that does not parse and for JSON-escaped kubeconfig
# text (hence the optional backslashes before quotes). The lookbehind keeps
# longer field names that merely end with a credential field (e.g. a
# ConfigMap's include-client-certificate-data) untouched. Whitespace around
# the separator is [ \t], never \s: \s crosses newlines, so an empty value
# would eat the next field's name and leak that field's value. A value on
# the following line is taken only when that line is not itself a field, and
# indented continuation lines (folded or quoted multi-line base64) are
# consumed, but a following field line (name + colon) is not.
_KUBECONFIG_CREDENTIAL = re.compile(
    r"(?P<prefix>(?<![A-Za-z0-9_-])(?:client-certificate-data|client-key-data)"
    r"(?:\\?[\"'])?[ \t]*[:=](?:[ \t]*" + _YAML_PROPS
    + r"|[ \t]*(?:(?:\r?\n|\\n)[ \t]*)+" + _YAML_PROPS
    + r"(?=(?:\\?[\"'])?[A-Za-z0-9+/])"
    + r"(?!(?:\\?[\"'])?[A-Za-z0-9_-]+(?:\\?[\"'])?[ \t]*[:=])))"
    r"(?P<quote>\\?[\"'])?"
    r"(?P<value>[A-Za-z0-9+/][A-Za-z0-9+/=_-]*"
    r"(?:(?:\r?\n|\\n)[ \t]+[A-Za-z0-9+/][A-Za-z0-9+/=_-]*"
    r"(?=[ \t]*(?:\r?\n|\\n|$|\\?[\"'])))*)"
    r"(?P<close>\\?[\"'])?"
)
# YAML block scalar form: client-key-data: |-\n<indented base64 lines>, with
# an optionally quoted key, anchor/tag, and a comment after the indicator.
# Blank lines inside the body are part of the scalar, not its end.
_KUBECONFIG_CREDENTIAL_BLOCK = re.compile(
    r"^(?P<indent>[ ]*)(?P<dash>- )?(?P<keyquote>[\"']?)"
    r"(?P<key>client-certificate-data|client-key-data)(?P=keyquote)"
    r"[ \t]*[:=][ \t]*(?P<props>" + _YAML_PROPS + r")"
    r"[|>](?:[+-]?\d*|\d*[+-]?)[ \t]*(?:#[^\n]*)?\r?\n"
    r"(?P<body>(?:[ \t]*\r?\n|(?P=indent)[ ]+[^\n]*(?:\n|$))+)",
    re.MULTILINE,
)
# Same block scalar inside JSON-escaped text, where newlines are literal \n.
# A body line ends at the next \n or the closing quote; a following field
# line contains a colon, so it is never consumed as body.
_KUBECONFIG_CREDENTIAL_BLOCK_ESCAPED = re.compile(
    r"(?P<prefix>(?<![A-Za-z0-9_-])[\"']?(?:client-certificate-data|client-key-data)"
    r"(?:\\?[\"'])?[ \t]*[:=][ \t]*" + _YAML_PROPS + r")"
    r"[|>](?:[+-]?\d*|\d*[+-]?)[ \t]*(?:#[^\\]*?)?"
    r"(?:\\n(?:[ ]*(?:[A-Za-z0-9+/][A-Za-z0-9+/=_~. -]*|-{3,}[A-Za-z0-9 -]*-*)[ ]*|[ ]*)"
    r"(?=\\n|\\\"|\"|$))+"
)


def _mask_kubeconfig_credentials(text: str) -> str:
    def _inline(match: re.Match) -> str:
        # Keep the quoting style valid in its context: a bare [REDACTED]
        # would parse as a YAML sequence, double quotes would break a JSON
        # string embedding the kubeconfig, and a single-quoted value must
        # not gain a second pair of single quotes.
        prefix, quote, close = match.group("prefix", "quote", "close")
        if quote == '\\"':  # JSON-escaped embedding; keep its escaped quotes
            return f"{prefix}{quote}'{REDACTED}'{close or ''}"
        if quote == '"' and close == '"':
            return f'{prefix}"{REDACTED}"'
        # Preserve a closing double quote: it may be the delimiter of a
        # JSON string embedding a plain YAML value.
        suffix = close if close in ('"', '\\"') else ""
        return f"{prefix}'{REDACTED}'{suffix}"

    def _block(match: re.Match) -> str:
        # Drop the block indicator and its body, leaving a plain scalar so
        # the masked document still parses. Lines at or above the key's
        # column are siblings, not body: the regex alone cannot tell when
        # the key shares its line with a "- " list marker, so hand any
        # such lines (and the blank lines before them) back untouched.
        indent, dash, key = match.group("indent", "dash", "key")
        props = match.group("props").strip()
        lines = match.group("body").splitlines(keepends=True)
        key_column = len(indent) + (2 if dash else 0)
        keep_from = len(lines)
        for index, line in enumerate(lines):
            if line.strip() and len(line) - len(line.lstrip(" ")) <= key_column:
                keep_from = index
                break
        content_end = keep_from
        while content_end > 0 and not lines[content_end - 1].strip():
            content_end -= 1
        trailing = "".join(lines[content_end:keep_from])
        # The restored remainder can hold a sibling credential block the
        # outer match swallowed; re.sub never rescans replacement text.
        rest = _KUBECONFIG_CREDENTIAL_BLOCK.sub(_block, "".join(lines[keep_from:]))
        anchor = f"{props} " if props else ""
        return f"{indent}{dash or ''}{key}: {anchor}'{REDACTED}'\n{trailing}{rest}"

    text = _KUBECONFIG_CREDENTIAL_BLOCK_ESCAPED.sub(
        lambda match: f"{match.group('prefix')}'{REDACTED}'", text)
    text = _KUBECONFIG_CREDENTIAL_BLOCK.sub(_block, text)
    return _KUBECONFIG_CREDENTIAL.sub(_inline, text)


def secret_masking_enabled() -> bool:
    return os.environ.get("MCP_MASK_SECRETS", "true").lower() not in ("0", "false", "no")


_SECRET_KIND_LINE = re.compile(r"^\s*kind:\s*[\"']?secret[\"']?\s*$", re.IGNORECASE | re.MULTILINE)
_SECRET_FIELD = re.compile(r"^(\s*[\"']?(data|stringData|kubectl\.kubernetes\.io/last-applied-configuration)[\"']?:)(.*)$")


def _may_hold_secret(text: str) -> bool:
    return "secret" in text.lower() and ("\n" in text or text.lstrip().startswith(("{", "[")))


def _may_hold_kubeconfig_credentials(text: str) -> bool:
    # Parseable YAML/JSON mentioning a credential field goes through
    # document redaction, which covers every quoting/block/anchor form;
    # the text pass above is the fallback for what does not parse.
    return any(key in text for key in _KUBECONFIG_CREDENTIAL_KEYS)


def _kind(obj: dict) -> str:
    return str(obj.get("kind", "")).lower()


def _credential_values(obj: Any, values=None, seen=None) -> set:
    """Credential values anywhere in obj, so copies of them can be scrubbed.

    A YAML alias (other: *key) or a duplicated field would otherwise keep
    the value after the credential field itself is masked. Short values
    are not collected: scrubbing a common short string everywhere would
    do more damage than the copy it prevents.
    """
    if values is None:
        values, seen = set(), set()
    if isinstance(obj, dict):
        if id(obj) in seen:
            return values
        seen.add(id(obj))
        for key, value in obj.items():
            if key in _KUBECONFIG_CREDENTIAL_KEYS:
                if isinstance(value, str) and len(value) >= 8:
                    values.add(value)
                elif isinstance(value, bytes) and len(value) >= 8:
                    try:
                        values.add(value.decode())
                    except UnicodeDecodeError:
                        pass
            _credential_values(value, values, seen)
    elif isinstance(obj, (list, tuple)):
        if id(obj) in seen:
            return values
        seen.add(id(obj))
        for item in obj:
            _credential_values(item, values, seen)
    elif isinstance(obj, str) and "client-" in obj:
        for match in _KUBECONFIG_CREDENTIAL.finditer(obj):
            for token in re.split(r"(?:\r?\n|\\n)[ \t]+", match.group("value")):
                if len(token) >= 8:
                    values.add(token)
        # Block scalars carry the value in the body, not inline, so a copy
        # of it elsewhere survived unless the body tokens are collected.
        for match in _KUBECONFIG_CREDENTIAL_BLOCK.finditer(obj):
            for token in match.group("body").split():
                if len(token) >= 8:
                    values.add(token)
        for match in _KUBECONFIG_CREDENTIAL_BLOCK_ESCAPED.finditer(obj):
            for token in re.findall(r"[A-Za-z0-9+/][A-Za-z0-9+/=_-]{7,}", match.group(0)):
                if token not in _KUBECONFIG_CREDENTIAL_KEYS:
                    values.add(token)
        # A parseable embedded document resolves anchors/aliases and every
        # quoting form; collect from it too (guarded against re-parsing
        # the same string through a nested scalar).
        if id(obj) not in seen:
            seen.add(id(obj))
            try:
                docs = [json.loads(obj)] if obj.lstrip().startswith(("{", "[")) \
                    else list(yaml.safe_load_all(obj))
            except (ValueError, yaml.YAMLError):
                docs = []
            for doc in docs:
                if isinstance(doc, (dict, list)):
                    _credential_values(doc, values, seen)
    return values


def _scrub_credential_values(obj: Any, values: set, cache=None) -> Any:
    if cache is None:
        cache = {}
    if isinstance(obj, str):
        for value in values:
            obj = obj.replace(value, REDACTED)
        return obj
    if isinstance(obj, bytes):
        for value in values:
            obj = obj.replace(value.encode(), REDACTED.encode())
        return obj
    if isinstance(obj, dict):
        if id(obj) in cache:
            return cache[id(obj)]
        out: dict = {}
        cache[id(obj)] = out
        for key, value in obj.items():
            if isinstance(key, str):
                key = _scrub_credential_values(key, values, cache)
            out[key] = _scrub_credential_values(value, values, cache)
        return out
    if isinstance(obj, (list, tuple)):
        if id(obj) in cache:
            return cache[id(obj)]
        out_list: list = []
        cache[id(obj)] = out_list
        out_list.extend(_scrub_credential_values(item, values, cache) for item in obj)
        if isinstance(obj, tuple):
            cache[id(obj)] = tuple(out_list)
            return cache[id(obj)]
        return out_list
    return obj


def redact_secrets(obj: Any, _cache=None, _active=None, _collect=True) -> Any:
    """Return a copy of obj with the values of any Kubernetes Secret redacted."""
    if _collect and isinstance(obj, (dict, list, tuple)):
        values = _credential_values(obj)
        redacted = redact_secrets(obj, _collect=False)
        return _scrub_credential_values(redacted, values) if values else redacted
    if isinstance(obj, str):
        if _may_hold_secret(obj) or _may_hold_kubeconfig_credentials(obj):
            # Document redaction leaves unparseable text unchanged, so the
            # credential pass must run on its result either way.
            obj = _redact_documents(obj)
        return _mask_kubeconfig_credentials(obj)
    if not isinstance(obj, (dict, list, tuple)):
        return obj
    # YAML anchors make shared and even recursive structures; cache shared
    # nodes (also stops alias-expansion blowup) and break cycles.
    if _cache is None:
        _cache, _active = {}, set()
    if id(obj) in _cache:
        return _cache[id(obj)]
    if id(obj) in _active:
        return REDACTED
    _active.add(id(obj))
    try:
        if isinstance(obj, (list, tuple)):
            items = [redact_secrets(item, _cache, _active, False) for item in obj]
            result: Any = items if isinstance(obj, list) else tuple(items)
        else:
            source = obj
            if _kind(obj) == "secretlist" and isinstance(obj.get("items"), list):
                source = {**obj, "items": [{"kind": "Secret", **i} if isinstance(i, dict) else i
                                            for i in obj["items"]]}
            out = {
                k: REDACTED if k in _KUBECONFIG_CREDENTIAL_KEYS and v is not None
                else redact_secrets(v, _cache, _active, False)
                for k, v in source.items()
            }
            if _kind(out) == "secret":
                for field in ("data", "stringData"):
                    if isinstance(out.get(field), dict):
                        out[field] = {k: REDACTED for k in out[field]}
                annotations = (out.get("metadata") or {}).get("annotations")
                if isinstance(annotations, dict) and _LAST_APPLIED in annotations:
                    annotations[_LAST_APPLIED] = REDACTED
            result = out
    finally:
        _active.discard(id(obj))
    _cache[id(obj)] = result
    return result


def _deep_equal(left: Any, right: Any, seen=None) -> bool:
    """Graph-aware equality: each container pair is compared once, so a
    YAML alias-doubling graph does not take exponential time to compare."""
    if seen is None:
        seen = set()
    if isinstance(left, dict) and isinstance(right, dict):
        if (id(left), id(right)) in seen:
            return True
        seen.add((id(left), id(right)))
        return len(left) == len(right) and all(
            key in right and _deep_equal(value, right[key], seen)
            for key, value in left.items())
    if isinstance(left, (list, tuple)) and isinstance(right, (list, tuple)):
        if (id(left), id(right)) in seen:
            return True
        seen.add((id(left), id(right)))
        return len(left) == len(right) and all(
            _deep_equal(a, b, seen) for a, b in zip(left, right))
    return type(left) is type(right) and left == right


def _redact_parsed(text: str) -> str:
    try:
        if text.lstrip().startswith(("{", "[")):
            try:
                data = json.loads(text)
            except ValueError:
                return text
            if not isinstance(data, (dict, list)):
                return text
            redacted = redact_secrets(data)
            return text if _deep_equal(redacted, data) else json.dumps(redacted, indent=2)
        try:
            docs = list(yaml.safe_load_all(text))
        except yaml.YAMLError:
            return text
        redacted = [redact_secrets(d) if isinstance(d, (dict, list)) else d for d in docs]
        if _deep_equal(redacted, docs):
            return text
        # Prefer masking the source text: reserializing the whole document
        # rewrites unrelated scalars (YAML 1.2 `on` comes back `true`).
        # Only fall back to the dump when the text pass leaves a collected
        # credential value behind (exotic forms it cannot reach), or a
        # Secret document needs its data fields redacted.
        if not any(isinstance(d, dict) and _kind(d) in ("secret", "secretlist")
                   for d in docs):
            masked = _mask_kubeconfig_credentials(text)
            values = _credential_values(docs)
            tokens = {token for value in values for token in value.split()
                      if len(token) >= 8}
            if masked != text and not any(token in masked for token in tokens):
                return masked
        return yaml.safe_dump_all(redacted, default_flow_style=False, sort_keys=False)
    except (RecursionError, TypeError, ValueError, yaml.YAMLError):
        # Deeply nested or otherwise undumpable documents fall back to the
        # text passes in the caller instead of failing the tool result.
        return text


def _redact_secret_blocks(text: str) -> str:
    """Line-based fallback for Secret manifests embedded in text that does not parse."""
    out, block_indent, drop_block = [], None, False
    for line in text.splitlines(keepends=True):
        body, indent = line.strip(), len(line) - len(line.lstrip())
        eol = "\n" if line.endswith("\n") else ""
        if block_indent is not None and body and indent <= block_indent:
            block_indent = None
        if block_indent is not None:
            if not body:
                out.append(line)
            elif ":" in body and not drop_block:
                out.append(f'{line.split(":", 1)[0]}: "{REDACTED}"{eol}')
            continue
        match = _SECRET_FIELD.match(line)
        if match:
            block_indent = indent
            drop_block = bool(match.group(3).strip()) or match.group(2).startswith("kubectl.")
            if drop_block:
                line = f'{match.group(1)} "{REDACTED}"{eol}'
        out.append(line)
    return "".join(out)


def _redact_documents(text: str) -> str:
    redacted = _redact_parsed(text)
    if redacted is text and _SECRET_KIND_LINE.search(text):
        return _redact_secret_blocks(text)
    return redacted


def mask_secrets(text: str) -> str:
    """Redact Secret values, bearer tokens and JWTs from tool output text."""
    if not text:
        return text
    if _may_hold_secret(text) or _may_hold_kubeconfig_credentials(text):
        text = _redact_documents(text)
    text = _mask_kubeconfig_credentials(text)
    text = _BEARER.sub(r"\1" + REDACTED, text)
    return _JWT.sub(REDACTED, text)


def check_tool_availability(tool: str) -> bool:
    try:
        if shutil.which(tool) is None:
            return False
        if tool == "kubectl":
            subprocess.check_output(
                [tool, "version", "--client", "--output=json"],
                stderr=subprocess.PIPE,
                timeout=2
            )
        elif tool == "helm":
            subprocess.check_output(
                [tool, "version", "--short"],
                stderr=subprocess.PIPE,
                timeout=2
            )
        return True
    except (subprocess.SubprocessError, subprocess.TimeoutExpired, FileNotFoundError):
        return False


def check_kubectl_availability() -> bool:
    return check_tool_availability("kubectl")


def check_helm_availability() -> bool:
    return check_tool_availability("helm")


def check_dependencies() -> bool:
    all_available = True
    for tool in ["kubectl", "helm"]:
        if not check_tool_availability(tool):
            logger.warning(f"{tool} not found in PATH. Operations requiring {tool} will not work.")
            all_available = False
    return all_available
