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
    monkeypatch.setattr(k8s_config, "get_active_context", lambda: current[0])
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
