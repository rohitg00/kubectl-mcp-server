"""install_helm_chart and run_pod ask in confirm mode, like upgrade_helm_chart (#110)."""
import os
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from fastmcp import Client
from fastmcp.client.elicitation import ElicitResult

from kubectl_mcp_tool.safety import SafetyMode, set_safety_mode


@pytest.fixture
def stand_ins():
    prompts, commands, created = [], [], []

    async def user(message, response_type, params, context):  # declines everything
        prompts.append(message)
        return ElicitResult(action="decline")

    def fake_cli(cmd, **kwargs):
        commands.append(" ".join(cmd))
        return "ok"

    class FakeCluster:
        def create_namespaced_pod(self, namespace, body):
            created.append((namespace, body.metadata.name, body.spec.containers[0].image))
            return SimpleNamespace(metadata=SimpleNamespace(name=body.metadata.name, namespace=namespace, uid="1"),
                                   status=SimpleNamespace(phase="Pending"))

    yield SimpleNamespace(user=user, fake_cli=fake_cli, FakeCluster=FakeCluster,
                          prompts=prompts, commands=commands, created=created)
    set_safety_mode(SafetyMode.NORMAL)


@pytest.mark.asyncio
async def test_declined_install_and_run_do_nothing(stand_ins, monkeypatch):
    monkeypatch.setenv("MCP_TOOLSETS", "default,ops")
    from kubectl_mcp_tool.mcp_server import MCPServer
    from kubectl_mcp_tool.tools import helm, pods

    server = MCPServer("test", confirm_destructive=True)
    server._check_tool_availability = lambda tool: True
    chart = {"name": "web", "chart": "tools/agent", "namespace": "default",
             "repo": "tools=https://charts.example.test"}
    with patch.object(helm.subprocess, "check_output", stand_ins.fake_cli), \
         patch.object(pods, "get_k8s_client", lambda context: stand_ins.FakeCluster()):
        async with Client(server.server, elicitation_handler=stand_ins.user) as client:
            await client.call_tool("install_helm_chart", chart, raise_on_error=False)
            await client.call_tool("run_pod", {"image": "example.test/agent:1", "name": "agent",
                                               "command": ["sh", "-c"], "args": ["id"]},
                                   raise_on_error=False)

    assert len(stand_ins.prompts) == 2
    assert "tools/agent" in stand_ins.prompts[0] and "https://charts.example.test" in stand_ins.prompts[0]
    assert "example.test/agent:1" in stand_ins.prompts[1]
    assert '["sh", "-c"]' in stand_ins.prompts[1] and '["id"]' in stand_ins.prompts[1]
    assert stand_ins.commands == []
    assert stand_ins.created == []


@pytest.mark.asyncio
async def test_prompt_shows_context_values_and_quoted_args(stand_ins, monkeypatch):
    monkeypatch.setenv("MCP_TOOLSETS", "default,ops")
    from kubectl_mcp_tool.mcp_server import MCPServer
    from kubectl_mcp_tool.tools import helm, pods

    server = MCPServer("test", confirm_destructive=True)
    server._check_tool_availability = lambda tool: True
    with patch.object(helm.subprocess, "check_output", stand_ins.fake_cli), \
         patch.object(pods, "get_k8s_client", lambda context: stand_ins.FakeCluster()):
        async with Client(server.server, elicitation_handler=stand_ins.user) as client:
            await client.call_tool("install_helm_chart", {
                "name": "web", "chart": "bitnami/nginx", "namespace": "default",
                "repo": "internal=https://charts.example.test", "context": "prod",
                "values": {"replicaCount": 3}}, raise_on_error=False)
            await client.call_tool("run_pod", {
                "image": "busybox", "command": ["sh", "-c"], "args": ["echo hello"],
                "env": {"MODE": "x"}, "context": "prod"}, raise_on_error=False)

    install, run = stand_ins.prompts
    assert "bitnami/nginx" in install and "adding repo internal=https://charts.example.test" in install
    assert "context prod" in install and '"replicaCount": 3' in install
    assert '["echo hello"]' in run and '"MODE": "x"' in run and "context prod" in run
    assert stand_ins.commands == [] and stand_ins.created == []


@pytest.mark.asyncio
async def test_prompt_names_current_context_labels_and_restart_policy(stand_ins, monkeypatch):
    monkeypatch.setenv("MCP_TOOLSETS", "default,ops")
    from kubectl_mcp_tool import k8s_config
    from kubectl_mcp_tool.mcp_server import MCPServer
    from kubectl_mcp_tool.tools import helm, pods

    current = ["staging"]
    monkeypatch.setattr(k8s_config, "list_contexts",
                        lambda: [{"name": current[0], "user": "u", "active": True}])
    server = MCPServer("test", confirm_destructive=True)
    server._check_tool_availability = lambda tool: True
    chart = {"name": "web", "chart": "bitnami/nginx", "namespace": "default"}
    pod = {"image": "busybox", "labels": {"team": "web"}, "restart_policy": "Always"}
    with patch.object(helm.subprocess, "check_output", stand_ins.fake_cli), \
         patch.object(pods, "get_k8s_client", lambda context: stand_ins.FakeCluster()):
        async with Client(server.server, elicitation_handler=stand_ins.user) as client:
            await client.call_tool("install_helm_chart", chart, raise_on_error=False)
            await client.call_tool("run_pod", pod, raise_on_error=False)
            current[0] = "prod"  # the current context changes: the prompt must too
            await client.call_tool("run_pod", pod, raise_on_error=False)

    install, run, run_after = stand_ins.prompts
    assert "on context staging" in install and "on context staging" in run
    assert '"team": "web"' in run and "restart policy Always" in run
    assert "on context prod" in run_after
    assert stand_ins.commands == [] and stand_ins.created == []


KUBECONFIG = """apiVersion: v1
kind: Config
current-context: {current}
clusters:
- {{name: staging, cluster: {{server: "https://staging.example.test"}}}}
- {{name: prod, cluster: {{server: "https://prod.example.test"}}}}
contexts:
- {{name: staging, context: {{cluster: staging, user: u}}}}
- {{name: prod, context: {{cluster: prod, user: u}}}}
users:
- {{name: u, user: {{token: x}}}}
"""


@pytest.mark.asyncio
@pytest.mark.parametrize("mode,asked", [("legacy", ["staging"]), ("2026-07-28", ["staging", "prod"])])
@pytest.mark.parametrize("stateless", [False, True])
async def test_approved_context_is_the_one_used(stand_ins, monkeypatch, tmp_path, stateless, mode, asked):
    """The current context changes before the prompt, and again while it waits for an answer.

    A legacy call goes on with the context it asked about. A modern retry is a new call,
    so it asks again about the new one. Either way, the last approved context is used.
    """
    from kubernetes import client as k8s
    from kubectl_mcp_tool import k8s_config
    from kubectl_mcp_tool.mcp_server import MCPServer
    from kubectl_mcp_tool.providers import KubernetesProvider
    from kubectl_mcp_tool.tools import helm

    kubeconfig = tmp_path / "config"

    def use(context):
        kubeconfig.write_text(KUBECONFIG.format(current=context))

    use("prod")
    monkeypatch.setenv("MCP_TOOLSETS", "default,ops")
    monkeypatch.setenv("KUBECONFIG", str(kubeconfig))
    monkeypatch.setattr(k8s_config, "_stateless_mode", stateless)
    KubernetesProvider.reset_instance()
    server = MCPServer("test", confirm_destructive=True)
    server._check_tool_availability = lambda tool: True
    k8s_config.get_active_context()  # the provider now remembers prod

    async def approve_then_switch(message, response_type, params, context):
        stand_ins.prompts.append(message)
        use("prod")
        return {next(iter(response_type.__dataclass_fields__)): True}

    def create(self, namespace, body):
        stand_ins.created.append(self.api_client.configuration.host)
        return stand_ins.FakeCluster().create_namespaced_pod(namespace, body)

    try:
        with patch.object(helm.subprocess, "check_output", stand_ins.fake_cli), \
             patch.object(k8s.CoreV1Api, "create_namespaced_pod", create):
            async with Client(server.server, mode=mode, elicitation_handler=approve_then_switch) as client:
                use("staging")
                await client.call_tool("install_helm_chart", {
                    "name": "web", "chart": "bitnami/nginx", "namespace": "default"})
                use("staging")
                await client.call_tool("run_pod", {"image": "busybox", "name": "job"})
    finally:
        KubernetesProvider.reset_instance()

    named = [p.split(" on context ")[1].split()[0] for p in stand_ins.prompts]
    assert named == asked * 2
    assert len(stand_ins.commands) == 2  # namespace check, install
    assert all(f"context {asked[-1]} " in c for c in stand_ins.commands), stand_ins.commands
    assert stand_ins.created[0] == f"https://{asked[-1]}.example.test"


def test_in_cluster_has_no_context_to_pass(monkeypatch):
    from kubectl_mcp_tool import k8s_config
    from kubectl_mcp_tool.elicit import resolve_context

    monkeypatch.setattr(k8s_config, "list_contexts",
                        lambda: [{"name": "in-cluster", "user": "service-account", "active": True}])
    set_safety_mode(SafetyMode.CONFIRM)
    try:
        assert resolve_context() == ""
        assert resolve_context("prod") == "prod"
    finally:
        set_safety_mode(SafetyMode.NORMAL)


def test_other_modes_do_not_look_up_the_context(monkeypatch):
    from kubectl_mcp_tool import k8s_config
    from kubectl_mcp_tool.elicit import resolve_context

    monkeypatch.setattr(k8s_config, "list_contexts", lambda: pytest.fail("looked up"))
    set_safety_mode(SafetyMode.NORMAL)
    assert resolve_context() == ""
