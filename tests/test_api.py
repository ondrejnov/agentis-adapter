from pathlib import Path
from typing import cast
from typing import Any

import pytest

from common.config import Settings
from app.adapter_api import create_app, _DISPATCH
from common.models import (
    AgentExecutionContextPayload,
    AdapterOptionsPayload,
)
from common.git_adapter import GitAdapterService
from common.namespaces import dev_server_url_for_context, namespace_for_context
from common.rpc.jsonrpc import AgentJsonRpcService
from common.workflow.manager import WorkflowApprovalError, WorkflowBusyError
from tests.support import RpcTestClient


def make_client(service: AgentJsonRpcService | None = None) -> RpcTestClient:
    app = create_app()
    if service is not None:
        app.state.agent_jsonrpc_service = service
    return RpcTestClient(app, _DISPATCH)


def make_settings(**overrides: Any) -> Settings:
    values: dict[str, Any] = {
        "host": "127.0.0.1",
        "port": 8001,
        "worktree_root": Path("/var/www/worktrees"),
        "public_base_url": "http://adapter.internal:8001",
        "agentis_endpoint": "http://10.0.0.205:8891",
        "agentis_token": "1234",
    }
    values.update(overrides)
    return Settings(**values)


def fake_agentis_client_factory(captured_calls: list[dict[str, Any]]):
    class FakeAgentisClient:
        def __init__(
            self,
            endpoint: str,
            token: str | None = None,
            service_token: str | None = None,
            timeout: float = 15.0,
        ) -> None:
            self.endpoint = endpoint
            self.token = token
            self.service_token = service_token
            self.timeout = timeout

        def __enter__(self):
            return self

        def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
            pass

        def call(self, method: str, params: Any = None, *, request_id: Any | None = None) -> Any:
            captured_calls.append(
                {
                    "endpoint": self.endpoint,
                    "token": self.token,
                    "service_token": self.service_token,
                    "timeout": self.timeout,
                    "request_id": request_id,
                    "method": method,
                    "params": params,
                }
            )
            return {"ok": True, "method": method}

    return FakeAgentisClient


class _StubWorkflowManager:
    """Workflow manager stub — start jen ověří, že run doběhne k workflow dispatchi."""

    def start_workflow(self, context: Any, worktree: str, prompt: str) -> dict[str, str]:
        return {"action": "workflow_start", "status": "applied"}

    def interrupt(self, context: Any) -> bool:
        return False

    def approve(
        self,
        context: Any,
        worktree: str,
        approval_id: str,
        metadata: dict[str, Any] | None,
        *,
        timeout: float,
    ) -> int | dict[str, Any]:
        return 1


def _workflow_service(worktree: Path) -> AgentJsonRpcService:
    class FakeAdapter:
        def create_worktree(self) -> dict[str, str]:
            return {"action": "create_worktree", "status": "created", "working_dir": str(worktree)}

    return AgentJsonRpcService(
        settings=make_settings(),
        adapter_factory=cast(Any, lambda context: FakeAdapter()),
        workflow_manager=cast(Any, _StubWorkflowManager()),
    )


def make_start_params(run_id: str = "run-1") -> dict[str, Any]:
    return {
        "context": {
            "run_id": run_id,
            "task_id": "task-1",
            "title": "Implementace nove funkce",
            "description": "Popis ukolu",
            "project_slug": "agentis",
            "working_dir": "/var/www/repo",
            "adapter": {"agent": "build", "model": "gpt-5.4"},
        }
    }


def make_approve_params() -> dict[str, Any]:
    context = make_start_params()["context"]
    context["adapter"]["workflow"] = "approval"
    return {
        "context": context,
        "approval_id": "approval-1",
        "metadata": {"command": "poetry run pytest -q", "context": {"tags": ["test"], "dry_run": False}},
        "timeout_seconds": 120,
    }


@pytest.mark.parametrize(
    "result", [0, 1, {"approved": 1, "resolved_metadata": {"score": 0.95}}, {"approved": 0, "resolved_metadata": {}}]
)
@pytest.mark.parametrize("metadata", [None, {}, {"action": "deploy"}, make_approve_params()["metadata"]])
def test_approve_returns_jsonrpc_result_and_uses_existing_workspace(tmp_path: Path, result, metadata):
    captured: dict[str, Any] = {}

    class FakeAdapter:
        def _workspace_path(self) -> Path:
            return tmp_path

    class FakeWorkflowManager(_StubWorkflowManager):
        def approve(
            self,
            context: Any,
            worktree: str,
            approval_id: str,
            metadata: dict[str, Any] | None,
            *,
            timeout: float,
        ) -> int | dict[str, Any]:
            captured.update(
                context=context,
                worktree=worktree,
                approval_id=approval_id,
                metadata=metadata,
                timeout=timeout,
            )
            return result

    service = AgentJsonRpcService(
        settings=make_settings(),
        adapter_factory=cast(Any, lambda context: FakeAdapter()),
        workflow_manager=cast(Any, FakeWorkflowManager()),
    )
    params = make_approve_params()
    params["metadata"] = metadata
    response = make_client(service).post(
        "/api",
        json={"jsonrpc": "2.0", "id": "approve-1", "method": "approve", "params": params},
    )

    assert response.status_code == 200
    assert response.json() == {"jsonrpc": "2.0", "id": "approve-1", "result": result}
    assert captured["worktree"] == str(tmp_path)
    assert captured["approval_id"] == "approval-1"
    assert captured["metadata"] == metadata
    assert captured["timeout"] == 120


def test_approve_requires_named_workflow():
    params = make_approve_params()
    params["context"]["adapter"].pop("workflow")

    response = make_client().post(
        "/api",
        json={"jsonrpc": "2.0", "id": "approve-1", "method": "approve", "params": params},
    )

    assert response.status_code == 400
    assert response.json()["error"]["code"] == -32602


@pytest.mark.parametrize(
    "metadata",
    ["secret-token", ["secret-token"], True, 42, {"secret-token": float("nan")}, {"nested": [float("inf")]}],
)
def test_approve_invalid_metadata_is_redacted_from_error_detail(metadata, capsys):
    params = make_approve_params()
    params["metadata"] = metadata

    response = make_client().post(
        "/api",
        json={"jsonrpc": "2.0", "id": "approve-1", "method": "approve", "params": params},
    )

    assert response.status_code == 400
    serialized = response.text
    assert response.json()["error"]["code"] == -32602
    assert "[redacted]" in serialized
    assert "secret-token" not in serialized
    captured = capsys.readouterr()
    assert "secret-token" not in captured.out + captured.err


def test_approve_internal_error_redacts_metadata(capsys, tmp_path: Path):
    secret_command = "curl -H 'Authorization: Bearer secret-token' example.test"

    class FakeAdapter:
        def _workspace_path(self) -> Path:
            return tmp_path

    class FakeWorkflowManager(_StubWorkflowManager):
        def approve(self, *args: Any, **kwargs: Any) -> int:
            raise WorkflowApprovalError("approval failed")

    service = AgentJsonRpcService(
        settings=make_settings(),
        adapter_factory=cast(Any, lambda context: FakeAdapter()),
        workflow_manager=cast(Any, FakeWorkflowManager()),
    )
    params = make_approve_params()
    params["metadata"] = {"command": secret_command, "other": "private-metadata-value"}

    response = make_client(service).post(
        "/api",
        json={"jsonrpc": "2.0", "id": "approve-1", "method": "approve", "params": params},
    )

    assert response.status_code == 500
    captured = capsys.readouterr()
    assert "[redacted]" in captured.err
    for output in (captured.out, captured.err, response.text):
        assert secret_command not in output
        assert "secret-token" not in output
        assert "private-metadata-value" not in output


def test_execution_context_preserves_project_role_payload():
    context = AgentExecutionContextPayload.model_validate(
        {
            "run_id": "run-1",
            "task_id": "task-1",
            "title": "Role context",
            "project_slug": "agentis",
            "working_dir": "/var/www/repo",
            "project_role": {
                "id": "role-1",
                "name": "Reviewer",
                "prompt": "Review the task before making changes.",
                "allowed_mcp": ["agdoc", "postgres"],
            },
        }
    )

    assert context.model_dump()["project_role"] == {
        "id": "role-1",
        "name": "Reviewer",
        "prompt": "Review the task before making changes.",
        "allowed_mcp": ["agdoc", "postgres"],
    }


def test_create_worktree_uses_adapter_branch_override(monkeypatch, tmp_path):
    repository_root = Path("/var/www/repo")
    git_calls: list[tuple[Path, tuple[str, ...]]] = []
    succeeds_calls: list[tuple[Path, tuple[str, ...]]] = []

    def fake_git_succeeds(cwd: Path, *args: str) -> bool:
        succeeds_calls.append((cwd, args))
        return cwd == repository_root and args == ("rev-parse", "--verify", "--quiet", "master^{commit}")

    def fake_run_git(cwd: Path, *args: str) -> str:
        git_calls.append((cwd, args))
        if cwd == Path("/var/www/repo") and args == ("rev-parse", "--show-toplevel"):
            return str(repository_root)
        if cwd == repository_root and args == (
            "worktree",
            "add",
            "-b",
            "feature/custom",
            str(tmp_path / "task-1"),
            "master",
        ):
            return ""
        raise AssertionError(f"Unexpected git command: cwd={cwd}, args={args}")

    monkeypatch.setattr(GitAdapterService, "_git_succeeds", staticmethod(fake_git_succeeds))
    monkeypatch.setattr(GitAdapterService, "_run_git", staticmethod(fake_run_git))

    service = GitAdapterService(
        AgentExecutionContextPayload(
            run_id="run-1",
            task_id="task-1",
            title="Implementace nove funkce",
            project_slug="agentis",
            working_dir=str(repository_root),
            adapter=AdapterOptionsPayload(branch=" feature/custom "),
        ),
        make_settings(worktree_root=tmp_path),
    )

    assert service.create_worktree() == {
        "action": "create_worktree",
        "task_id": "task-1",
        "branch": "feature/custom",
        "base_branch": "master",
        "working_dir": str(tmp_path / "task-1"),
        "status": "created",
    }
    assert git_calls == [
        (Path("/var/www/repo"), ("rev-parse", "--show-toplevel")),
        (
            repository_root,
            ("worktree", "add", "-b", "feature/custom", str(tmp_path / "task-1"), "master"),
        ),
    ]
    assert succeeds_calls == [
        (repository_root, ("show-ref", "--verify", "--quiet", "refs/heads/feature/custom")),
        (repository_root, ("rev-parse", "--verify", "--quiet", "master^{commit}")),
    ]


def test_namespace_for_context_uses_task_number_title_and_prefix():
    context = AgentExecutionContextPayload(
        run_id="run-1",
        task_id="019dc3cd-3bcb",
        task_number=17,
        title="Implementace nove funkce",
        project_slug="agentis",
        working_dir="/var/www/repo",
    )

    namespace = namespace_for_context(
        context,
        make_settings(namespace_prefix="Task"),
    )

    assert namespace == "task-17-implementace-nove-fu"


def test_repository_root_uses_vscode_working_dir(monkeypatch):
    captured: dict[str, Path] = {}

    context = AgentExecutionContextPayload(
        run_id="run-1",
        task_id="task-1",
        title="VS Code task",
        working_dir="/workspace/open-project",
        adapter=AdapterOptionsPayload(scope="project"),
    )
    service = GitAdapterService(context, make_settings())

    def fake_run_git(cwd: Path, *args: str) -> str:
        captured["cwd"] = cwd
        return "/workspace/open-project"

    monkeypatch.setattr(GitAdapterService, "_run_git", staticmethod(fake_run_git))

    assert service._repository_root() == Path("/workspace/open-project")
    assert captured["cwd"] == Path("/workspace/open-project")


def test_namespace_for_context_normalizes_configured_prefix_and_title():
    context = AgentExecutionContextPayload(
        run_id="run-1",
        task_id="task-1",
        task_number=8,
        title="Zavřít prostředí",
        project_slug="agentis",
        working_dir="/var/www/repo",
    )

    namespace = namespace_for_context(
        context,
        make_settings(namespace_prefix="Agent ENV"),
    )

    assert namespace == "agent-env-8-zavrit-prostredi"


def test_dev_server_url_for_context_uses_kubernetes_namespace():
    context = AgentExecutionContextPayload(
        run_id="run-1",
        task_id="019dc3cd-3bcb",
        task_number=17,
        title="Implementace nove funkce",
        project_slug="agentis",
        working_dir="/var/www/repo",
    )

    url = dev_server_url_for_context(
        context,
        make_settings(namespace_prefix="Task"),
    )

    assert url == "http://app-task-17-implementace-nove-fu.dev.agentis.cz"


def test_project_scope_namespace_uses_project_slug():
    context = AgentExecutionContextPayload(
        run_id="run-1",
        task_id="task-1",
        task_number=17,
        title="Implementace nove funkce",
        project_slug="Agentis Core",
        working_dir="/var/www/repo",
        adapter=AdapterOptionsPayload(scope="project"),
    )

    namespace = namespace_for_context(context, make_settings(namespace_prefix="Task"))
    dev_server_url = dev_server_url_for_context(context, make_settings(namespace_prefix="Task"))

    assert namespace == "project-agentis-core"
    assert dev_server_url == "http://app-project-agentis-core.dev.agentis.cz"


def strip_event_id(params: dict[str, Any]) -> dict[str, Any]:
    result = dict(params)
    event_id = result.pop("event_id", None)
    assert isinstance(event_id, str)
    return result


def test_add_message_rejects_mismatched_context_run_id():
    client = make_client(AgentJsonRpcService(settings=make_settings(), adapter_factory=cast(Any, lambda context: None)))
    context = make_start_params(run_id="run-2")["context"]

    response = client.post(
        "/api",
        json={
            "jsonrpc": "2.0",
            "id": 21,
            "method": "add_message",
            "params": {
                "run_id": "run-1",
                "context": context,
                "message": "Ahoj",
                "role": "user",
            },
        },
    )

    assert response.status_code == 400
    assert response.json()["error"]["code"] == -32602


def _add_message_with_manager(tmp_path: Path, manager: Any) -> Any:
    class FakeAdapter:
        def create_worktree(self) -> dict[str, str]:
            return {"action": "create_worktree", "status": "created", "working_dir": str(tmp_path)}

    service = AgentJsonRpcService(
        settings=make_settings(),
        adapter_factory=cast(Any, lambda context: FakeAdapter()),
        workflow_manager=cast(Any, manager),
    )
    params = make_start_params()
    params.update(run_id=params["context"]["run_id"], message="Pokracuj")
    return make_client(service).post(
        "/api", json={"jsonrpc": "2.0", "id": 1, "method": "add_message", "params": params}
    )


def test_add_message_interrupts_running_workflow_before_start(tmp_path: Path):
    calls: list[str] = []

    class RecordingWorkflowManager(_StubWorkflowManager):
        def interrupt(self, context: Any) -> bool:
            calls.append("interrupt")
            return True

        def start_workflow(self, context: Any, worktree: str, prompt: str) -> dict[str, str]:
            calls.append("start")
            return super().start_workflow(context, worktree, prompt)

    response = _add_message_with_manager(tmp_path, RecordingWorkflowManager())

    assert response.status_code == 200
    assert calls == ["interrupt", "start"]


def test_add_message_returns_conflict_when_running_workflow_does_not_stop(tmp_path: Path):
    started: list[str] = []

    class StuckWorkflowManager(_StubWorkflowManager):
        def interrupt(self, context: Any) -> bool:
            raise WorkflowBusyError("Workflow for task task-1 did not stop in time")

        def start_workflow(self, context: Any, worktree: str, prompt: str) -> dict[str, str]:
            started.append(prompt)
            return super().start_workflow(context, worktree, prompt)

    response = _add_message_with_manager(tmp_path, StuckWorkflowManager())

    assert response.json()["error"]["code"] == 409
    assert "did not stop" in response.json()["error"]["message"]
    assert started == []


def test_start_accepts_extended_agent_execution_context_schema(tmp_path: Path):
    service = _workflow_service(tmp_path)
    client = make_client(service)

    response = client.post(
        "/api",
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "start",
            "params": {
                "context": {
                    **make_start_params()["context"],
                    "project_id": "proj-1",
                    "project_documentation": "https://docs.example.test/project",
                    "project_role": {
                        "id": "role-1",
                        "name": "Runtime Reviewer",
                        "prompt": "Review the runtime verification task.",
                        "allowed_mcp": ["filesystem", "postgres"],
                    },
                    "task_status": 2,
                    "task_number": 17,
                    "task_priority": 3,
                    "parent_task_id": "task-parent",
                    "parent_task": {
                        "id": "task-parent",
                        "number": 10,
                        "title": "Parent feature",
                        "description": "Feature description",
                        "status": 3,
                        "comments": [
                            {
                                "id": "comment-parent",
                                "author_type": "user",
                                "author_name": "Alice",
                                "body": "Parent context",
                            }
                        ],
                        "subtasks": [
                            {
                                "id": "task-1",
                                "number": 17,
                                "title": "Implementace nove funkce",
                                "description": "Popis ukolu",
                                "status": 2,
                                "comments": [],
                            },
                            {
                                "id": "task-sibling",
                                "number": 18,
                                "title": "Sibling task",
                                "description": "Sibling description",
                                "status": 1,
                                "comments": [],
                            },
                        ],
                    },
                    "context_mode": "comments",
                    "agent_id": "agent-1",
                    "agent_title": "Builder",
                    "agent_prompt": "Follow repository instructions.",
                    "adapter": {"task_status": 7},
                    "comments": [
                        {
                            "id": "comment-1",
                            "author_type": "user",
                            "author_name": "Alice",
                            "body": "Prosim dopln dokumentaci.",
                            "created": "2026-04-19T10:00:00Z",
                            "updated": "2026-04-19T10:05:00Z",
                            "run_id": "run-1",
                            "attachments": [{"path": "/tmp/note.txt", "filename": "note.txt"}],
                        }
                    ],
                }
            },
        },
    )

    assert response.status_code == 200
    context = response.json()["result"]["run"]["context"]
    assert context["project_id"] == "proj-1"
    assert context["project_documentation"] == "https://docs.example.test/project"
    assert context["project_role"] == {
        "id": "role-1",
        "name": "Runtime Reviewer",
        "prompt": "Review the runtime verification task.",
        "allowed_mcp": ["filesystem", "postgres"],
    }
    assert context["task_status"] == 2
    assert context["task_number"] == 17
    assert context["task_priority"] == 3
    assert context["parent_task_id"] == "task-parent"
    assert context["parent_task"]["title"] == "Parent feature"
    assert [subtask["id"] for subtask in context["parent_task"]["subtasks"]] == ["task-1", "task-sibling"]
    assert context["context_mode"] == "comments"
    assert context["agent_id"] == "agent-1"
    assert context["agent_title"] == "Builder"
    assert context["agent_prompt"] == "Follow repository instructions."
    assert context["adapter"]["task_status"] == 7
    assert context["comments"] == [
        {
            "id": "comment-1",
            "author_type": "user",
            "author_name": "Alice",
            "body": "Prosim dopln dokumentaci.",
            "created": "2026-04-19T10:00:00Z",
            "updated": "2026-04-19T10:05:00Z",
            "run_id": "run-1",
            "attachments": [{"path": "/tmp/note.txt", "filename": "note.txt"}],
        }
    ]


def test_start_accepts_null_for_defaulted_context_fields(tmp_path: Path):
    service = _workflow_service(tmp_path)
    client = make_client(service)

    response = client.post(
        "/api",
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "start",
            "params": {
                "context": {
                    **make_start_params()["context"],
                    "project_slug": None,
                    "base_branch": None,
                    "working_dir": None,
                }
            },
        },
    )

    assert response.status_code == 200
    result = response.json()["result"]
    assert result["run"]["context"]["project_slug"] == "agentis"
    assert result["run"]["context"]["base_branch"] == "master"
    assert result["run"]["context"]["working_dir"] == "/var/www/agentis-general"
    assert result["run"]["events"][0]["payload"]["project_slug"] == "agentis"


def test_start_rejects_removed_dry_run_param():
    client = make_client()

    response = client.post(
        "/api",
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "start",
            "params": {
                **make_start_params(),
                "dry_run": False,
            },
        },
    )

    assert response.status_code == 400
    payload = response.json()
    assert payload["error"]["code"] == -32602
    assert any(item["loc"] == ["dry_run"] for item in payload["error"]["data"])


def test_jsonrpc_unknown_method_returns_error(capsys):
    client = make_client()
    response = client.post("/api", json={"jsonrpc": "2.0", "id": 1, "method": "missing", "params": {}})
    assert response.status_code == 404
    assert response.json()["error"]["code"] == -32601
    stderr = capsys.readouterr().err
    assert "JSON-RPC method not found" in stderr
    assert "method='missing'" in stderr


def test_jsonrpc_http_dispatch_preserves_invalid_params_shape():
    client = make_client()

    response = client.post(
        "/api",
        json={"jsonrpc": "2.0", "id": "bad-start", "method": "start", "params": {"context": {}}},
    )

    assert response.status_code == 400
    payload = response.json()
    assert payload["jsonrpc"] == "2.0"
    assert payload["id"] == "bad-start"
    assert payload["error"]["code"] == -32602
    assert payload["error"]["message"] == "Invalid params"
    assert isinstance(payload["error"]["data"], list)


def test_jsonrpc_internal_errors_are_logged_to_stderr(capsys):
    events: list[tuple[str, str, str | None]] = []

    class ExplodingAdapter:
        def post_agentis_event(
            self,
            *,
            kind: str,
            status: str,
            event_id: str | None = None,
            message: str | None = None,
            data: dict | None = None,
        ) -> None:
            events.append((kind, status, message))

        def create_worktree(self) -> dict[str, str]:
            raise RuntimeError("boom")

    service = AgentJsonRpcService(
        settings=make_settings(),
        adapter_factory=cast(Any, lambda context: ExplodingAdapter()),
    )
    client = make_client(service)

    response = client.post(
        "/api",
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "start",
            "params": make_start_params(),
        },
    )

    assert response.status_code == 500
    assert events == [
        ("create_worktree", "failed", "boom"),
    ]
    stderr = capsys.readouterr().err
    assert "JSON-RPC method failed" in stderr
    assert "RuntimeError: boom" in stderr
    assert "AgentJsonRpcException: Adapter error: boom" in stderr


def test_project_scope_uses_current_branch_workspace(monkeypatch):
    repository_root = Path("/var/www/repo")

    def fake_run_git(cwd: Path, *args: str) -> str:
        if cwd == repository_root and args == ("branch", "--show-current"):
            return "feature/current"
        raise AssertionError(f"Unexpected git command: cwd={cwd}, args={args}")

    monkeypatch.setattr(GitAdapterService, "_repository_root", lambda self: repository_root)
    monkeypatch.setattr(GitAdapterService, "_run_git", staticmethod(fake_run_git))

    service = GitAdapterService(
        AgentExecutionContextPayload(
            run_id="run-1",
            task_id="task-1",
            title="Implementace nove funkce",
            project_slug="Agentis Core",
            working_dir=str(repository_root),
            adapter=AdapterOptionsPayload(scope="project"),
        ),
        make_settings(worktree_root=Path("/srv/worktrees")),
    )

    assert service.create_worktree() == {
        "action": "create_worktree",
        "task_id": "task-1",
        "branch": "feature/current",
        "base_branch": "master",
        "working_dir": "/var/www/repo",
        "status": "skipped",
        "reason": "project_scope",
    }


def test_project_scope_allows_working_dir_without_git(tmp_path):
    service = GitAdapterService(
        AgentExecutionContextPayload(
            run_id="run-1",
            task_id="task-1",
            title="Implementace nove funkce",
            project_slug="Agentis Core",
            working_dir=str(tmp_path),
            adapter=AdapterOptionsPayload(scope="project"),
        ),
        make_settings(),
    )

    assert service.create_worktree() == {
        "action": "create_worktree",
        "task_id": "task-1",
        "branch": None,
        "base_branch": "master",
        "working_dir": str(tmp_path),
        "status": "skipped",
        "reason": "project_scope",
    }


def test_start_rejects_path_inside_adapter_manifest():
    client = make_client()

    response = client.post(
        "/api",
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "start",
            "params": {
                "context": {
                    **make_start_params()["context"],
                    "adapter": {
                        "agent": "build",
                        "model": "gpt-5.4",
                        "manifest": "nested/opencode.yaml",
                    },
                }
            },
        },
    )

    assert response.status_code == 400
    payload = response.json()
    assert payload["error"]["code"] == -32602
    assert any(item["loc"] == ["context", "adapter", "manifest"] for item in payload["error"]["data"])


EFFORT_SENTENCE = (
    "For each agent in the dynamic workflow, choose a suitable model (openai/gpt-6.3-astra, opus, sonnet, or haiku) "
    "and set the corresponding effort. When an agent uses an OpenAI model, you must also pass adapter: 'opencode' to it, "
    "e.g. `await agent('Navrhni řešení.', { model: 'openai/gpt-6.3-astra', adapter: 'opencode' })`."
)


def _captured_prompt(tmp_path: Path, method: str, ultracode: Any, sequential: bool = False, models: str | None = None) -> str:
    captured: dict[str, str] = {}

    class FakeAdapter:
        def create_worktree(self) -> dict[str, str]:
            return {"action": "create_worktree", "status": "created", "working_dir": str(tmp_path)}

    class CapturingWorkflowManager(_StubWorkflowManager):
        def start_workflow(self, context: Any, worktree: str, prompt: str) -> dict[str, str]:
            captured["prompt"] = prompt
            return super().start_workflow(context, worktree, prompt)

    service = AgentJsonRpcService(
        settings=make_settings(),
        adapter_factory=cast(Any, lambda context: FakeAdapter()),
        workflow_manager=cast(Any, CapturingWorkflowManager()),
    )
    params = make_start_params()
    if ultracode is not None:
        params["context"]["adapter"]["ultracode"] = ultracode
    if sequential:
        params["context"]["adapter"]["ultracode_sequential"] = True
    if models is not None:
        params["context"]["adapter"]["ultracode_models"] = models
    if method == "add_message":
        params.update(run_id=params["context"]["run_id"], message="Pokracuj")
    response = make_client(service).post("/api", json={"jsonrpc": "2.0", "id": "1", "method": method, "params": params})

    assert response.status_code == 200
    return captured["prompt"]


@pytest.mark.parametrize("method", ["start", "add_message"])
@pytest.mark.parametrize(("ultracode", "expected"), [(5, 5), (20, 20), ("10", 10)])
def test_ultracode_limit_is_appended_to_prompt_end(tmp_path, method, ultracode, expected):
    prompt = _captured_prompt(tmp_path, method, ultracode)

    assert prompt.endswith(f"\n\nUse the dynamic ultracode workflow with at most {expected} agents. This is an upper limit, not a target: use only as many agents as the task actually needs. {EFFORT_SENTENCE}")


@pytest.mark.parametrize("method", ["start", "add_message"])
def test_ultracode_unlimited_appends_activation_sentence_without_count(tmp_path, method):
    prompt = _captured_prompt(tmp_path, method, "unlimited")

    assert prompt.endswith(f"\n\nUse the dynamic ultracode workflow. {EFFORT_SENTENCE}")
    assert "agentů" not in prompt


@pytest.mark.parametrize("method", ["start", "add_message"])
@pytest.mark.parametrize("ultracode", [None, False, 0])
def test_ultracode_off_leaves_prompt_untouched(tmp_path, method, ultracode):
    prompt = _captured_prompt(tmp_path, method, ultracode)

    assert "workflow" not in prompt.lower()


@pytest.mark.parametrize("method", ["start", "add_message"])
def test_ultracode_sequential_appends_sequential_sentence(tmp_path, method):
    prompt = _captured_prompt(tmp_path, method, 5, sequential=True)

    assert prompt.endswith(
        "\n\nUse the dynamic ultracode workflow with at most 5 agents. This is an upper limit, not a target: use only as many agents as the task actually needs. "
        f"Prefer run the workflow agents sequentially. {EFFORT_SENTENCE}"
    )


@pytest.mark.parametrize("method", ["start", "add_message"])
def test_ultracode_sequential_without_ultracode_leaves_prompt_untouched(tmp_path, method):
    prompt = _captured_prompt(tmp_path, method, None, sequential=True)

    assert "ultracode" not in prompt


@pytest.mark.parametrize("method", ["start", "add_message"])
def test_ultracode_claude_only_lists_claude_models_without_opencode(tmp_path, method):
    prompt = _captured_prompt(tmp_path, method, 25, models="claude")

    assert prompt.endswith(
        "\n\nUse the dynamic ultracode workflow with at most 25 agents. This is an upper limit, not a target: use only as many agents as the task actually needs. "
        "For each agent in the dynamic workflow, choose a suitable model (opus, sonnet, or haiku) and set the corresponding effort. Do not use OpenAI models."
    )


@pytest.mark.parametrize("method", ["start", "add_message"])
def test_ultracode_astra_only_requires_astra_with_opencode(tmp_path, method):
    prompt = _captured_prompt(tmp_path, method, "unlimited", models="astra")

    assert prompt.endswith(
        "\n\nUse the dynamic ultracode workflow. For each agent in the dynamic workflow, use the model openai/gpt-6.3-astra and set a suitable effort. "
        "Do not use Claude models. When an agent uses an OpenAI model, you must also pass adapter: 'opencode' to it, "
        "e.g. `await agent('Navrhni řešení.', { model: 'openai/gpt-6.3-astra', adapter: 'opencode' })`."
    )


def test_adapter_options_normalize_ultracode_models():
    assert AdapterOptionsPayload().ultracode_models == ["claude", "astra"]
    assert AdapterOptionsPayload(ultracode_models="").ultracode_models == ["claude", "astra"]
    assert AdapterOptionsPayload(ultracode_models=" Astra ").ultracode_models == ["astra"]
    assert AdapterOptionsPayload(ultracode_models=["claude"]).ultracode_models == ["claude"]
    with pytest.raises(ValueError):
        AdapterOptionsPayload(ultracode_models="gemini")


@pytest.mark.parametrize("value", [-1, "abc", 1.5, ["5"]])
def test_adapter_options_reject_invalid_ultracode(value):
    with pytest.raises(ValueError):
        AdapterOptionsPayload(ultracode=value)


def test_adapter_options_normalize_ultracode():
    assert AdapterOptionsPayload().ultracode is None
    assert AdapterOptionsPayload(ultracode=" Unlimited ").ultracode == "unlimited"
    assert AdapterOptionsPayload(ultracode="20").ultracode == 20
