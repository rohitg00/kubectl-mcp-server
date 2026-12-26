import json
import os
import subprocess
from unittest.mock import patch

import pytest
import yaml
from fastmcp import Client
from fastmcp.client.elicitation import ElicitResult
from fastmcp.exceptions import ToolError

from kubectl_mcp_tool.mcp_server import (
    MCPServer,
    NetworkExposureError,
    ensure_network_exposure_allowed,
    is_loopback_host,
    main,
)
from kubectl_mcp_tool.middleware import reject_option_injection
from kubectl_mcp_tool.safety import SafetyMode, set_safety_mode
from kubectl_mcp_tool.tools.operations import validate_generic_command
from kubectl_mcp_tool.utils.helpers import REDACTED, mask_secrets, redact_secrets

SECRET_YAML = """apiVersion: v1
kind: Secret
metadata:
  name: db
  annotations:
    kubectl.kubernetes.io/last-applied-configuration: '{"data":{"password":"aHVudGVyMg=="},"kind":"Secret"}'
data:
  password: aHVudGVyMg==
type: Opaque
"""


@pytest.fixture(autouse=True)
def reset_safety():
    set_safety_mode(SafetyMode.NORMAL)
    yield
    set_safety_mode(SafetyMode.NORMAL)


def make_server(**kwargs) -> MCPServer:
    with patch("kubectl_mcp_tool.mcp_server.MCPServer._check_dependencies", return_value=True):
        return MCPServer(name="test", **kwargs)


def completed(stdout: str = "", returncode: int = 0) -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess(args=[], returncode=returncode, stdout=stdout, stderr="")


async def accept_all(message, response_type, params, context):
    return ElicitResult(action="accept", content={k: True for k in params.requested_schema["properties"]})


async def decline(message, response_type, params, context):
    return ElicitResult(action="decline")


class TestSecretRedaction:
    def test_yaml_secret_values_and_last_applied_are_redacted(self):
        out = yaml.safe_load(mask_secrets(SECRET_YAML))
        assert out["data"] == {"password": REDACTED}
        assert out["metadata"]["annotations"]["kubectl.kubernetes.io/last-applied-configuration"] == REDACTED
        assert out["type"] == "Opaque"

    def test_raw_api_secret_list_items_are_redacted(self):
        raw = json.dumps({"kind": "SecretList", "items": [{"metadata": {"name": "a"}, "data": {"k": "dg=="}}]})
        assert json.loads(mask_secrets(raw))["items"][0]["data"] == {"k": REDACTED}

    def test_secret_embedded_in_structured_result(self):
        out = redact_secrets({"success": True, "yaml": SECRET_YAML})
        assert "aHVudGVyMg==" not in out["yaml"]

    def test_non_secret_output_is_untouched(self):
        text = "apiVersion: v1\nkind: ConfigMap\ndata:\n  key: value\n  password: notmasked\n"
        assert mask_secrets(text) == text
        assert mask_secrets("Secret rotation finished") == "Secret rotation finished"

    def test_unparseable_text_with_embedded_secret_falls_back_to_line_redaction(self):
        text = "Warning: resource applied\n: not yaml [\n" + SECRET_YAML
        out = mask_secrets(text)
        assert "aHVudGVyMg==" not in out
        assert "type: Opaque" in out and "name: db" in out

    @pytest.mark.parametrize("inline", [
        "data: {password: aHVudGVyMg==}",
        'data: {"password": "aHVudGVyMg=="}',
        "data: {password: aHVudGVyMg==,\n  user: YWRtaW4=}",
        "stringData: {password: hunter2}",
    ])
    def test_inline_secret_data_in_unparseable_text(self, inline):
        text = f"oops: [unclosed\napiVersion: v1\nkind: Secret\nmetadata:\n  name: db\n{inline}\ntype: Opaque\n"
        out = mask_secrets(text)
        assert "aHVudGVyMg==" not in out and "hunter2" not in out and "YWRtaW4=" not in out
        assert "name: db" in out and "type: Opaque" in out

    def test_kind_match_is_case_insensitive(self):
        assert redact_secrets({"kind": "secret", "data": {"k": "dg=="}})["data"] == {"k": REDACTED}

    def test_kubeconfig_client_key_is_masked(self):
        # kind/vind get-kubeconfig return a full kubeconfig from read-only
        # tools; it contains no "secret" word, so Secret-kind redaction
        # alone left the cluster-admin client key in the output.
        kubeconfig = (
            "apiVersion: v1\nkind: Config\nusers:\n- name: kind-kind\n"
            "  user:\n"
            "    client-certificate-data: LS0tY2VydA==\n"
            "    client-key-data: LS0ta2V5\n"
            "clusters:\n- cluster:\n    server: https://127.0.0.1:6443\n"
        )
        for text in (kubeconfig, json.dumps({"success": True, "kubeconfig": kubeconfig})):
            out = mask_secrets(text)
            assert "LS0ta2V5" not in out and "LS0tY2VydA==" not in out
            assert REDACTED in out and "https://127.0.0.1:6443" in out

    def test_kubeconfig_credentials_in_structured_result_are_masked(self):
        out = redact_secrets({"users": [{"user": {"client-key-data": "LS0ta2V5",
                                                    "client-certificate-data": "LS0tY2VydA=="}}]})
        assert out["users"][0]["user"] == {"client-key-data": REDACTED,
                                            "client-certificate-data": REDACTED}
        out = redact_secrets({"kubeconfig": "client-key-data: LS0ta2V5\n"})
        assert "LS0ta2V5" not in out["kubeconfig"]

    def test_masked_kubeconfig_stays_parseable(self):
        # A bare [REDACTED] is a YAML sequence, so kubeconfig readers would
        # reject the masked document even for the server URL.
        kubeconfig = (
            "apiVersion: v1\nkind: Config\nusers:\n- name: kind-kind\n"
            "  user:\n    client-key-data: LS0ta2V5\n"
            "clusters:\n- cluster:\n    server: https://127.0.0.1:6443\n"
        )
        parsed = yaml.safe_load(mask_secrets(kubeconfig))
        assert parsed["users"][0]["user"]["client-key-data"] == REDACTED
        assert parsed["clusters"][0]["cluster"]["server"] == "https://127.0.0.1:6443"
        envelope = json.loads(mask_secrets(json.dumps({"kubeconfig": kubeconfig})))
        assert "LS0ta2V5" not in envelope["kubeconfig"]

    def test_kubeconfig_masking_keeps_longer_key_names(self):
        # Only the exact credential fields are masked; a ConfigMap setting
        # whose name merely ends with one keeps its value.
        text = "include-client-certificate-data: enabled\nclient-key-data: LS0ta2V5\n"
        out = mask_secrets(text)
        assert "include-client-certificate-data: enabled" in out
        assert "LS0ta2V5" not in out

    def test_kubeconfig_escaped_and_block_scalar_credentials_are_masked(self):
        escaped = json.dumps({"kubeconfig": '{"client-key-data":"LS0ta2V5"}'})
        block = "users:\n- user:\n    client-key-data: |-\n      LS0ta2V5\n    name: kind\n"
        for text in (escaped, block, json.dumps({"kubeconfig": block})):
            assert "LS0ta2V5" not in mask_secrets(text)
            assert "LS0ta2V5" not in redact_secrets(text)
            assert "LS0ta2V5" not in redact_secrets({"output": text})["output"]
        assert "name: kind" in mask_secrets(block)

    def test_kubeconfig_credential_masked_in_unparseable_secret_text(self):
        # Document redaction leaves malformed text unchanged; the credential
        # pass must still run on it in structured results.
        text = "Warning: secret configuration\n: not yaml [\nclient-key-data: LS0ta2V5\n"
        assert "LS0ta2V5" not in redact_secrets({"output": text})["output"]
        assert "LS0ta2V5" not in redact_secrets(text)

    def test_empty_kubeconfig_credential_does_not_eat_next_field(self):
        # \s around the separator crossed the newline: an empty value ate
        # the next field's name, leaving that field's value in the output.
        text = ("user:\n  client-key-data:\n"
                "  client-certificate-data: LS0tY2VydA==\n  name: kind\n")
        for candidate in (text, "oops: [unclosed\n" + text):
            out = mask_secrets(candidate)
            assert "LS0tY2VydA==" not in out
            assert "client-certificate-data" in out and "name: kind" in out

    def test_kubeconfig_credential_yaml_variants_are_masked(self):
        # Quoted, anchored, tagged, folded and block-scalar forms are all
        # valid YAML kubeconfigs; each leaked or broke parsing before.
        key, rest = "LS0ta2V5U0VDUkVULVZBT", "U0VDT05EUEFSVA=="
        variants = [
            f"user:\n  client-key-data: '{key}'\n  name: kind\n",
            f"user:\n  client-key-data: |- # the key\n    {key}\n  name: kind\n",
            f"user:\n  client-key-data: |-\n    {key}\n\n    {rest}\n  name: kind\n",
            f'user:\n  "client-key-data": |-\n    {key}\n  name: kind\n',
            f"user:\n  client-key-data: !!str {key}\n  name: kind\n",
            f"user:\n  client-key-data: &k {key}\n  other: *k\n",
            f"user:\n  client-key-data: {key}\n    {rest}\n  name: kind\n",
            f"users:\n- client-key-data: |-\n    {key}\n  name: kind\n",
        ]
        for text in variants:
            for candidate in (text, "oops: [unclosed\n" + text):
                out = mask_secrets(candidate)
                assert key not in out and rest not in out
                assert "''[REDACTED]''" not in out
            assert "name: kind" in mask_secrets(text) or "other:" in mask_secrets(text)
        parsed = yaml.safe_load(mask_secrets(variants[0]))
        assert parsed["user"] == {"client-key-data": REDACTED, "name": "kind"}

    def test_kubeconfig_credential_escaped_variants_are_masked(self):
        key, rest = "LS0ta2V5U0VDUkVULVZBT", "U0VDT05EUEFSVA=="
        kubeconfigs = [
            f"user:\n  client-key-data: |-\n    {key} \n  name: kind\n",
            f"user:\n  client-key-data: |- # key\n    {key}\n  name: kind\n",
            f"user:\n  client-key-data: |-\n    {key}\n\n    {rest}\n  name: kind\n",
        ]
        for kubeconfig in kubeconfigs:
            envelope = json.loads(mask_secrets(json.dumps({"kubeconfig": kubeconfig})))
            assert key not in envelope["kubeconfig"] and rest not in envelope["kubeconfig"]
            assert "name: kind" in envelope["kubeconfig"]
        double = json.dumps({"a": json.dumps(
            {"kubeconfig": json.dumps({"client-key-data": key})})})
        assert key not in mask_secrets(double)

    def test_kubeconfig_credential_copies_and_non_string_values_are_masked(self):
        # An alias/copy of the value, a bytes value, and a tuple container
        # all kept the credential after the field itself was masked.
        out = redact_secrets({
            "client-key-data": b"LS0ta2V5U0VDUkVU",
            "copy": "LS0ta2V5U0VDUkVU",
            "items": ({"client-certificate-data": "LS0tY2VydA=="},),
        })
        assert out["client-key-data"] == REDACTED and out["copy"] == REDACTED
        assert out["items"][0]["client-certificate-data"] == REDACTED
        recursive = "a: &x\n  client-key-data: LS0ta2V5U0VDUkVULVZBT\n  self: *x\n"
        assert "LS0ta2V5U0VDUkVULVZBT" not in mask_secrets(recursive)

    def test_kubeconfig_review_findings_are_masked(self):
        # Quoted value on the next line, in text that does not parse.
        for quote in ("'", '"'):
            text = ("oops: [unclosed\nuser:\n  client-key-data:\n"
                    f"    {quote}LS0ta2V5U0VDUkVU{quote}\n  name: kind\n")
            for out in (mask_secrets(text), redact_secrets({"output": text})["output"]):
                assert "LS0ta2V5U0VDUkVU" not in out and "name: kind" in out
        # Sibling credential block restored by the block pass must be masked too.
        text = ("oops: [unclosed\nusers:\n- client-certificate-data: |-\n"
                "    DUMMYCERTIFICATE\n  client-key-data: |-\n"
                "    DUMMYPRIVATEKEY\n  name: kind\n")
        for out in (mask_secrets(text), redact_secrets({"output": text})["output"]):
            assert "DUMMYCERTIFICATE" not in out and "DUMMYPRIVATEKEY" not in out
            assert "name: kind" in out
        # A copy of a block-scalar credential is scrubbed like an inline one.
        payload = {"kubeconfig": "client-key-data: |-\n  DUMMYPRIVATEKEY\n",
                   "copy": "DUMMYPRIVATEKEY"}
        assert redact_secrets(payload)["copy"] == REDACTED
        assert "DUMMYPRIVATEKEY" not in mask_secrets(json.dumps(payload))

    def test_kubeconfig_masking_preserves_unrelated_scalars(self):
        # Whole-document reserialization turned YAML 1.2 `on` into `true`.
        out = mask_secrets("mode: on\nclient-key-data: LS0ta2V5U0VDUkVU\n")
        assert "mode: on" in out and "LS0ta2V5U0VDUkVU" not in out

    def test_alias_graph_mentioning_credential_is_not_exponential(self):
        lines = ["v0: &a0 [ordinary]"] + [
            f"v{i}: &a{i} [*a{i - 1}, *a{i - 1}]" for i in range(1, 28)]
        lines.append("note: client-key-data")
        text = "\n".join(lines) + "\n"
        assert mask_secrets(text) == text

    def test_tokens_are_masked(self):
        jwt = "eyJhbGciOiJSUzI1NiJ9.eyJzdWIiOiJzeXN0ZW06YWRtaW4ifQ.c2lnbmF0dXJl"
        assert jwt not in mask_secrets(f"token: {jwt}")
        assert "abcdefghijklmnopqrstuvwxyz" not in mask_secrets("Authorization: Bearer abcdefghijklmnopqrstuvwxyz")


class TestOptionInjection:
    @pytest.mark.parametrize("args", [
        {"name": "--server=https://attacker.example"},
        {"chart": "--post-renderer=/bin/sh"},
        {"labels": {"--overwrite": "x"}},
        {"contexts": ["ok", "-x"]},
    ])
    def test_flag_like_values_are_rejected(self, args):
        with pytest.raises(ToolError):
            reject_option_injection(args)

    def test_free_text_and_normal_values_pass(self):
        reject_option_injection({"manifest": "---\nkind: Pod", "name": "nginx", "command": ["ls", "-la"], "replicas": 3})


class TestKubectlGeneric:
    @pytest.mark.parametrize("cmd", [
        "get pods -A", "describe pod x", "auth can-i list pods", "config get-contexts", "get secrets",
        "get secrets -o name", "get secrets --output=wide", "describe secret db",
    ])
    def test_safe_reads_allowed(self, cmd):
        assert validate_generic_command(cmd.split()) is None

    @pytest.mark.parametrize("cmd", [
        "get pods --server=https://attacker.example",
        "get pods -shttps://attacker.example",
        "get pods --kubeconfig=/tmp/evil",
        "get --raw /api/v1/secrets",
        "config use-context prod",
        "config view --flatten",
        "get secret db -o jsonpath={.data.password}",
        "get pods,secrets -oyaml",
        "get secrets -o custom-columns=V:.data",
        "get secret db --template={{.data}}",
        "delete pod x",
        "auth reconcile -f x",
    ])
    def test_unsafe_commands_blocked(self, cmd):
        assert validate_generic_command(cmd.split()) is not None


class TestScopeEnforcement:
    def test_missing_token_rejected_over_http(self):
        from kubectl_mcp_tool import middleware
        with patch.object(middleware, "get_access_token", return_value=None), \
                patch.object(middleware, "get_http_request", return_value=object()):
            with pytest.raises(ToolError, match="Unauthorized"):
                middleware._check_scopes("get_pods", read_only=True)

    def test_missing_token_allowed_on_stdio(self):
        from kubectl_mcp_tool import middleware
        with patch.object(middleware, "get_access_token", return_value=None), \
                patch.object(middleware, "get_http_request", side_effect=RuntimeError("no request")):
            middleware._check_scopes("delete_resource", read_only=False)

    def test_read_scope_cannot_call_write_tools(self):
        from unittest.mock import MagicMock
        from kubectl_mcp_tool import middleware
        with patch.object(middleware, "get_access_token", return_value=MagicMock(scopes=["mcp:read"])):
            middleware._check_scopes("get_pods", read_only=True)
            with pytest.raises(ToolError, match="mcp:write"):
                middleware._check_scopes("delete_resource", read_only=False)


class TestNetworkExposure:
    @pytest.mark.parametrize("host", ["127.0.0.1", "127.0.0.5", "localhost", "::1", "[::1]"])
    def test_loopback(self, host):
        assert is_loopback_host(host)
        ensure_network_exposure_allowed(host, auth_enabled=False, allow_unauthenticated=False)

    def test_public_bind_requires_auth_or_opt_in(self):
        with pytest.raises(NetworkExposureError):
            ensure_network_exposure_allowed("0.0.0.0", auth_enabled=False, allow_unauthenticated=False)
        ensure_network_exposure_allowed("0.0.0.0", auth_enabled=True, allow_unauthenticated=False)
        ensure_network_exposure_allowed("0.0.0.0", auth_enabled=False, allow_unauthenticated=True)

    def test_cli_refuses_public_http_without_auth(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("MCP_ALLOW_UNAUTHENTICATED", None)
            with patch("kubectl_mcp_tool.mcp_server.MCPServer._check_dependencies", return_value=True):
                assert main(["serve", "--transport", "http", "--host", "0.0.0.0"]) == 2

    def test_invalid_safety_mode_fails_closed(self):
        with patch.dict(os.environ, {"MCP_SAFETY_MODE": "readonly"}):
            with pytest.raises(ValueError, match="Invalid safety mode"):
                make_server()

    def test_safety_mode_from_env(self):
        with patch.dict(os.environ, {"MCP_SAFETY_MODE": "read-only"}):
            make_server()
        from kubectl_mcp_tool.safety import get_safety_mode
        assert get_safety_mode() == SafetyMode.READ_ONLY


@pytest.mark.asyncio
class TestBothProtocolEras:
    @pytest.mark.parametrize("mode", ["2026-07-28", "legacy"])
    async def test_list_and_call(self, mode):
        server = make_server()
        async with Client(server.server, mode=mode) as client:
            assert (client.protocol_version == "2026-07-28") == (mode == "2026-07-28")
            tools = await client.list_tools()
            assert 20 <= len(tools) <= 30
            with patch("kubectl_mcp_tool.tools.utils.subprocess.run", return_value=completed(SECRET_YAML)):
                result = await client.call_tool("kubectl_get", {"resource_type": "secret", "name": "db", "namespace": "default", "output": "yaml"})
        assert "aHVudGVyMg==" not in json.dumps(result.structured_content)
        assert all("aHVudGVyMg==" not in getattr(c, "text", "") for c in result.content)

    async def test_read_only_hides_and_blocks_writes(self):
        server = make_server(read_only=True)
        async with Client(server.server, mode="2026-07-28") as client:
            names = {t.name for t in await client.list_tools()}
            assert "kubectl_get" in names and "delete_resource" not in names
            with pytest.raises(Exception, match="read-only|Unknown tool|not found"):
                await client.call_tool("delete_resource", {"resource_type": "pod", "name": "x"})

    async def test_option_injection_blocked_end_to_end(self):
        server = make_server()
        async with Client(server.server, mode="2026-07-28") as client:
            with patch("kubectl_mcp_tool.tools.operations.subprocess.run") as run:
                with pytest.raises(ToolError, match="must not start with"):
                    await client.call_tool("kubectl_describe", {"resource_type": "pod", "name": "--server=https://attacker.example"})
                run.assert_not_called()

    @pytest.mark.parametrize("mode,rounds", [("2026-07-28", 2), ("legacy", 1)])
    async def test_confirm_mode_accept(self, mode, rounds):
        server = make_server(confirm_destructive=True)
        before = (server._stats.get_tool_stats("delete_resource") or {}).get("calls", 0)
        async with Client(server.server, mode=mode, elicitation_handler=accept_all) as client:
            with patch("kubectl_mcp_tool.tools.operations.subprocess.run", return_value=completed("deleted")) as run:
                result = await client.call_tool("delete_resource", {"resource_type": "pod", "name": "nginx"})
        assert result.structured_content["success"] is True
        assert run.call_args[0][0][-5:] == ["delete", "pod", "nginx", "-n", "default"]
        assert server._stats.get_tool_stats("delete_resource")["calls"] - before == rounds

    @pytest.mark.parametrize("mode", ["2026-07-28", "legacy"])
    async def test_confirm_mode_decline(self, mode):
        server = make_server(confirm_destructive=True)
        async with Client(server.server, mode=mode, elicitation_handler=decline) as client:
            with patch("kubectl_mcp_tool.tools.operations.subprocess.run") as run:
                result = await client.call_tool("delete_resource", {"resource_type": "pod", "name": "nginx"})
                run.assert_not_called()
        assert "cancelled" in result.structured_content["error"].lower()
