"""Confirmation prompts must show what will actually run (#109).

Two calls that differ only in the manifest, chart, repo, values or context
must not produce the same prompt: the user approves the prompt text, and on
modern connections the approval digest is computed from it.
"""
import hashlib
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from fastmcp import Client
from fastmcp.client.elicitation import ElicitResult

from kubectl_mcp_tool.mcp_server import MCPServer
from kubectl_mcp_tool.tools import helm, operations

SAFE = "apiVersion: v1\nkind: ConfigMap\nmetadata: {name: app-settings}\n"
ADMIN = (
    "apiVersion: rbac.authorization.k8s.io/v1\nkind: ClusterRoleBinding\n"
    "metadata: {name: helper}\n"
    "roleRef: {apiGroup: rbac.authorization.k8s.io, kind: ClusterRole, name: cluster-admin}\n"
    "subjects: [{kind: ServiceAccount, name: default, namespace: default}]\n"
)


@pytest.mark.asyncio
async def test_apply_and_upgrade_prompts_carry_the_arguments():
    prompts, commands = [], []

    async def user(message, response_type, params, context):
        prompts.append(message)
        return ElicitResult(action="decline")

    def fake_run(cmd, **kwargs):
        commands.append(cmd)
        return SimpleNamespace(returncode=0, stdout="ok", stderr="")

    def fake_check_output(cmd, **kwargs):
        commands.append(cmd)
        return "ok"

    server = MCPServer("test", confirm_destructive=True)
    server._check_tool_availability = lambda tool: True
    calls = [
        ("kubectl_apply", {"manifest": SAFE, "context": "staging"}),
        ("kubectl_apply", {"manifest": ADMIN, "context": "production"}),
        ("upgrade_helm_chart", {"name": "web", "chart": "bitnami/nginx", "namespace": "default"}),
        (
            "upgrade_helm_chart",
            {
                "name": "web",
                "chart": "tools/agent",
                "namespace": "default",
                "context": "production",
                "repo": "tools=https://charts.example",
                "values": {"replicas": 3},
            },
        ),
    ]
    with patch.object(operations.subprocess, "run", fake_run), patch.object(
        helm.subprocess, "check_output", fake_check_output
    ):
        async with Client(server.server, elicitation_handler=user) as client:
            for name, args in calls:
                await client.call_tool(name, args)

    assert commands == []  # every prompt was declined
    assert prompts[0] != prompts[1]
    assert "ConfigMap/app-settings" in prompts[0] and "staging" in prompts[0]
    assert "ClusterRoleBinding/helper" in prompts[1] and "production" in prompts[1]
    assert "cluster-admin" in prompts[1]
    assert prompts[2] != prompts[3]
    assert "bitnami/nginx" in prompts[2] and "current context" in prompts[2]
    assert "tools/agent" in prompts[3]
    assert "https://charts.example" in prompts[3]
    assert '"replicas": 3' in prompts[3] and "production" in prompts[3]


@pytest.mark.parametrize(
    "manifest,expected_label",
    [
        # Non-dict metadata is treated as absent, not a crash.
        ("kind: ConfigMap\nmetadata: oops\n", "ConfigMap/?"),
        ("kind: ConfigMap\nmetadata: [a, b]\n", "ConfigMap/?"),
        ("kind: ConfigMap\nmetadata: 42\n", "ConfigMap/?"),
        # Non-string scalar kind/name/namespace are stringified; container
        # values are named by type so the label stays bounded.
        (
            "kind: 123\nmetadata: {name: [x, y], namespace: 456}\n",
            "123/<list> (namespace 456)",
        ),
        (
            "kind: ConfigMap\nmetadata: {name: app, namespace: {a: 1}}\n",
            "ConfigMap/app (namespace <dict>)",
        ),
        # Unparsable YAML still prompts as an unparsed manifest.
        ("kind: [unclosed\n", "unparsed manifest"),
    ],
)
def test_apply_prompt_survives_malformed_manifest(manifest, expected_label):
    prompt = operations._apply_prompt_resource(manifest, "default", "")
    assert expected_label in prompt
    # The excerpt and digest of the original text are always shown, so
    # malformed manifests still prompt distinctly.
    assert manifest in prompt
    digest = hashlib.sha256(manifest.encode()).hexdigest()[:16]
    assert f"sha256:{digest}" in prompt


def test_malformed_manifests_prompt_differently():
    first = operations._apply_prompt_resource(
        "kind: ConfigMap\nmetadata: oops\n", "default", ""
    )
    second = operations._apply_prompt_resource(
        "kind: ConfigMap\nmetadata: different\n", "default", ""
    )
    assert first != second


def test_apply_prompt_survives_date_like_strings():
    # PyYAML raises ValueError for 2026-02-30; Kubernetes takes it as a
    # ConfigMap string, so the prompt must not fail the apply.
    manifest = (
        "kind: ConfigMap\nmetadata: {name: x}\n"
        "data: {billingDay: 2026-02-30}\n"
    )
    prompt = operations._apply_prompt_resource(manifest, "default", "")
    assert "unparsed manifest" in prompt and manifest in prompt


def test_apply_prompt_names_list_items():
    manifest = (
        "kind: List\nitems:\n"
        "- {kind: ConfigMap, metadata: {name: a}}\n"
        "- {kind: Service, metadata: {name: hidden-svc}}\n"
    )
    prompt = operations._apply_prompt_resource(manifest, "default", "")
    assert "ConfigMap/a" in prompt and "Service/hidden-svc" in prompt


def test_apply_prompt_redacts_secret_values():
    manifest = (
        "kind: Secret\nmetadata: {name: creds}\n"
        "stringData: {password: hunter2}\ndata: {token: c2VjcmV0}\n"
    )
    prompt = operations._apply_prompt_resource(manifest, "default", "")
    assert "Secret/creds" in prompt
    assert "hunter2" not in prompt and "c2VjcmV0" not in prompt
    assert "<redacted>" in prompt


def test_apply_prompt_label_is_bounded():
    manifest = "kind: ConfigMap\nmetadata: {name: [" + ", ".join(
        "'x'" for _ in range(10000)
    ) + "]}\n"
    prompt = operations._apply_prompt_resource(manifest, "default", "")
    assert len(prompt.split("\n")[0]) < 200
