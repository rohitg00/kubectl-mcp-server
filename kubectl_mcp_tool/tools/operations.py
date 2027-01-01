import hashlib
import logging
import subprocess
import shlex
import tempfile
import os
from typing import Any, Dict, List, Optional

import yaml
from mcp.types import ToolAnnotations

from kubectl_mcp_tool.k8s_config import _get_kubectl_context_args
from kubectl_mcp_tool.utils.helpers import secret_masking_enabled

logger = logging.getLogger("mcp-server")

GENERIC_COMMANDS = {
    "get", "describe", "logs", "top", "explain", "api-resources", "api-versions",
    "version", "cluster-info", "events",
}
GENERIC_CONFIG_COMMANDS = {"view", "current-context", "get-contexts", "get-clusters"}
GENERIC_BLOCKED_FLAGS = (
    "--kubeconfig", "--server", "--token", "--as", "--as-group", "--as-uid", "--username",
    "--password", "--client-key", "--client-certificate", "--certificate-authority",
    "--insecure-skip-tls-verify", "--tls-server-name", "--cluster", "--user", "--context",
    "--raw", "--flatten", "--cache-dir", "--log-file", "--profile-output",
)
VALUE_FREE_OUTPUT_FORMATS = {"name", "wide"}


def _is_blocked_flag(token: str) -> bool:
    if token.startswith("-s") and not token.startswith("--"):
        return True
    return any(token == flag or token.startswith(flag + "=") for flag in GENERIC_BLOCKED_FLAGS)


def _output_formats(parts: List[str]) -> List[str]:
    formats = []
    for i, token in enumerate(parts):
        if token in ("-o", "--output"):
            formats.append(parts[i + 1] if i + 1 < len(parts) else "")
        elif token.startswith(("-o=", "--output=")):
            formats.append(token.split("=", 1)[1])
        elif token.startswith("-o") and not token.startswith("--"):
            formats.append(token[2:])
        elif token == "--template" or token.startswith("--template="):
            formats.append("template")
    return formats


def _reads_secret_values(parts: List[str]) -> bool:
    if parts[0] != "get":
        return False
    targets = {
        piece.split("/")[0].split(".")[0].lower()
        for token in parts[1:] if not token.startswith("-")
        for piece in token.split(",")
    }
    if not targets & {"secret", "secrets"}:
        return False
    return any(fmt.split("=")[0] not in VALUE_FREE_OUTPUT_FORMATS for fmt in _output_formats(parts))


def validate_generic_command(parts: List[str]) -> Optional[str]:
    """Return an error message if a kubectl_generic invocation is not a safe read."""
    if not parts:
        return "Empty command"
    verb = parts[0]
    if verb == "config":
        if len(parts) < 2 or parts[1] not in GENERIC_CONFIG_COMMANDS:
            return f"Config subcommand not allowed. Allowed: {', '.join(sorted(GENERIC_CONFIG_COMMANDS))}"
    elif verb == "auth":
        if parts[1:2] != ["can-i"]:
            return "Auth subcommand not allowed. Allowed: can-i"
    elif verb not in GENERIC_COMMANDS:
        return f"Command not allowed. Allowed: {', '.join(sorted(GENERIC_COMMANDS))}, config, auth can-i"
    blocked = next((t for t in parts if _is_blocked_flag(t)), None)
    if blocked:
        return f"Flag not allowed: {blocked.split('=')[0]} (connection, credential and raw-output flags are blocked; use the context argument)"
    if secret_masking_enabled() and _reads_secret_values(parts):
        return "Reading Secret values is blocked while MCP_MASK_SECRETS is enabled; use get_secrets for metadata"
    return None


def _prompt_field(value: Any) -> str:
    """Render a kind/name/namespace for the prompt, bounded in size.

    Only scalars are shown; a container (a malformed manifest can put a
    huge list or dict in metadata.name) is named by type, so building the
    label never stringifies an unbounded value.
    """
    if value is None:
        return "?"
    if isinstance(value, str):
        return value[:100] + ("..." if len(value) > 100 else "")
    if isinstance(value, (int, float, bool)):
        return str(value)
    return f"<{type(value).__name__}>"


def _prompt_objects(docs: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Flatten Kubernetes List wrappers into the objects they contain.

    kubectl applies the items, so the prompt must name them, not just the
    wrapper. Bounded so a manifest with very many items cannot build an
    unbounded prompt; the caller reports how many were left out.
    """
    objects: List[Dict[str, Any]] = []

    def visit(doc: Dict[str, Any]) -> None:
        items = doc.get("items")
        kind = doc.get("kind")
        if isinstance(items, list) and isinstance(kind, str) and kind.endswith("List"):
            for item in items:
                if isinstance(item, dict):
                    visit(item)
        else:
            objects.append(doc)

    for doc in docs:
        visit(doc)
    return objects


def _redact_secrets(doc: Any) -> Any:
    """Copy a parsed manifest with Secret data/stringData values removed."""
    if isinstance(doc, dict):
        if doc.get("kind") == "Secret":
            return {
                key: (
                    {name: "<redacted>" for name in value}
                    if key in ("data", "stringData") and isinstance(value, dict)
                    else _redact_secrets(value)
                )
                for key, value in doc.items()
            }
        return {key: _redact_secrets(value) for key, value in doc.items()}
    if isinstance(doc, list):
        return [_redact_secrets(item) for item in doc]
    return doc


def _apply_prompt_resource(manifest: str, namespace: Optional[str], context: str) -> str:
    """Describe exactly what kubectl_apply would apply, for the confirm prompt.

    The prompt is what the user approves (and, on modern connections, what
    the approval digest is computed from), so it must name the target
    context and the objects in the manifest, not just the namespace: a
    manifest can hold cluster-scoped objects that -n does not limit.
    Long manifests are excerpted, with a sha256 of the full text so two
    manifests that differ past the excerpt still prompt differently.
    Secret values are never shown: the excerpt is rebuilt from the parsed
    manifest with data/stringData redacted when a Secret is present.
    """
    try:
        docs = [d for d in yaml.safe_load_all(manifest) if isinstance(d, dict)]
    except (yaml.YAMLError, ValueError):
        # PyYAML raises ValueError, not YAMLError, for a plain scalar it
        # resolves as a timestamp but cannot construct (2026-02-30), which
        # Kubernetes accepts as a ConfigMap string. Prompt unparsed
        # instead of failing the apply before confirmation.
        docs = []
    objects = _prompt_objects(docs)
    labels = []
    for doc in objects[:50]:
        # A malformed manifest (e.g. metadata as a string or list) must
        # still prompt with the excerpt and digest below, not crash here:
        # treat non-dict metadata as absent.
        metadata = doc.get("metadata")
        if not isinstance(metadata, dict):
            metadata = {}
        label = f"{_prompt_field(doc.get('kind'))}/{_prompt_field(metadata.get('name'))}"
        obj_namespace = metadata.get("namespace")
        if obj_namespace is not None and obj_namespace != "":
            label += f" (namespace {_prompt_field(obj_namespace)})"
        labels.append(label)
    if len(objects) > 50:
        labels.append(f"... and {len(objects) - 50} more")
    target = f"context '{context}'" if context else "the current context"
    if any(doc.get("kind") == "Secret" for doc in objects):
        excerpt = yaml.safe_dump_all(
            [_redact_secrets(doc) for doc in docs], sort_keys=False
        )
    elif not docs and "kind: Secret" in manifest:
        # Unparsed, so the values cannot be redacted reliably; the digest
        # still distinguishes this manifest from any other.
        excerpt = "[excerpt omitted: unparsed manifest may contain Secret values]"
    else:
        excerpt = manifest
    if len(excerpt) > 4000:
        excerpt = excerpt[:4000] + "\n... [truncated]"
    digest = hashlib.sha256(manifest.encode()).hexdigest()[:16]
    return (
        f"{', '.join(labels) or 'unparsed manifest'} on {target} "
        f"(manifest sha256:{digest}):\n{excerpt}"
    )

def register_operations_tools(server: "FastMCP", non_destructive: bool):
    """Register kubectl operations tools (apply, describe, patch, etc.)."""
    from fastmcp import Context
    from kubectl_mcp_tool.elicit import confirm_destructive

    @server.tool(
        annotations=ToolAnnotations(
            title="Kubectl Apply",
            readOnlyHint=False,
            destructiveHint=True,
            idempotentHint=False,
            openWorldHint=True,
        ),
    )
    async def kubectl_apply(manifest: str, namespace: Optional[str] = "default", context: str = "", ctx: Context = None) -> Dict[str, Any]:
        """Apply a YAML manifest to the cluster.

        Args:
            manifest: YAML manifest content to apply
            namespace: Target namespace
            context: Kubernetes context to use (optional, uses current context if not specified)
        """
        blocked = await confirm_destructive(
            ctx, "Apply manifest", _apply_prompt_resource(manifest, namespace, context), namespace
        )
        if blocked:
            return blocked
        temp_path = None
        try:
            with tempfile.NamedTemporaryFile(mode='w', suffix='.yaml', delete=False) as f:
                f.write(manifest)
                temp_path = f.name

            cmd = ["kubectl"] + _get_kubectl_context_args(context) + ["apply", "-f", temp_path, "-n", namespace]
            result = subprocess.run(cmd, capture_output=True, text=True, timeout=30)

            if result.returncode == 0:
                return {"success": True, "context": context or "current", "output": result.stdout.strip()}
            else:
                return {"success": False, "error": result.stderr.strip()}
        except Exception as e:
            logger.error(f"Error applying manifest: {e}")
            return {"success": False, "error": str(e)}
        finally:
            if temp_path:
                try:
                    os.unlink(temp_path)
                except OSError:
                    pass

    @server.tool(
        annotations=ToolAnnotations(
            title="Kubectl Describe",
            readOnlyHint=True,
            destructiveHint=False,
            idempotentHint=True,
            openWorldHint=True,
        ),
    )
    def kubectl_describe(resource_type: str, name: str, namespace: Optional[str] = "default", context: str = "") -> Dict[str, Any]:
        """Describe a Kubernetes resource in detail.

        Args:
            resource_type: Type of resource (e.g., pod, deployment, service)
            name: Name of the resource
            namespace: Target namespace
            context: Kubernetes context to use (optional, uses current context if not specified)
        """
        try:
            cmd = ["kubectl"] + _get_kubectl_context_args(context) + ["describe", resource_type, name, "-n", namespace]
            result = subprocess.run(cmd, capture_output=True, text=True, timeout=30)

            if result.returncode == 0:
                return {"success": True, "context": context or "current", "description": result.stdout}
            else:
                return {"success": False, "error": result.stderr.strip()}
        except Exception as e:
            logger.error(f"Error describing resource: {e}")
            return {"success": False, "error": str(e)}

    @server.tool(
        annotations=ToolAnnotations(
            title="Kubectl Generic",
            readOnlyHint=True,
            destructiveHint=False,
            idempotentHint=True,
            openWorldHint=True,
        ),
    )
    def kubectl_generic(command: str, context: str = "") -> Dict[str, Any]:
        """Execute any kubectl command. Use with caution.

        Args:
            command: kubectl command to execute (without kubectl prefix)
            context: Kubernetes context to use (optional, uses current context if not specified)
        """
        try:
            cmd_parts = shlex.split(command)
            if cmd_parts[:1] == ["kubectl"]:
                cmd_parts = cmd_parts[1:]
            error = validate_generic_command(cmd_parts)
            if error:
                return {"success": False, "error": error}

            full_cmd = ["kubectl"] + _get_kubectl_context_args(context) + cmd_parts
            result = subprocess.run(full_cmd, capture_output=True, text=True, timeout=60)

            return {
                "success": result.returncode == 0,
                "context": context or "current",
                "output": result.stdout,
                "error": result.stderr if result.returncode != 0 else None
            }
        except Exception as e:
            logger.error(f"Error running kubectl command: {e}")
            return {"success": False, "error": str(e)}

    @server.tool(
        annotations=ToolAnnotations(
            title="Kubectl Patch",
            readOnlyHint=False,
            destructiveHint=True,
            idempotentHint=False,
            openWorldHint=True,
        ),
    )
    async def kubectl_patch(resource_type: str, name: str, patch: str, patch_type: str = "strategic", namespace: Optional[str] = "default", context: str = "", ctx: Context = None) -> Dict[str, Any]:
        """Patch a Kubernetes resource.

        Args:
            resource_type: Type of resource to patch
            name: Name of the resource
            patch: JSON patch content
            patch_type: Type of patch (strategic, merge, json)
            namespace: Target namespace
            context: Kubernetes context to use (optional, uses current context if not specified)
        """
        blocked = await confirm_destructive(ctx, "Patch resource", f"{resource_type}/{name}", namespace)
        if blocked:
            return blocked
        try:
            type_flag = {
                "strategic": "strategic",
                "merge": "merge",
                "json": "json"
            }.get(patch_type, "strategic")

            cmd = ["kubectl"] + _get_kubectl_context_args(context) + [
                "patch", resource_type, name,
                "-n", namespace,
                "--type", type_flag,
                "-p", patch
            ]
            result = subprocess.run(cmd, capture_output=True, text=True, timeout=30)

            if result.returncode == 0:
                return {"success": True, "context": context or "current", "output": result.stdout.strip()}
            else:
                return {"success": False, "error": result.stderr.strip()}
        except Exception as e:
            logger.error(f"Error patching resource: {e}")
            return {"success": False, "error": str(e)}

    @server.tool(
        annotations=ToolAnnotations(
            title="Kubectl Rollout",
            readOnlyHint=False,
            destructiveHint=True,
            idempotentHint=False,
            openWorldHint=True,
        ),
    )
    async def kubectl_rollout(action: str, resource_type: str, name: str, namespace: Optional[str] = "default", context: str = "", ctx: Context = None) -> Dict[str, Any]:
        """Manage rollouts (restart, status, history, undo, pause, resume).

        Args:
            action: Rollout action (status, history, restart, undo, pause, resume)
            resource_type: Type of resource (deployment, statefulset, daemonset)
            name: Name of the resource
            namespace: Target namespace
            context: Kubernetes context to use (optional, uses current context if not specified)
        """
        try:
            allowed_actions = ["status", "history", "restart", "undo", "pause", "resume"]
            if action not in allowed_actions:
                return {"success": False, "error": f"Invalid action. Allowed: {', '.join(allowed_actions)}"}

            if action in ["restart", "undo", "pause", "resume"]:
                blocked = await confirm_destructive(ctx, f"Rollout {action}", f"{resource_type}/{name}", namespace)
                if blocked:
                    return blocked

            cmd = ["kubectl"] + _get_kubectl_context_args(context) + ["rollout", action, f"{resource_type}/{name}", "-n", namespace]
            result = subprocess.run(cmd, capture_output=True, text=True, timeout=60)

            if result.returncode == 0:
                return {"success": True, "context": context or "current", "output": result.stdout.strip()}
            else:
                return {"success": False, "error": result.stderr.strip()}
        except Exception as e:
            logger.error(f"Error managing rollout: {e}")
            return {"success": False, "error": str(e)}

    @server.tool(
        annotations=ToolAnnotations(
            title="Kubectl Create",
            readOnlyHint=False,
            destructiveHint=True,
            idempotentHint=False,
            openWorldHint=True,
        ),
    )
    async def kubectl_create(resource_type: str, name: str, namespace: Optional[str] = "default", image: Optional[str] = None, context: str = "", ctx: Context = None) -> Dict[str, Any]:
        """Create a Kubernetes resource.

        Args:
            resource_type: Type of resource to create
            name: Name of the resource
            namespace: Target namespace
            image: Container image (for deployment/pod)
            context: Kubernetes context to use (optional, uses current context if not specified)
        """
        blocked = await confirm_destructive(ctx, "Create resource", f"{resource_type}/{name}", namespace)
        if blocked:
            return blocked
        try:
            cmd = ["kubectl"] + _get_kubectl_context_args(context) + ["create", resource_type, name, "-n", namespace]
            if image and resource_type in ["deployment", "pod"]:
                cmd.extend(["--image", image])
            result = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
            if result.returncode == 0:
                return {"success": True, "context": context or "current", "output": result.stdout.strip()}
            else:
                return {"success": False, "error": result.stderr.strip()}
        except Exception as e:
            logger.error(f"Error creating resource: {e}")
            return {"success": False, "error": str(e)}

    @server.tool(
        annotations=ToolAnnotations(
            title="Delete Resource",
            readOnlyHint=False,
            destructiveHint=True,
            idempotentHint=True,
            openWorldHint=True,
        ),
    )
    async def delete_resource(resource_type: str, name: str, namespace: Optional[str] = "default", context: str = "", ctx: Context = None) -> Dict[str, Any]:
        """Delete a Kubernetes resource.

        Args:
            resource_type: Type of resource to delete
            name: Name of the resource
            namespace: Target namespace
            context: Kubernetes context to use (optional, uses current context if not specified)
        """
        blocked = await confirm_destructive(ctx, "Delete resource", f"{resource_type}/{name}", namespace)
        if blocked:
            return blocked
        try:
            cmd = ["kubectl"] + _get_kubectl_context_args(context) + ["delete", resource_type, name, "-n", namespace]
            result = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
            if result.returncode == 0:
                return {"success": True, "context": context or "current", "message": f"Deleted {resource_type}/{name}"}
            else:
                return {"success": False, "error": result.stderr.strip()}
        except Exception as e:
            logger.error(f"Error deleting resource: {e}")
            return {"success": False, "error": str(e)}

    @server.tool(
        annotations=ToolAnnotations(
            title="Kubectl Copy",
            readOnlyHint=False,
            destructiveHint=True,
            idempotentHint=False,
            openWorldHint=True,
        ),
    )
    async def kubectl_cp(source: str, destination: str, namespace: str = "default", container: Optional[str] = None, context: str = "", ctx: Context = None) -> Dict[str, Any]:
        """Copy files between local filesystem and pods.

        Use pod:path format for pod paths, e.g.:
        - Local to pod: kubectl_cp("/tmp/file.txt", "mypod:/tmp/file.txt")
        - Pod to local: kubectl_cp("mypod:/tmp/file.txt", "/tmp/file.txt")

        Args:
            source: Source path (local path or pod:path)
            destination: Destination path (local path or pod:path)
            namespace: Target namespace
            container: Container name (optional)
            context: Kubernetes context to use (optional, uses current context if not specified)
        """
        blocked = await confirm_destructive(ctx, "Copy files", f"{source} -> {destination}", namespace)
        if blocked:
            return blocked
        try:
            cmd = ["kubectl"] + _get_kubectl_context_args(context) + ["cp", source, destination, "-n", namespace]
            if container:
                cmd.extend(["-c", container])
            result = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
            if result.returncode == 0:
                return {"success": True, "context": context or "current", "message": f"Copied {source} to {destination}"}
            else:
                return {"success": False, "error": result.stderr.strip()}
        except Exception as e:
            logger.error(f"Error copying files: {e}")
            return {"success": False, "error": str(e)}

    @server.tool(
        annotations=ToolAnnotations(
            title="Backup Resource as YAML",
            readOnlyHint=True,
            destructiveHint=False,
            idempotentHint=True,
            openWorldHint=True,
        ),
    )
    def backup_resource(resource_type: str, name: str, namespace: Optional[str] = None, context: str = "") -> Dict[str, Any]:
        """Export a resource as YAML for backup or migration.

        Args:
            resource_type: Type of resource to export
            name: Name of the resource
            namespace: Target namespace (optional)
            context: Kubernetes context to use (optional, uses current context if not specified)
        """
        try:
            cmd = ["kubectl"] + _get_kubectl_context_args(context) + ["get", resource_type, name, "-o", "yaml"]
            if namespace:
                cmd.extend(["-n", namespace])

            result = subprocess.run(cmd, capture_output=True, text=True, timeout=30)

            if result.returncode != 0:
                return {"success": False, "error": result.stderr.strip()}

            return {
                "success": True,
                "context": context or "current",
                "resource": {
                    "type": resource_type,
                    "name": name,
                    "namespace": namespace
                },
                "yaml": result.stdout,
                "hint": "Save this YAML to a file and use 'kubectl apply -f' to restore"
            }
        except Exception as e:
            logger.error(f"Error backing up resource: {e}")
            return {"success": False, "error": str(e)}

    @server.tool(
        annotations=ToolAnnotations(
            title="Label Resource",
            readOnlyHint=False,
            destructiveHint=True,
            idempotentHint=False,
            openWorldHint=True,
        ),
    )
    async def label_resource(
        resource_type: str,
        name: str,
        labels: Dict[str, str],
        namespace: Optional[str] = None,
        overwrite: bool = False,
        context: str = "",
        ctx: Context = None
    ) -> Dict[str, Any]:
        """Add or update labels on a resource.

        Args:
            resource_type: Type of resource to label
            name: Name of the resource
            labels: Labels to apply (use None value to remove a label)
            namespace: Target namespace (optional)
            overwrite: Overwrite existing labels
            context: Kubernetes context to use (optional, uses current context if not specified)
        """
        blocked = await confirm_destructive(ctx, "Label resource", f"{resource_type}/{name}", namespace or "default")
        if blocked:
            return blocked
        try:
            cmd = ["kubectl"] + _get_kubectl_context_args(context) + ["label", resource_type, name]
            if namespace:
                cmd.extend(["-n", namespace])

            for key, value in labels.items():
                if value is None:
                    cmd.append(f"{key}-")  # Remove label
                else:
                    cmd.append(f"{key}={value}")

            if overwrite:
                cmd.append("--overwrite")

            result = subprocess.run(cmd, capture_output=True, text=True, timeout=30)

            if result.returncode != 0:
                return {"success": False, "error": result.stderr.strip()}

            return {
                "success": True,
                "context": context or "current",
                "message": result.stdout.strip(),
                "resource": {"type": resource_type, "name": name, "namespace": namespace},
                "appliedLabels": labels
            }
        except Exception as e:
            logger.error(f"Error labeling resource: {e}")
            return {"success": False, "error": str(e)}

    @server.tool(
        annotations=ToolAnnotations(
            title="Annotate Resource",
            readOnlyHint=False,
            destructiveHint=True,
            idempotentHint=False,
            openWorldHint=True,
        ),
    )
    async def annotate_resource(
        resource_type: str,
        name: str,
        annotations: Dict[str, str],
        namespace: Optional[str] = None,
        overwrite: bool = False,
        context: str = "",
        ctx: Context = None
    ) -> Dict[str, Any]:
        """Add or update annotations on a resource.

        Args:
            resource_type: Type of resource to annotate
            name: Name of the resource
            annotations: Annotations to apply (use None value to remove)
            namespace: Target namespace (optional)
            overwrite: Overwrite existing annotations
            context: Kubernetes context to use (optional, uses current context if not specified)
        """
        blocked = await confirm_destructive(ctx, "Annotate resource", f"{resource_type}/{name}", namespace or "default")
        if blocked:
            return blocked
        try:
            cmd = ["kubectl"] + _get_kubectl_context_args(context) + ["annotate", resource_type, name]
            if namespace:
                cmd.extend(["-n", namespace])

            for key, value in annotations.items():
                if value is None:
                    cmd.append(f"{key}-")  # Remove annotation
                else:
                    cmd.append(f"{key}={value}")

            if overwrite:
                cmd.append("--overwrite")

            result = subprocess.run(cmd, capture_output=True, text=True, timeout=30)

            if result.returncode != 0:
                return {"success": False, "error": result.stderr.strip()}

            return {
                "success": True,
                "context": context or "current",
                "message": result.stdout.strip(),
                "resource": {"type": resource_type, "name": name, "namespace": namespace},
                "appliedAnnotations": annotations
            }
        except Exception as e:
            logger.error(f"Error annotating resource: {e}")
            return {"success": False, "error": str(e)}

    @server.tool(
        annotations=ToolAnnotations(
            title="Taint Node",
            readOnlyHint=False,
            destructiveHint=True,
            idempotentHint=False,
            openWorldHint=True,
        ),
    )
    async def taint_node(
        node_name: str,
        key: str,
        value: Optional[str] = None,
        effect: str = "NoSchedule",
        remove: bool = False,
        context: str = "",
        ctx: Context = None
    ) -> Dict[str, Any]:
        """Add or remove taints on a node.

        Args:
            node_name: Name of the node
            key: Taint key
            value: Taint value (optional)
            effect: Taint effect (NoSchedule, PreferNoSchedule, NoExecute)
            remove: Remove the taint instead of adding
            context: Kubernetes context to use (optional, uses current context if not specified)
        """
        blocked = await confirm_destructive(ctx, "Taint node", node_name)
        if blocked:
            return blocked
        try:
            if effect not in ["NoSchedule", "PreferNoSchedule", "NoExecute"]:
                return {"success": False, "error": f"Invalid effect: {effect}. Must be NoSchedule, PreferNoSchedule, or NoExecute"}

            cmd = ["kubectl"] + _get_kubectl_context_args(context) + ["taint", "nodes", node_name]

            if remove:
                taint_str = f"{key}:{effect}-"
            else:
                if value:
                    taint_str = f"{key}={value}:{effect}"
                else:
                    taint_str = f"{key}:{effect}"

            cmd.append(taint_str)

            result = subprocess.run(cmd, capture_output=True, text=True, timeout=30)

            if result.returncode != 0:
                return {"success": False, "error": result.stderr.strip()}

            return {
                "success": True,
                "context": context or "current",
                "message": result.stdout.strip(),
                "node": node_name,
                "action": "removed" if remove else "added",
                "taint": {"key": key, "value": value, "effect": effect}
            }
        except Exception as e:
            logger.error(f"Error tainting node: {e}")
            return {"success": False, "error": str(e)}

    @server.tool(
        annotations=ToolAnnotations(
            title="Wait for Condition",
            readOnlyHint=True,
            destructiveHint=False,
            idempotentHint=True,
            openWorldHint=True,
        ),
    )
    def wait_for_condition(
        resource_type: str,
        name: str,
        condition: str,
        namespace: Optional[str] = None,
        timeout: int = 60,
        context: str = ""
    ) -> Dict[str, Any]:
        """Wait for a resource to reach a specific condition.

        Args:
            resource_type: Type of resource to wait for
            name: Name of the resource
            condition: Condition to wait for (e.g., condition=Ready, delete)
            namespace: Target namespace (optional)
            timeout: Timeout in seconds
            context: Kubernetes context to use (optional, uses current context if not specified)
        """
        try:
            cmd = ["kubectl"] + _get_kubectl_context_args(context) + ["wait", f"{resource_type}/{name}", f"--for={condition}", f"--timeout={timeout}s"]
            if namespace:
                cmd.extend(["-n", namespace])

            result = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout + 10)

            if result.returncode != 0:
                return {
                    "success": False,
                    "conditionMet": False,
                    "error": result.stderr.strip(),
                    "context": context or "current",
                    "resource": {"type": resource_type, "name": name, "namespace": namespace},
                    "condition": condition
                }

            return {
                "success": True,
                "conditionMet": True,
                "context": context or "current",
                "message": result.stdout.strip(),
                "resource": {"type": resource_type, "name": name, "namespace": namespace},
                "condition": condition
            }
        except subprocess.TimeoutExpired:
            return {
                "success": False,
                "conditionMet": False,
                "error": f"Timeout waiting for condition '{condition}' after {timeout}s",
                "context": context or "current",
                "resource": {"type": resource_type, "name": name, "namespace": namespace}
            }
        except Exception as e:
            logger.error(f"Error waiting for condition: {e}")
            return {"success": False, "error": str(e)}

    @server.tool(
        annotations=ToolAnnotations(
            title="Node Management",
            readOnlyHint=False,
            destructiveHint=True,
            idempotentHint=False,
            openWorldHint=True,
        ),
    )
    async def node_management(action: str, node_name: str, force: bool = False, context: str = "", ctx: Context = None) -> Dict[str, Any]:
        """Manage nodes: cordon, uncordon, or drain.

        Args:
            action: Action to perform (cordon, uncordon, drain)
            node_name: Name of the node
            force: Force drain (for drain action)
            context: Kubernetes context to use (optional, uses current context if not specified)
        """
        blocked = await confirm_destructive(ctx, f"Node {action}", node_name)
        if blocked:
            return blocked
        try:
            allowed_actions = ["cordon", "uncordon", "drain"]
            if action not in allowed_actions:
                return {"success": False, "error": f"Invalid action. Allowed: {', '.join(allowed_actions)}"}

            cmd = ["kubectl"] + _get_kubectl_context_args(context) + [action, node_name]
            if action == "drain":
                cmd.extend(["--ignore-daemonsets", "--delete-emptydir-data"])
                if force:
                    cmd.append("--force")

            result = subprocess.run(cmd, capture_output=True, text=True, timeout=120)

            if result.returncode == 0:
                return {"success": True, "context": context or "current", "output": result.stdout.strip()}
            else:
                return {"success": False, "error": result.stderr.strip()}
        except Exception as e:
            logger.error(f"Error managing node: {e}")
            return {"success": False, "error": str(e)}
