"""install_helm_chart and run_pod ask in confirm mode, like upgrade_helm_chart (#110)."""
import os
import subprocess
from types import SimpleNamespace
from unittest.mock import patch

import pytest
import yaml
from fastmcp import Client
from fastmcp.client.elicitation import ElicitResult

from kubectl_mcp_tool.safety import SafetyMode, set_safety_mode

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


@pytest.fixture
def stand_ins(monkeypatch, tmp_path):
    from kubectl_mcp_tool.providers import KubernetesProvider

    for name in ("MCP_K8S_KUBECONFIG", "MCP_K8S_PROVIDER", "MCP_K8S_CONTEXT", "HELM_KUBECONTEXT",
                 "KUBERNETES_SERVICE_HOST"):
        monkeypatch.delenv(name, raising=False)
    (tmp_path / "config").write_text(KUBECONFIG.format(current="staging"))
    monkeypatch.setenv("KUBECONFIG", str(tmp_path / "config"))
    monkeypatch.setenv("MCP_TOOLSETS", "default,ops")
    KubernetesProvider.reset_instance()
    prompts, commands, created = [], [], []

    async def user(message, response_type, params, context):  # declines everything
        prompts.append(message)
        return ElicitResult(action="decline")

    def fake_cli(cmd, **kwargs):
        if cmd == ["kubectl", "config", "current-context"]:
            try:
                with open(os.environ["KUBECONFIG"]) as f:
                    return yaml.safe_load(f)["current-context"] + "\n"
            except (OSError, KeyError):
                raise subprocess.CalledProcessError(1, cmd, stderr="error: current-context is not set")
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
    KubernetesProvider.reset_instance()


@pytest.mark.asyncio
async def test_declined_install_and_run_do_nothing(stand_ins):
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
async def test_prompt_shows_context_values_and_quoted_args(stand_ins):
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
async def test_prompt_names_current_context_labels_and_restart_policy(stand_ins, tmp_path):
    from kubectl_mcp_tool.mcp_server import MCPServer
    from kubectl_mcp_tool.tools import helm, pods

    server = MCPServer("test", confirm_destructive=True)
    server._check_tool_availability = lambda tool: True
    chart = {"name": "web", "chart": "bitnami/nginx", "namespace": "default"}
    pod = {"image": "busybox", "labels": {"team": "web"}, "restart_policy": "Always"}
    with patch.object(helm.subprocess, "check_output", stand_ins.fake_cli), \
         patch.object(pods, "get_k8s_client", lambda context: stand_ins.FakeCluster()):
        async with Client(server.server, elicitation_handler=stand_ins.user) as client:
            await client.call_tool("install_helm_chart", chart, raise_on_error=False)
            await client.call_tool("run_pod", pod, raise_on_error=False)
            # the current context changes: the prompt must too
            (tmp_path / "config").write_text(KUBECONFIG.format(current="prod"))
            await client.call_tool("run_pod", pod, raise_on_error=False)

    install, run, run_after = stand_ins.prompts
    assert "on context staging" in install and "on context staging" in run
    assert '"team": "web"' in run and "restart policy Always" in run
    assert "on context prod" in run_after
    assert stand_ins.commands == [] and stand_ins.created == []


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
    from kubectl_mcp_tool.tools import helm

    kubeconfig = tmp_path / "config"

    def use(context):
        kubeconfig.write_text(KUBECONFIG.format(current=context))

    use("prod")
    monkeypatch.setattr(k8s_config, "_stateless_mode", stateless)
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

    with patch.object(helm.subprocess, "check_output", stand_ins.fake_cli), \
         patch.object(k8s.CoreV1Api, "create_namespaced_pod", create):
        async with Client(server.server, mode=mode, elicitation_handler=approve_then_switch) as client:
            use("staging")
            await client.call_tool("install_helm_chart", {
                "name": "web", "chart": "bitnami/nginx", "namespace": "default"})
            use("staging")
            await client.call_tool("run_pod", {"image": "busybox", "name": "job"})

    named = [p.split(" on context ")[1].split()[0] for p in stand_ins.prompts]
    assert named == asked * 2
    assert len(stand_ins.commands) == 2  # namespace check, install
    assert all(f"context {asked[-1]} " in c for c in stand_ins.commands), stand_ins.commands
    assert stand_ins.created[0] == f"https://{asked[-1]}.example.test"


async def call_both(stand_ins, confirm=True, **pod_args):
    """Install a chart and run a pod, with no context unless pod_args has one; return the results."""
    from kubernetes import client as k8s
    from kubectl_mcp_tool.mcp_server import MCPServer
    from kubectl_mcp_tool.tools import helm

    server = MCPServer("test", confirm_destructive=confirm)
    server._check_tool_availability = lambda tool: True

    async def approve(message, response_type, params, context):
        stand_ins.prompts.append(message)
        return {next(iter(response_type.__dataclass_fields__)): True}

    def create(self, namespace, body):
        stand_ins.created.append(self.api_client.configuration.host)
        return stand_ins.FakeCluster().create_namespaced_pod(namespace, body)

    with patch.object(helm.subprocess, "check_output", stand_ins.fake_cli), \
         patch.object(k8s.CoreV1Api, "create_namespaced_pod", create):
        async with Client(server.server, mode="legacy", elicitation_handler=approve) as client:
            install = await client.call_tool("install_helm_chart", {
                "name": "web", "chart": "bitnami/nginx", "namespace": "default"})
            run = await client.call_tool("run_pod", {"image": "busybox", "name": "job", **pod_args})
    return install.structured_content, run.structured_content


ONE_CONTEXT = """apiVersion: v1
kind: Config
current-context: {name}
clusters: [{{name: c, cluster: {{server: "https://{name}.example.test"}}}}]
contexts: [{{name: {name}, context: {{cluster: c, user: u}}}}]
users: [{{name: u, user: {{token: x}}}}]
"""


@pytest.mark.asyncio
@pytest.mark.parametrize("stateless,pod_context", [(False, "staging"), (True, "prod")])
async def test_each_tool_asks_about_the_config_it_uses(stand_ins, monkeypatch, tmp_path, stateless, pod_context):
    """The provider has its own kubeconfig. helm, and pods in stateless mode, read KUBECONFIG."""
    from kubectl_mcp_tool import k8s_config

    for name in ("staging", "prod"):
        (tmp_path / name).write_text(ONE_CONTEXT.format(name=name))
    monkeypatch.setenv("MCP_K8S_KUBECONFIG", str(tmp_path / "staging"))
    monkeypatch.setenv("KUBECONFIG", str(tmp_path / "prod"))
    monkeypatch.setattr(k8s_config, "_stateless_mode", stateless)
    install, run = await call_both(stand_ins)

    assert install["success"] and run["success"], (install, run)
    assert "on context prod" in stand_ins.prompts[0]
    assert all("context prod " in c for c in stand_ins.commands), stand_ins.commands
    assert f"on context {pod_context}" in stand_ins.prompts[1]
    assert stand_ins.created[0] == f"https://{pod_context}.example.test"


@pytest.mark.asyncio
@pytest.mark.parametrize("env,helm_context", [
    ({"MCP_K8S_PROVIDER": "single", "MCP_K8S_CONTEXT": "prod"}, "staging"),
    ({"HELM_KUBECONTEXT": "prod"}, "prod"),
])
async def test_confirm_mode_keeps_the_default_helm_context(stand_ins, monkeypatch, env, helm_context):
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    install, _ = await call_both(stand_ins)

    assert install["success"], install
    assert f"on context {helm_context}" in stand_ins.prompts[0]
    assert all(f"context {helm_context} " in c for c in stand_ins.commands), stand_ins.commands


@pytest.mark.asyncio
@pytest.mark.parametrize("stateless", [False, True])
@pytest.mark.parametrize("kubeconfig", [None, "apiVersion: v1\nkind: Config\n"])
async def test_unknown_cluster_is_refused_without_asking(stand_ins, monkeypatch, tmp_path, stateless, kubeconfig):
    from kubectl_mcp_tool import k8s_config

    (tmp_path / "config").unlink()
    if kubeconfig:
        (tmp_path / "config").write_text(kubeconfig)
    monkeypatch.setattr(k8s_config, "_stateless_mode", stateless)
    for result in await call_both(stand_ins):
        assert result["success"] is False and "Can't tell which cluster" in result["error"]
    assert stand_ins.prompts == [] and stand_ins.commands == [] and stand_ins.created == []


@pytest.mark.asyncio
@pytest.mark.parametrize("stateless", [False, True])
async def test_in_cluster_asks_and_passes_no_context(stand_ins, monkeypatch, tmp_path, stateless):
    from kubernetes import config
    from kubectl_mcp_tool import k8s_config

    def load_incluster_config(client_configuration=None, **kwargs):
        if client_configuration is not None:
            client_configuration.host = "https://in-cluster.example.test"

    (tmp_path / "config").unlink()
    monkeypatch.setattr(config, "load_incluster_config", load_incluster_config)
    monkeypatch.setattr(k8s_config, "_stateless_mode", stateless)
    install, run = await call_both(stand_ins)

    assert install["success"] and run["success"], (install, run)
    assert len(stand_ins.prompts) == 2 and not any("on context" in p for p in stand_ins.prompts)
    assert len(stand_ins.commands) == 2 and not any("context" in c for c in stand_ins.commands)
    assert run["commands"]["delete"] == "kubectl delete pod job -n default"


@pytest.mark.asyncio
async def test_returned_commands_name_the_context(stand_ins, monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("KUBECONFIG")
    (tmp_path / ".kube").mkdir()
    (tmp_path / "config").rename(tmp_path / ".kube" / "config")
    _, run = await call_both(stand_ins, context="staging")
    assert run["commands"] == {
        "logs": "kubectl --context staging logs job -n default",
        "exec": "kubectl --context staging exec -it job -n default -- /bin/sh",
        "delete": "kubectl --context staging delete pod job -n default",
    }


def test_other_modes_do_not_look_up_the_context():
    from kubectl_mcp_tool.elicit import resolve_context

    set_safety_mode(SafetyMode.NORMAL)
    assert resolve_context("", lambda context: pytest.fail("looked up")) == ""


@pytest.mark.asyncio
@pytest.mark.parametrize("stateless", [False, True])
async def test_in_cluster_prompt_does_not_name_a_context_that_is_ignored(stand_ins, monkeypatch, tmp_path, stateless):
    from kubernetes import config
    from kubectl_mcp_tool import k8s_config

    (tmp_path / "config").unlink()
    monkeypatch.setattr(config, "load_incluster_config", lambda *args, **kwargs: None)
    monkeypatch.setattr(k8s_config, "_stateless_mode", stateless)
    _, run = await call_both(stand_ins, context="prod")

    assert run["success"], run
    prompt = stand_ins.prompts[1]
    assert "on context prod" not in prompt
    assert "on the cluster this server runs in (context prod is not used)" in prompt
    assert run["context"] == "current"
    assert run["commands"]["delete"] == "kubectl delete pod job -n default"


@pytest.mark.asyncio
@pytest.mark.parametrize("confirm", [True, False])
@pytest.mark.parametrize("variable,stateless", [
    ("MCP_K8S_KUBECONFIG", False), ("KUBECONFIG", False), ("KUBECONFIG", True)])
async def test_returned_commands_name_the_kubeconfig(stand_ins, monkeypatch, tmp_path, variable, stateless, confirm):
    from kubectl_mcp_tool import k8s_config

    monkeypatch.setattr(k8s_config, "_stateless_mode", stateless)
    ops = tmp_path / "ops config"
    ops.write_text(KUBECONFIG.format(current="prod"))
    monkeypatch.setenv(variable, str(ops))
    _, run = await call_both(stand_ins, confirm=confirm, context="staging")

    kubectl = f"kubectl --kubeconfig '{ops}' --context staging"
    assert run["commands"] == {
        "logs": f"{kubectl} logs job -n default",
        "exec": f"{kubectl} exec -it job -n default -- /bin/sh",
        "delete": f"{kubectl} delete pod job -n default",
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("confirm", [True, False])
async def test_returned_commands_name_the_pinned_context(stand_ins, monkeypatch, tmp_path, confirm):
    monkeypatch.setenv("MCP_K8S_PROVIDER", "single")
    monkeypatch.setenv("MCP_K8S_CONTEXT", "prod")  # the file's current context is staging
    _, run = await call_both(stand_ins, confirm=confirm)

    assert stand_ins.created[0] == "https://prod.example.test"
    assert run["commands"]["delete"] == (
        f"kubectl --kubeconfig {tmp_path / 'config'} --context prod delete pod job -n default")


@pytest.mark.asyncio
async def test_returned_commands_name_the_context_the_pod_was_created_on(stand_ins, monkeypatch, tmp_path):
    from kubectl_mcp_tool.providers import get_provider

    get_provider()  # reads staging as the current context and keeps using it
    (tmp_path / "config").write_text(KUBECONFIG.format(current="prod"))
    _, run = await call_both(stand_ins, confirm=False)
    assert "--context staging delete" in run["commands"]["delete"]


@pytest.mark.asyncio
@pytest.mark.parametrize("confirm", [True, False])
async def test_returned_commands_name_the_default_kubeconfig_when_kubectl_uses_another(
        stand_ins, monkeypatch, tmp_path, confirm):
    monkeypatch.setenv("HOME", str(tmp_path))
    default = tmp_path / ".kube" / "config"
    default.parent.mkdir()
    default.write_text(KUBECONFIG.format(current="staging"))
    monkeypatch.setenv("MCP_K8S_KUBECONFIG", str(default))  # KUBECONFIG still names another file
    _, run = await call_both(stand_ins, confirm=confirm, context="staging")
    assert run["commands"]["delete"] == (
        f"kubectl --kubeconfig {default} --context staging delete pod job -n default")
