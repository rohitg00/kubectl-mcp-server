"""Regression tests for #101: SafetyConfig delete limits must be enforced."""

import json
import os
from unittest.mock import MagicMock, patch

import pytest

from kubectl_mcp_tool.safety import (
    SafetyMode,
    check_delete_allowed,
    set_delete_limits,
    set_safety_mode,
)


@pytest.fixture(autouse=True)
def reset_limits():
    set_safety_mode(SafetyMode.NORMAL)
    set_delete_limits(["kube-system", "kube-public"], 10)
    yield
    set_safety_mode(SafetyMode.NORMAL)
    set_delete_limits(["kube-system", "kube-public"], 10)


class FakeServer:
    def __init__(self):
        self.tools = {}

    def tool(self, **kwargs):
        def deco(fn):
            self.tools[fn.__name__] = fn
            return fn

        return deco


def _operations_tools():
    from kubectl_mcp_tool.tools.operations import register_operations_tools

    server = FakeServer()
    register_operations_tools(server, non_destructive=False)
    return server.tools


class TestCheckDeleteAllowed:
    def test_blocked_namespace(self):
        blocked = check_delete_allowed("kube-system")
        assert blocked is not None
        assert blocked["success"] is False
        assert "kube-system" in blocked["error"]

    def test_allowed_namespace(self):
        assert check_delete_allowed("default") is None

    def test_empty_blocklist_allows_system_namespace(self):
        set_delete_limits([], 10)
        assert check_delete_allowed("kube-system") is None

    def test_count_over_limit(self):
        set_delete_limits([], 2)
        assert check_delete_allowed("default", count=3) is not None
        assert check_delete_allowed("default", count=2) is None

    def test_zero_limit_blocks_every_delete(self):
        set_delete_limits([], 0)
        assert check_delete_allowed("default", count=1) is not None


class TestDeleteResourceTool:
    @pytest.mark.asyncio
    async def test_delete_in_blocked_namespace_never_runs_kubectl(self):
        tools = _operations_tools()
        with patch(
            "kubectl_mcp_tool.tools.operations.subprocess.run"
        ) as run:
            result = await tools["delete_resource"](
                "deployment", "coredns", namespace="kube-system"
            )
        assert result["success"] is False
        assert "kube-system" in result["error"]
        run.assert_not_called()

    @pytest.mark.asyncio
    async def test_deleting_blocked_namespace_itself_is_blocked(self):
        tools = _operations_tools()
        with patch(
            "kubectl_mcp_tool.tools.operations.subprocess.run"
        ) as run:
            result = await tools["delete_resource"](
                "namespace", "kube-system", namespace="default"
            )
        assert result["success"] is False
        run.assert_not_called()

    @pytest.mark.asyncio
    async def test_delete_in_allowed_namespace_still_works(self):
        tools = _operations_tools()
        with patch(
            "kubectl_mcp_tool.tools.operations.subprocess.run",
            return_value=MagicMock(returncode=0, stdout="", stderr=""),
        ) as run:
            result = await tools["delete_resource"](
                "deployment", "web", namespace="default"
            )
        assert result["success"] is True
        run.assert_called_once()

    @pytest.mark.asyncio
    async def test_comma_separated_names_count_toward_limit(self):
        set_delete_limits([], 2)
        tools = _operations_tools()
        with patch(
            "kubectl_mcp_tool.tools.operations.subprocess.run"
        ) as run:
            result = await tools["delete_resource"](
                "pod", "a,b,c", namespace="default"
            )
        assert result["success"] is False
        run.assert_not_called()


class TestCleanupPodsLimits:
    @pytest.mark.asyncio
    async def test_cleanup_skips_blocked_and_caps_count(self):
        from kubectl_mcp_tool.tools.pods import register_pod_tools

        set_delete_limits(["kube-system"], 2)
        server = FakeServer()
        register_pod_tools(server, non_destructive=False)
        items = [
            {
                "metadata": {"name": f"p{i}", "namespace": ns},
                "status": {"reason": "Evicted"},
            }
            for i, ns in enumerate(
                ["kube-system", "default", "default", "default"]
            )
        ]
        calls = []

        def fake_run(cmd, **kwargs):
            calls.append(cmd)
            if cmd[1:3] == ["get", "pods"]:
                return MagicMock(
                    returncode=0,
                    stdout=json.dumps({"items": items}),
                    stderr="",
                )
            return MagicMock(returncode=0, stdout="", stderr="")

        with patch(
            "kubectl_mcp_tool.tools.pods.subprocess.run", side_effect=fake_run
        ):
            result = await server.tools["cleanup_pods"]()

        deletes = [c for c in calls if c[1] == "delete"]
        assert result["deleted_count"] == 2
        assert len(deletes) == 2
        assert all("kube-system" not in c for c in deletes)


class TestSafetyConfigValidation:
    def test_negative_max_delete_count_rejected(self):
        from kubectl_mcp_tool.config.schema import SafetyConfig

        with pytest.raises(ValueError, match="max_delete_count"):
            SafetyConfig(max_delete_count=-1)

    def test_non_string_blocked_namespace_rejected(self):
        from kubectl_mcp_tool.config.schema import SafetyConfig

        with pytest.raises(ValueError, match="blocked_namespaces"):
            SafetyConfig(blocked_namespaces=[123])  # type: ignore[list-item]

    def test_env_overrides(self):
        from kubectl_mcp_tool.config.loader import _apply_env_overrides

        env = {
            "MCP_BLOCKED_NAMESPACES": "prod, kube-system",
            "MCP_MAX_DELETE_COUNT": "3",
        }
        with patch.dict(os.environ, env):
            result = _apply_env_overrides({})
        assert result["safety"]["blocked_namespaces"] == ["prod", "kube-system"]
        assert result["safety"]["max_delete_count"] == 3

    def test_env_empty_blocklist_opts_out(self):
        from kubectl_mcp_tool.config.loader import _apply_env_overrides

        with patch.dict(os.environ, {"MCP_BLOCKED_NAMESPACES": ""}):
            result = _apply_env_overrides({})
        assert result["safety"]["blocked_namespaces"] == []


class TestBotReviewFixes:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("ns", ["", None, "  "])
    async def test_explicit_empty_namespace_rejected(self, ns):
        tools = _operations_tools()
        with patch("kubectl_mcp_tool.tools.operations.subprocess.run") as run:
            result = await tools["delete_resource"]("deployment", "web", namespace=ns)
        assert result["success"] is False
        run.assert_not_called()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "rtype,name",
        [("deployment,namespace", "web,kube-system"),
         ("namespace/kube-system", "x"),
         ("deployment", "namespace/kube-system")],
    )
    async def test_mixed_or_qualified_cannot_bypass(self, rtype, name):
        tools = _operations_tools()
        with patch("kubectl_mcp_tool.tools.operations.subprocess.run") as run:
            result = await tools["delete_resource"](rtype, name, namespace="default")
        assert result["success"] is False
        run.assert_not_called()

    @pytest.mark.asyncio
    async def test_recheck_after_confirmation(self):
        async def tighten(*a, **k):
            set_delete_limits(["default"], 10)
            return None
        with patch("kubectl_mcp_tool.elicit.confirm_destructive", side_effect=tighten), patch(
            "kubectl_mcp_tool.tools.operations.subprocess.run"
        ) as run:
            result = await _operations_tools()["delete_resource"]("deployment", "web", namespace="default")
        assert result["success"] is False
        run.assert_not_called()

    def test_reload_keeps_custom_config(self, tmp_path):
        from kubectl_mcp_tool.config import loader
        cfg = tmp_path / "c.toml"
        cfg.write_text('[safety]\nblocked_namespaces = ["prod"]\nmax_delete_count = 3\n')
        loader.load_config(cfg, skip_env=True)
        reloaded = loader.reload_config()
        assert reloaded.safety.blocked_namespaces == ["prod"]
        assert reloaded.safety.max_delete_count == 3

    @pytest.mark.asyncio
    async def test_cleanup_failure_not_counted(self):
        from kubectl_mcp_tool.tools.pods import register_pod_tools
        set_delete_limits([], 1)
        server = FakeServer(); register_pod_tools(server, non_destructive=False)
        items = [{"metadata": {"name": f"p{i}", "namespace": "default"}, "status": {"reason": "Evicted"}} for i in range(2)]
        outcomes = iter([1, 0])
        def fake_run(cmd, **kwargs):
            if cmd[1:3] == ["get", "pods"]:
                return MagicMock(returncode=0, stdout=json.dumps({"items": items}), stderr="")
            return MagicMock(returncode=next(outcomes), stdout="", stderr="boom")
        with patch("kubectl_mcp_tool.tools.pods.subprocess.run", side_effect=fake_run):
            result = await server.tools["cleanup_pods"]()
        assert result["deleted_count"] == 1
        assert result["deleted_pods"] == ["default/p1"]
        assert result["failed_count"] == 1
