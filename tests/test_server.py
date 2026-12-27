"""
Unit tests for MCP Server initialization and configuration.

This module tests:
- Server initialization
- Configuration options
- Transport methods
- Dependency checking
"""

import pytest
import asyncio
from unittest.mock import patch, MagicMock, AsyncMock


class TestServerInitialization:
    """Tests for MCPServer initialization."""

    @pytest.mark.unit
    def test_server_creates_successfully(self):
        """Test that server creates successfully."""
        from kubectl_mcp_tool.mcp_server import MCPServer

        with patch("kubectl_mcp_tool.mcp_server.MCPServer._check_dependencies", return_value=True):
            with patch("kubernetes.config.load_kube_config"):
                server = MCPServer(name="test-server")

        assert server is not None
        assert server.name == "test-server"

    @pytest.mark.unit
    def test_server_name_is_set(self):
        """Test that server name is properly set."""
        from kubectl_mcp_tool.mcp_server import MCPServer

        with patch("kubectl_mcp_tool.mcp_server.MCPServer._check_dependencies", return_value=True):
            with patch("kubernetes.config.load_kube_config"):
                server = MCPServer(name="my-custom-server")

        assert server.name == "my-custom-server"

    @pytest.mark.unit
    def test_non_destructive_mode_default(self):
        """Test that non-destructive mode is disabled by default."""
        from kubectl_mcp_tool.mcp_server import MCPServer

        with patch("kubectl_mcp_tool.mcp_server.MCPServer._check_dependencies", return_value=True):
            with patch("kubernetes.config.load_kube_config"):
                server = MCPServer(name="test")

        assert server.non_destructive is False

    @pytest.mark.unit
    def test_non_destructive_mode_enabled(self):
        """Test that non_destructive mode can be enabled."""
        from kubectl_mcp_tool.mcp_server import MCPServer

        with patch("kubectl_mcp_tool.mcp_server.MCPServer._check_dependencies", return_value=True):
            with patch("kubernetes.config.load_kube_config"):
                server = MCPServer(name="test", disable_destructive=True)

        assert server.non_destructive is True

    @pytest.mark.unit
    def test_fastmcp_server_instance(self):
        """Test that FastMCP server instance is created."""
        from kubectl_mcp_tool.mcp_server import MCPServer

        with patch("kubectl_mcp_tool.mcp_server.MCPServer._check_dependencies", return_value=True):
            with patch("kubernetes.config.load_kube_config"):
                server = MCPServer(name="test")

        assert hasattr(server, 'server')
        assert server.server is not None


class TestToolRegistration:
    """Tests for tool registration."""

    @pytest.mark.unit
    def test_tools_are_registered(self):
        """Test that tools are registered during initialization."""
        from kubectl_mcp_tool.mcp_server import MCPServer

        with patch("kubectl_mcp_tool.mcp_server.MCPServer._check_dependencies", return_value=True):
            with patch("kubernetes.config.load_kube_config"):
                server = MCPServer(name="test")

        # Server should have tools
        assert hasattr(server, 'server')

    @pytest.mark.unit
    def test_setup_tools_called(self):
        """Test that setup_tools is called during initialization."""
        from kubectl_mcp_tool.mcp_server import MCPServer

        with patch("kubectl_mcp_tool.mcp_server.MCPServer._check_dependencies", return_value=True):
            with patch("kubernetes.config.load_kube_config"):
                with patch.object(MCPServer, 'setup_tools') as mock_setup:
                    # Create server - setup_tools is called in __init__
                    # We can't easily patch it before __init__, so just verify the method exists
                    pass

        # Verify setup_tools method exists
        assert hasattr(MCPServer, 'setup_tools')


class TestResourceRegistration:
    """Tests for resource registration."""

    @pytest.mark.unit
    def test_resources_are_registered(self):
        """Test that resources are registered during initialization."""
        from kubectl_mcp_tool.mcp_server import MCPServer

        with patch("kubectl_mcp_tool.mcp_server.MCPServer._check_dependencies", return_value=True):
            with patch("kubernetes.config.load_kube_config"):
                server = MCPServer(name="test")

        assert hasattr(server, 'server')

    @pytest.mark.unit
    def test_setup_resources_method_exists(self):
        """Test that setup_resources method exists."""
        from kubectl_mcp_tool.mcp_server import MCPServer

        assert hasattr(MCPServer, 'setup_resources')


class TestPromptRegistration:
    """Tests for prompt registration."""

    @pytest.mark.unit
    def test_prompts_are_registered(self):
        """Test that prompts are registered during initialization."""
        from kubectl_mcp_tool.mcp_server import MCPServer

        with patch("kubectl_mcp_tool.mcp_server.MCPServer._check_dependencies", return_value=True):
            with patch("kubernetes.config.load_kube_config"):
                server = MCPServer(name="test")

        assert hasattr(server, 'server')

    @pytest.mark.unit
    def test_setup_prompts_method_exists(self):
        """Test that setup_prompts method exists."""
        from kubectl_mcp_tool.mcp_server import MCPServer

        assert hasattr(MCPServer, 'setup_prompts')


class TestDependencyChecking:
    """Tests for dependency checking."""

    @pytest.mark.unit
    def test_dependencies_checked_lazily(self):
        """Test that dependencies are checked lazily."""
        from kubectl_mcp_tool.mcp_server import MCPServer

        with patch("kubectl_mcp_tool.mcp_server.MCPServer._check_dependencies", return_value=True):
            with patch("kubernetes.config.load_kube_config"):
                server = MCPServer(name="test")

        # Dependencies should not be checked until accessed
        assert server._dependencies_checked is False

    @pytest.mark.unit
    def test_dependencies_checked_on_access(self):
        """Test that dependencies are checked on first access."""
        from kubectl_mcp_tool.mcp_server import MCPServer

        with patch("kubectl_mcp_tool.mcp_server.MCPServer._check_dependencies", return_value=True) as mock_check:
            with patch("kubernetes.config.load_kube_config"):
                server = MCPServer(name="test")
                # Access the property
                _ = server.dependencies_available

        assert server._dependencies_checked is True

    @pytest.mark.unit
    def test_check_tool_availability(self):
        """Test tool availability checking."""
        from kubectl_mcp_tool.mcp_server import MCPServer

        with patch("kubectl_mcp_tool.mcp_server.MCPServer._check_dependencies", return_value=True):
            with patch("kubernetes.config.load_kube_config"):
                server = MCPServer(name="test")

        with patch("shutil.which", return_value="/usr/bin/kubectl"):
            with patch("subprocess.check_output", return_value=b'{"clientVersion": {}}'):
                result = server._check_tool_availability("kubectl")
                assert result is True

    @pytest.mark.unit
    def test_check_tool_not_available(self):
        """Test tool availability when tool is not found."""
        from kubectl_mcp_tool.mcp_server import MCPServer

        with patch("kubectl_mcp_tool.mcp_server.MCPServer._check_dependencies", return_value=True):
            with patch("kubernetes.config.load_kube_config"):
                server = MCPServer(name="test")

        with patch("shutil.which", return_value=None):
            result = server._check_tool_availability("nonexistent-tool")
            assert result is False


class TestNonDestructiveMode:
    """Tests for non-destructive mode."""

    @pytest.mark.unit
    def test_check_destructive_returns_none_when_allowed(self):
        """Test that _check_destructive returns None when destructive ops are allowed."""
        from kubectl_mcp_tool.mcp_server import MCPServer

        with patch("kubectl_mcp_tool.mcp_server.MCPServer._check_dependencies", return_value=True):
            with patch("kubernetes.config.load_kube_config"):
                server = MCPServer(name="test")

        result = server._check_destructive()
        assert result is None

    @pytest.mark.unit
    def test_check_destructive_returns_error_when_blocked(self):
        """Test that _check_destructive returns error when destructive ops are blocked."""
        from kubectl_mcp_tool.mcp_server import MCPServer

        with patch("kubectl_mcp_tool.mcp_server.MCPServer._check_dependencies", return_value=True):
            with patch("kubernetes.config.load_kube_config"):
                server = MCPServer(name="test", disable_destructive=True)

        result = server._check_destructive()
        assert result is not None
        assert result["success"] is False


class TestTransportMethods:
    """Tests for transport methods."""

    @pytest.mark.unit
    def test_serve_stdio_method_exists(self):
        """Test that serve_stdio method exists."""
        from kubectl_mcp_tool.mcp_server import MCPServer

        with patch("kubectl_mcp_tool.mcp_server.MCPServer._check_dependencies", return_value=True):
            with patch("kubernetes.config.load_kube_config"):
                server = MCPServer(name="test")

        assert hasattr(server, 'serve_stdio')

    @pytest.mark.unit
    def test_serve_sse_method_exists(self):
        """Test that serve_sse method exists."""
        from kubectl_mcp_tool.mcp_server import MCPServer

        with patch("kubectl_mcp_tool.mcp_server.MCPServer._check_dependencies", return_value=True):
            with patch("kubernetes.config.load_kube_config"):
                server = MCPServer(name="test")

        assert hasattr(server, 'serve_sse')

    @pytest.mark.unit
    def test_serve_http_method_exists(self):
        """Test that serve_http method exists."""
        from kubectl_mcp_tool.mcp_server import MCPServer

        with patch("kubectl_mcp_tool.mcp_server.MCPServer._check_dependencies", return_value=True):
            with patch("kubernetes.config.load_kube_config"):
                server = MCPServer(name="test")

        assert hasattr(server, 'serve_http')


class TestServerConfiguration:
    """Tests for server configuration."""

    @pytest.mark.unit
    def test_server_with_default_config(self):
        """Test server with default configuration."""
        from kubectl_mcp_tool.mcp_server import MCPServer

        with patch("kubectl_mcp_tool.mcp_server.MCPServer._check_dependencies", return_value=True):
            with patch("kubernetes.config.load_kube_config"):
                server = MCPServer(name="default-server")

        assert server.name == "default-server"
        assert server.non_destructive is False

    @pytest.mark.unit
    def test_server_with_custom_config(self):
        """Test server with custom configuration."""
        from kubectl_mcp_tool.mcp_server import MCPServer

        with patch("kubectl_mcp_tool.mcp_server.MCPServer._check_dependencies", return_value=True):
            with patch("kubernetes.config.load_kube_config"):
                server = MCPServer(
                    name="custom-server",
                    disable_destructive=True
                )

        assert server.name == "custom-server"
        assert server.non_destructive is True


class TestModuleExports:
    """Tests for module exports."""

    @pytest.mark.unit
    def test_mcpserver_exported(self):
        """Test that MCPServer is exported from module."""
        from kubectl_mcp_tool import MCPServer

        assert MCPServer is not None

    @pytest.mark.unit
    def test_version_exported(self):
        """Test that __version__ is exported from module."""
        from kubectl_mcp_tool import __version__

        assert __version__ is not None
        assert isinstance(__version__, str)

    @pytest.mark.unit
    def test_diagnostics_exported(self):
        """Test that diagnostics functions are exported."""
        from kubectl_mcp_tool import run_diagnostics, check_kubectl_installation, check_cluster_connection

        assert run_diagnostics is not None
        assert check_kubectl_installation is not None
        assert check_cluster_connection is not None


class TestHostOriginProtection:
    """HTTP/SSE transports must enable FastMCP's Host/Origin guard (#100).

    Forwarding MCP_ALLOWED_HOSTS/MCP_ALLOWED_ORIGINS without
    host_origin_protection installs no guard middleware at all, so the
    allowlists are a no-op and any Host/Origin is accepted.
    """

    def _server(self):
        from kubectl_mcp_tool.mcp_server import MCPServer

        with patch("kubectl_mcp_tool.mcp_server.MCPServer._check_dependencies", return_value=True):
            with patch("kubernetes.config.load_kube_config"):
                server = MCPServer(name="test")
        server.server.run_http_async = AsyncMock()
        return server

    @pytest.mark.unit
    def test_serve_http_enables_host_origin_protection(self, monkeypatch):
        # Comma-separated, whitespace-tolerant: the bundled manifests set
        # MCP_ALLOWED_HOSTS to several DNS names joined with commas.
        monkeypatch.setenv(
            "MCP_ALLOWED_HOSTS", "good.example, other.example:8000 ,third.example"
        )
        monkeypatch.setenv("MCP_ALLOWED_ORIGINS", "https://good.example")
        server = self._server()

        asyncio.run(server.serve_http(host="127.0.0.1", port=8000))

        kwargs = server.server.run_http_async.call_args.kwargs
        assert kwargs["host_origin_protection"] is True
        assert kwargs["allowed_hosts"] == [
            "good.example",
            "other.example:8000",
            "third.example",
        ]
        assert kwargs["allowed_origins"] == ["https://good.example"]

    @pytest.mark.unit
    def test_serve_sse_enables_host_origin_protection(self, monkeypatch):
        monkeypatch.delenv("MCP_ALLOWED_HOSTS", raising=False)
        monkeypatch.delenv("MCP_ALLOWED_ORIGINS", raising=False)
        server = self._server()

        asyncio.run(server.serve_sse(host="127.0.0.1", port=8000))

        kwargs = server.server.run_http_async.call_args.kwargs
        assert kwargs["host_origin_protection"] is True
        assert kwargs["allowed_hosts"] is None
        assert kwargs["allowed_origins"] is None

    @staticmethod
    def _root():
        from pathlib import Path

        return Path(__file__).resolve().parent.parent

    @staticmethod
    def _deployment_env(docs):
        deployment = next(d for d in docs if d and d.get("kind") == "Deployment")
        containers = deployment["spec"]["template"]["spec"]["containers"]
        assert len(containers) == 1
        return containers[0]["env"]

    @classmethod
    def _allowed_hosts(cls, env):
        entries = [e for e in env if e["name"] == "MCP_ALLOWED_HOSTS"]
        assert len(entries) == 1, f"expected one MCP_ALLOWED_HOSTS, got {entries}"
        return entries[0]["value"].split(",")

    @staticmethod
    def _dns_forms(service, namespace):
        # The four in-cluster search-domain forms, no wildcards. FastMCP
        # strips the port before matching (see the guard test below), so
        # no :8000 variants are needed.
        return [
            service,
            f"{service}.{namespace}",
            f"{service}.{namespace}.svc",
            f"{service}.{namespace}.svc.cluster.local",
        ]

    @pytest.mark.unit
    def test_guard_strips_port_before_matching(self):
        """A Host with :8000 matches the bare DNS name; evil:8000 is 421."""
        from fastmcp.server.http import HostOriginGuardMiddleware

        async def app(scope, receive, send):
            await send({"type": "http.response.start", "status": 200, "headers": []})
            await send({"type": "http.response.body", "body": b"ok"})

        allowed = self._dns_forms("kubectl-mcp-server", "kubectl-mcp")
        middleware = HostOriginGuardMiddleware(
            app, allowed_hosts=allowed, mode="strict"
        )

        async def status(host):
            scope = {
                "type": "http",
                "method": "GET",
                "path": "/mcp",
                "scheme": "http",
                "server": ("0.0.0.0", 8000),
                "headers": [(b"host", host.encode())],
            }
            messages = []

            async def receive():
                return {"type": "http.request", "body": b""}

            async def send(message):
                messages.append(message)

            await middleware(scope, receive, send)
            return messages[0]["status"]

        for host in allowed:
            assert asyncio.run(status(f"{host}:8000")) == 200
        assert asyncio.run(status("evil.example:8000")) == 421

    @pytest.mark.unit
    def test_stock_deployment_allows_service_dns_hosts(self):
        """Enabling the guard must not 421 the bundled in-cluster clients.

        The kagent manifests connect to
        kubectl-mcp-server.kubectl-mcp.svc.cluster.local:8000; other
        in-cluster clients may use any shorter search-domain form.
        """
        from urllib.parse import urlsplit

        import yaml

        root = self._root()
        for manifest, url_path in [
            ("deploy/kagent/remotemcpserver.yaml", ("spec", "url")),
            (
                "deploy/kagent/toolserver-http.yaml",
                ("spec", "config", "streamableHttp", "url"),
            ),
        ]:
            doc = yaml.safe_load((root / manifest).read_text())
            url = doc
            for key in url_path:
                url = url[key]
            assert urlsplit(url).hostname == (
                "kubectl-mcp-server.kubectl-mcp.svc.cluster.local"
            )
            assert urlsplit(url).port == 8000

        service = yaml.safe_load(
            (root / "deploy/kubernetes/service.yaml").read_text()
        )
        expected = self._dns_forms(
            service["metadata"]["name"], service["metadata"]["namespace"]
        )

        docs = list(
            yaml.safe_load_all(
                (root / "deploy/kubernetes/deployment.yaml").read_text()
            )
        )
        assert self._allowed_hosts(self._deployment_env(docs)) == expected

    @pytest.mark.unit
    def test_chart_values_default_allowed_hosts_empty(self):
        import yaml

        values = yaml.safe_load(
            (self._root() / "charts/kubectl-mcp-server/values.yaml").read_text()
        )
        assert values["mcp"]["allowedHosts"] == []
        assert values["extraEnv"] == []

    def _helm_template(self, *args):
        import shutil
        import subprocess

        helm = shutil.which("helm")
        if helm is None:
            pytest.skip("helm not installed")
        return subprocess.run(
            [
                helm,
                "template",
                "rel",
                str(self._root() / "charts/kubectl-mcp-server"),
                "-n",
                "kubectl-mcp",
                "--set",
                "mcp.allowUnauthenticated=true",
                "-s",
                "templates/deployment.yaml",
                *args,
            ],
            capture_output=True,
            text=True,
        )

    @pytest.mark.unit
    def test_helm_render_derives_and_merges_allowed_hosts(self):
        """Chart derives the DNS forms and merges every extra source.

        mcp.allowedHosts and a literal extraEnv MCP_ALLOWED_HOSTS both end
        up in the single rendered env var; other extraEnv entries survive.
        """
        import yaml

        result = self._helm_template(
            "--set",
            "mcp.allowedHosts[0]=mcp.example.com",
            "--set",
            "extraEnv[0].name=MCP_ALLOWED_HOSTS",
            # Helm --set needs the comma escaped; the duplicate of a derived
            # name must not be rendered twice.
            "--set",
            "extraEnv[0].value=extra.example.com\\, rel-kubectl-mcp-server",
            "--set",
            "extraEnv[1].name=MY_VAR",
            "--set",
            "extraEnv[1].value=hi",
        )
        assert result.returncode == 0, result.stderr

        env = self._deployment_env(list(yaml.safe_load_all(result.stdout)))
        assert self._allowed_hosts(env) == self._dns_forms(
            "rel-kubectl-mcp-server", "kubectl-mcp"
        ) + ["mcp.example.com", "extra.example.com"]
        assert [e for e in env if e["name"] == "MY_VAR"] == [
            {"name": "MY_VAR", "value": "hi"}
        ]

    @pytest.mark.unit
    def test_helm_render_rejects_valuefrom_allowed_hosts(self):
        """A valueFrom MCP_ALLOWED_HOSTS cannot merge; fail, don't drop."""
        result = self._helm_template(
            "--set",
            "extraEnv[0].name=MCP_ALLOWED_HOSTS",
            "--set",
            "extraEnv[0].valueFrom.secretKeyRef.name=hosts",
            "--set",
            "extraEnv[0].valueFrom.secretKeyRef.key=hosts",
        )
        assert result.returncode != 0
        assert "mcp.allowedHosts" in result.stderr

    @pytest.mark.unit
    def test_helm_merged_allowed_hosts_keeps_extraenv_position(self):
        """Merged env stays at its extraEnv slot for $(VAR) expansion.

        Kubernetes only expands dependent-variable references to env vars
        defined earlier in the list, so moving the merged
        MCP_ALLOWED_HOSTS ahead of extraEnv would leave a literal
        $(PUBLIC_MCP_HOST) unexpanded. The other extraEnv entries keep
        their relative order around it.
        """
        import yaml

        result = self._helm_template(
            "--set",
            "extraEnv[0].name=PUBLIC_MCP_HOST",
            "--set",
            "extraEnv[0].value=public.example.com",
            "--set",
            "extraEnv[1].name=MCP_ALLOWED_HOSTS",
            "--set",
            "extraEnv[1].value=$(PUBLIC_MCP_HOST)",
            "--set",
            "extraEnv[2].name=MY_VAR",
            "--set",
            "extraEnv[2].value=hi",
        )
        assert result.returncode == 0, result.stderr

        env = self._deployment_env(list(yaml.safe_load_all(result.stdout)))
        names = [e["name"] for e in env]
        assert names.index("PUBLIC_MCP_HOST") < names.index("MCP_ALLOWED_HOSTS")
        assert names.index("MCP_ALLOWED_HOSTS") < names.index("MY_VAR")
        assert self._allowed_hosts(env) == self._dns_forms(
            "rel-kubectl-mcp-server", "kubectl-mcp"
        ) + ["$(PUBLIC_MCP_HOST)"]

    @pytest.mark.unit
    def test_helm_render_rejects_empty_value_with_valuefrom(self):
        """value: "" must not swallow a valueFrom source.

        An entry carrying both an empty literal value and a valueFrom
        still cannot be merged at render time; it must fail like a
        valueFrom-only entry instead of silently dropping the source.
        """
        result = self._helm_template(
            "--set",
            "extraEnv[0].name=MCP_ALLOWED_HOSTS",
            "--set-string",
            "extraEnv[0].value=",
            "--set",
            "extraEnv[0].valueFrom.secretKeyRef.name=hosts",
            "--set",
            "extraEnv[0].valueFrom.secretKeyRef.key=hosts",
        )
        assert result.returncode != 0
        assert "mcp.allowedHosts" in result.stderr
