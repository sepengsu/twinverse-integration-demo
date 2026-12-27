"""기관별 A2A 호출을 순서대로 실행하고 결과·실패를 공통 작업 상태에 반영합니다."""

from __future__ import annotations

import json
import asyncio
import contextlib
from typing import Any, Callable, cast

from pydantic import BaseModel, ValidationError

from a2a.server.agent_execution import AgentExecutor, RequestContext
from a2a.server.events.event_queue_v2 import EventQueue
from a2a.server.tasks import TaskUpdater
from a2a.types.a2a_pb2 import Message, Part, Task, TaskState as A2ATaskState, TaskStatus as A2AStatus

from cau.contracts import ProcessPlanArtifact, ProcessPlanningRequest
from agent_shared.a2a import dict_to_data_part, part_to_data, timestamp_now
from agent_shared.config import UnistSiteConfig
from super_agent.supervisor.a2a_client import A2AAgentClient, A2AClientError, A2ATaskResult
from super_agent.supervisor.workflow import (
    DeterministicPilotPlanner,
    InMemoryStateStore,
    SharedTaskState,
    TaskGraph,
    TaskNode,
    TaskStatus,
    WorkflowRequest,
    WorkflowStatus,
)
from super_agent.supervisor.registry import AgentEndpoint, CapabilityRegistry
from skku.models import RobotPlanArtifact
from skku.surface_path import SurfacePathArtifact
from super_agent.supervisor.requests import (
    MachiningConditions,
    ProcessPlanToRobotTaskTransformer,
    TransformationInputError,
    build_direct_request,
    execution_request,
    machining_conditions,
    process_request,
    surface_path_request,
    validate_cau_report,
)
from super_agent.supervisor.telemetry import TraceStore
from super_agent.supervisor.unity_preview import UnityPreviewStore, UnityPreviewError
from unist.contracts import TaskResultArtifact


A2AClientFactory = Callable[[AgentEndpoint], Any]
INCOMING_KINDS = {"http_response", "kafka_reply", "task_progress"}
# Twinverse 장면을 쓰지 않는 기능입니다.
SCENE_FREE_CAPABILITIES = {"surface_path_planning", "task_execution"}


def _check_execution_ids(payload: dict[str, Any], data: dict[str, Any]) -> None:
    for key in ("global_task_id", "request_id", "path_id"):
        if not payload.get(key) or data.get(key) != payload[key]:
            raise ValueError(f"UNIST 결과의 {key}가 보낸 작업과 다릅니다.")


def _matched_cancel_result(client: Any, payload: dict[str, Any]) -> A2ATaskResult | None:
    result = getattr(client, "cancel_result", None)
    if result and (data := result.artifact_data("task_result")) is not None:
        try:
            _check_execution_ids(payload, data)
        except ValueError:
            return None
    return result


class SupervisorWorkflowExecutor:
    """선택한 기능 하나, CAU 공정→SKKU 경로, 또는 CAU 공정→SKKU 경로→UNIST 실행 흐름을 실행합니다."""

    def __init__(
        self,
        *,
        planner: DeterministicPilotPlanner,
        resolver: CapabilityRegistry,
        state_store: InMemoryStateStore,
        task_transformer: ProcessPlanToRobotTaskTransformer,
        a2a_client_factory: A2AClientFactory = A2AAgentClient,
        trace_store: TraceStore | None = None,
        site: UnistSiteConfig | None = None,
    ) -> None:
        self.site = site or UnistSiteConfig()
        self.planner = planner
        self.resolver = resolver
        self.state_store = state_store
        self.task_transformer = task_transformer
        self.a2a_client_factory = a2a_client_factory
        self.trace_store = trace_store if trace_store is not None else TraceStore()
        self.unity_previews = UnityPreviewStore(self.trace_store)
        self._robot_lock = asyncio.Lock()

    async def run(self, request: WorkflowRequest) -> SharedTaskState:
        self.trace_store.begin(request)
        scene_free = request.workflow_mode == "process_path_execution" or (
            request.workflow_mode == "direct" and request.capability in SCENE_FREE_CAPABILITIES
        )
        try:
            # 공유 Twinverse 경로 상태가 겹치지 않도록 그 장면을 쓰는 작업은 직렬 실행합니다.
            # UNIST 작업은 승인을 오래 기다릴 수 있어 다른 작업을 막지 않게 합니다. 겹치면 UNIST Agent가 거절합니다.
            async with contextlib.nullcontext() if scene_free else self._robot_lock:
                state = await self._run(request)
        except asyncio.CancelledError:
            saved = await self.state_store.get(request.global_task_id)
            if saved is not None and saved.status == WorkflowStatus.CANCELED:
                self.trace_store.finish(saved)
            else:
                self.trace_store.fail(request.global_task_id, "작업을 취소했습니다.", status="canceled")
            raise
        except BaseException as exc:
            self.trace_store.fail(request.global_task_id, str(exc) or type(exc).__name__)
            raise
        self.trace_store.finish(state)
        return state

    async def _update_state(self, state: SharedTaskState) -> SharedTaskState:
        saved = await self.state_store.update(state)
        self.trace_store.set_state(saved)
        return saved

    async def _run(self, request: WorkflowRequest) -> SharedTaskState:
        graph = await self.planner.create_plan(request)
        state = SharedTaskState(
            global_task_id=request.global_task_id,
            user_goal=request.goal,
            status=WorkflowStatus.WORKING,
            tasks=_clone_tasks(graph),
            metadata={
                "request_id": request.request_id,
                "schema_version": request.schema_version,
                "workflow_mode": request.workflow_mode,
                "capability": request.capability if request.workflow_mode == "direct" else None,
            },
        )
        state = await self.state_store.create(state)
        self.trace_store.set_state(state)

        while True:
            ready_tasks = graph.ready_tasks()
            if not ready_tasks:
                break
            for node in ready_tasks:
                state = await self._execute_node(request, graph, state, node)
                if state.status in {WorkflowStatus.FAILED, WorkflowStatus.INPUT_REQUIRED}:
                    return state
                # Only hold *after* a validated result and before the next delegation.
                # Never delay approval, progress, cancellation, motion or stop handling.
                if (request.workflow_mode == "process_path_execution"
                        and request.input.get("execution_mode") == "unity_simulation"
                        and request.metadata.get("presentation_hold") is True
                        and node.capability in {"process_planning", "surface_path_planning"}
                        and state.status == WorkflowStatus.WORKING):
                    self.trace_store.emit(request.global_task_id, "presentation_hold", source="supervisor",
                                          task_node_id=node.task_node_id, capability=node.capability,
                                          data={"seconds": 4})
                    try:
                        await asyncio.sleep(4)
                    except asyncio.CancelledError:
                        state.status = WorkflowStatus.CANCELED
                        await self._update_state(state)
                        raise

        if graph.all_completed():
            if request.metadata.get("unity_preview") is True:
                # 경로 발행과 Unity 명령 승인·로컬 재생은 별개의 완료 단계입니다.
                try:
                    plan = RobotPlanArtifact.model_validate(state.artifacts["robot_plan"])
                    self.unity_previews.start(plan)
                    preview = await self.unity_previews.wait(request.global_task_id)
                    state.artifacts["unity_preview"] = {"artifact_type": "unity_preview", **preview}
                except UnityPreviewError as exc:
                    state.status = WorkflowStatus.FAILED
                    state.errors.append({"stage": "unity_preview", "error": str(exc)})
                    state.tasks = _clone_tasks(graph)
                    return await self._update_state(state)
            state.status = WorkflowStatus.COMPLETED
        elif any(node.status == TaskStatus.INPUT_REQUIRED for node in graph.tasks.values()):
            state.status = WorkflowStatus.INPUT_REQUIRED
        else:
            state.status = WorkflowStatus.FAILED
        state.tasks = _clone_tasks(graph)
        return await self._update_state(state)

    async def _execute_node(
        self,
        request: WorkflowRequest,
        graph: TaskGraph,
        state: SharedTaskState,
        node: TaskNode,
    ) -> SharedTaskState:
        client: Any = None
        payload: dict[str, Any] = {}
        try:
            endpoint = await self.resolver.resolve(node.capability, request.agent_id) if request.agent_id else await self.resolver.resolve(node.capability)
            graph.mark_working(node.task_node_id, assigned_agent_id=endpoint.agent_id)
            state.tasks = _clone_tasks(graph)
            state = await self._update_state(state)

            payload = self._payload_for_node(request, state, node)
            self.trace_store.emit(request.global_task_id, "delegation_started", source="supervisor", target=endpoint.agent_id,
                                  task_node_id=node.task_node_id, capability=node.capability, data=payload)

            def observe(kind: str, data: dict[str, Any]) -> None:
                incoming = kind in INCOMING_KINDS
                self.trace_store.emit(request.global_task_id, kind,
                                      source=endpoint.agent_id if incoming else "supervisor",
                                      target="supervisor" if incoming else endpoint.agent_id,
                                      task_node_id=node.task_node_id, capability=node.capability, data=data)

            client = self.a2a_client_factory(endpoint)
            # 실제 통신은 A2A SDK가 담당하고, 관찰 콜백은 대시보드 통신 기록에만 씁니다.
            if getattr(client, "supports_observer", False):
                result = await client.send_structured_message(payload, observer=observe)
            else:
                result = await client.send_structured_message(payload)
            if node.capability == "task_execution" and (data := result.artifact_data("task_result")) is not None:
                _check_execution_ids(payload, data)
            self.trace_store.emit(request.global_task_id, "task_received", source=endpoint.agent_id, target="supervisor",
                                  task_node_id=node.task_node_id, capability=node.capability, status=result.state,
                                  data=result.model_dump(mode="json"))
            graph.mark_working(node.task_node_id, assigned_agent_id=endpoint.agent_id, a2a_task_id=result.task_id)
            state.tasks = _clone_tasks(graph)
            state = await self._update_state(state)

            if result.state == "completed":
                return await self._handle_completed_result(request, graph, state, node, result)
            if result.state == "input_required":
                return await self._handle_input_required_result(graph, state, node, result)
            return await self._handle_failed_result(graph, state, node, result, f"A2A task ended in state: {result.state}")
        except asyncio.CancelledError:
            await self._handle_cancelled(graph, state, node, _matched_cancel_result(client, payload))
            raise
        except (A2AClientError, TransformationInputError, LookupError, ValidationError, ValueError) as exc:
            # 시간이 넘어 취소한 경우 상대 Agent가 돌려준 결과가 있으면 함께 남깁니다.
            state = await self._keep_task_result(state, _matched_cancel_result(client, payload))
            self.trace_store.emit(request.global_task_id, "delegation_failed", source="supervisor",
                                  task_node_id=node.task_node_id, capability=node.capability, status="failed", data={"error": str(exc)})
            graph.mark_failed(node.task_node_id, str(exc))
            state.status = WorkflowStatus.FAILED
            state.tasks = _clone_tasks(graph)
            state.errors.append(
                {
                    "task_node_id": node.task_node_id,
                    "capability": node.capability,
                    "error": str(exc),
                }
            )
            return await self._update_state(state)

    def _payload_for_node(
        self,
        request: WorkflowRequest,
        state: SharedTaskState,
        node: TaskNode,
    ) -> dict[str, Any]:
        if request.workflow_mode == "direct":
            return build_direct_request(request, default_source=self.task_transformer.default_source)
        if request.workflow_mode == "process_path_execution":
            return self._path_execution_payload(request, state, node)
        if node.capability == "process_planning":
            return ProcessPlanningRequest(
                request_id=f"REQ-PP-{request.global_task_id}",
                thread_id=request.thread_id,
                global_task_id=request.global_task_id,
                capability="process_planning",
                part_id=request.part_id,
                requested_machine_id=request.requested_machine_id,
                constraints=request.constraints,
            ).model_dump(mode="json", exclude_none=True)

        if node.capability == "robot_path_planning":
            # T2는 T1에서 저장한 공정 Artifact를 읽어 새 A2A 요청을 만듭니다.
            process_plan_data = state.artifacts.get("process_plan")
            if process_plan_data is None:
                raise TransformationInputError("ProcessPlanArtifact is required before robot_path_planning.")
            process_plan = ProcessPlanArtifact.model_validate(process_plan_data)
            robot_request = self.task_transformer.transform(process_plan, request)
            self.trace_store.emit(request.global_task_id, "payload_transformed", source="supervisor", target="skku_robot",
                                  task_node_id=node.task_node_id, capability=node.capability,
                                  data={"from_artifact": "process_plan", "request": robot_request.model_dump(mode="json")})
            return robot_request.model_dump(mode="json")

        raise ValueError(f"No pilot payload builder for capability: {node.capability}")

    def _path_execution_payload(self, request: WorkflowRequest, state: SharedTaskState, node: TaskNode) -> dict[str, Any]:
        """앞 단계의 Artifact를 다음 기관이 받는 요청으로 옮깁니다. 작업 ID는 세 단계가 같습니다."""
        if node.capability == "process_planning":
            return process_request(request, self.site)
        conditions = MachiningConditions.model_validate(state.artifacts["machining_conditions"])
        if node.capability == "surface_path_planning":
            origin, target = "process_plan", "skku_robot"
            payload = surface_path_request(request, conditions, self.site.limits)
        else:
            origin, target = "surface_path", "unist_task"
            payload = execution_request(request, SurfacePathArtifact.model_validate(state.artifacts[origin]), conditions, self.site)
        self.trace_store.emit(request.global_task_id, "payload_transformed", source="supervisor", target=target,
                              task_node_id=node.task_node_id, capability=node.capability,
                              data={"from_artifact": origin, "request": payload})
        return payload

    async def _handle_completed_result(
        self,
        request: WorkflowRequest,
        graph: TaskGraph,
        state: SharedTaskState,
        node: TaskNode,
        result: A2ATaskResult,
    ) -> SharedTaskState:
        if node.capability == "process_planning":
            # 완료 상태여도 작업 ID와 Artifact 형식을 검증한 뒤 저장합니다.
            payload = _required_artifact(result, "process_plan")
            artifact = ProcessPlanArtifact.model_validate(payload)
            if artifact.global_task_id != request.global_task_id:
                raise ValueError("CAU ProcessPlanArtifact.global_task_id does not match workflow.")
            validate_cau_report(artifact, request, self.site)
            conditions = machining_conditions(artifact, self.site.limits) if request.workflow_mode == "process_path_execution" else None
            state = await self.state_store.save_artifact(request.global_task_id, "process_plan", artifact)
            if conditions is not None:
                state = await self.state_store.save_artifact(request.global_task_id, "machining_conditions", conditions)
        elif node.capability == "robot_path_planning":
            payload = _required_artifact(result, "robot_plan")
            artifact = RobotPlanArtifact.model_validate(payload)
            if artifact.global_task_id != request.global_task_id:
                raise ValueError("SKKU RobotPlanArtifact.global_task_id does not match workflow.")
            if artifact.execution_mode != "plan_only":
                raise ValueError("SKKU RobotPlanArtifact must remain plan_only.")
            if artifact.status in {"invalid", "failed"} or artifact.validation.errors:
                raise ValueError("SKKU returned an invalid robot plan.")
            state = await self.state_store.save_artifact(request.global_task_id, "robot_plan", artifact)
        elif node.capability == "surface_path_planning":
            payload = _required_artifact(result, "surface_path")
            artifact = SurfacePathArtifact.model_validate(payload)
            if artifact.global_task_id != request.global_task_id:
                raise ValueError("SKKU SurfacePathArtifact.global_task_id does not match workflow.")
            state = await self.state_store.save_artifact(request.global_task_id, "surface_path", artifact)
        elif node.capability == "task_execution":
            payload = _required_artifact(result, "task_result")
            artifact = TaskResultArtifact.model_validate(payload)
            if artifact.global_task_id != request.global_task_id:
                raise ValueError("UNIST TaskResultArtifact.global_task_id does not match workflow.")
            if artifact.status != "completed":
                raise ValueError(f"UNIST 결과가 완료 상태가 아닙니다: {artifact.status} ({artifact.message})")
            if artifact.stop_confirmed is False or (artifact.stop_confirmed is True and
                    (artifact.pending_after_stop != 0 or artifact.rpm_after_stop is None or abs(artifact.rpm_after_stop) > .01)):
                raise ValueError("UNIST 정지 확인값이 유효하지 않습니다. 현장에서 확인하세요.")
            state = await self.state_store.save_artifact(request.global_task_id, "task_result", artifact)
        else:
            if not result.artifacts:
                raise ValueError("The selected capability returned no structured result artifact.")
            for item in result.artifacts:
                payload = item.data
                if payload.get("global_task_id", request.global_task_id) != request.global_task_id:
                    raise ValueError("Agent result global_task_id does not match workflow.")
                state = await self.state_store.save_artifact(request.global_task_id, item.name or node.capability, payload)

        graph.mark_completed(node.task_node_id, a2a_task_id=result.task_id)
        self.trace_store.emit(request.global_task_id, "artifact_saved", source=node.assigned_agent_id, target="supervisor",
                              task_node_id=node.task_node_id, capability=node.capability, status="completed", data=payload)
        if node.capability == "robot_path_planning":
            self.trace_store.emit(request.global_task_id, "plan_published", source="skku_robot", target="unity",
                                  status="published", data=payload)
        state.status = WorkflowStatus.WORKING
        state.tasks = _clone_tasks(graph)
        return await self._update_state(state)

    async def _handle_input_required_result(
        self,
        graph: TaskGraph,
        state: SharedTaskState,
        node: TaskNode,
        result: A2ATaskResult,
    ) -> SharedTaskState:
        error_artifact = result.artifact_data("error") or result.first_artifact_data() or {"state": result.state}
        graph.mark_input_required(node.task_node_id, _error_message(error_artifact), a2a_task_id=result.task_id)
        # 저장소가 돌려준 상태에 이어서 적어야 오류 목록이 사라지지 않습니다.
        state = await self.state_store.save_artifact(state.global_task_id, "error", error_artifact)
        state.status = WorkflowStatus.INPUT_REQUIRED
        state.tasks = _clone_tasks(graph)
        state.errors.append(
            {
                "task_node_id": node.task_node_id,
                "capability": node.capability,
                "error": _error_message(error_artifact),
            }
        )
        return await self._update_state(state)

    async def _keep_task_result(self, state: SharedTaskState, result: A2ATaskResult | None) -> SharedTaskState:
        """거절·정지·취소로 끝나도 UNIST가 돌려준 결과(승인 여부, 어디까지 움직였는지)는 남깁니다."""
        data = result.artifact_data("task_result") if result is not None else None
        if data is None:
            return state
        return await self.state_store.save_artifact(state.global_task_id, "task_result", data)

    async def _handle_cancelled(
        self, graph: TaskGraph, state: SharedTaskState, node: TaskNode, result: A2ATaskResult | None,
    ) -> None:
        state = await self._keep_task_result(state, result)
        message = "작업을 취소했습니다."
        if node.capability == "task_execution":
            kept = state.artifacts.get("task_result")
            message = _error_message(kept) if kept else "취소를 요청했지만 UNIST의 정지 확인을 받지 못했습니다. 현장에서 실제 상태를 확인하세요."
        graph.mark_failed(node.task_node_id, message, a2a_task_id=result.task_id if result is not None else None)
        state.status = WorkflowStatus.CANCELED
        state.tasks = _clone_tasks(graph)
        state.errors.append({"task_node_id": node.task_node_id, "capability": node.capability, "error": message})
        await self._update_state(state)

    async def _handle_failed_result(
        self,
        graph: TaskGraph,
        state: SharedTaskState,
        node: TaskNode,
        result: A2ATaskResult,
        message: str,
    ) -> SharedTaskState:
        error_artifact = result.artifact_data("error")
        ended = result.artifact_data("task_result")
        if error_artifact is None and ended is not None:
            # 작업자 거절·정지는 결과(task_result)로 옵니다. 오류에는 이유만 옮깁니다.
            error_artifact = {
                "artifact_type": "error", "global_task_id": state.global_task_id, "capability": node.capability,
                "error_code": str(ended.get("status") or result.state), "message": _error_message(ended),
            }
        error_artifact = error_artifact or result.first_artifact_data() or {"message": message}
        graph.mark_failed(node.task_node_id, _error_message(error_artifact), a2a_task_id=result.task_id)
        state = await self._keep_task_result(state, result)
        state = await self.state_store.save_artifact(state.global_task_id, "error", error_artifact)
        state.status = WorkflowStatus.FAILED
        state.tasks = _clone_tasks(graph)
        state.errors.append(
            {
                "task_node_id": node.task_node_id,
                "capability": node.capability,
                "error": _error_message(error_artifact),
            }
        )
        return await self._update_state(state)


class SupervisorA2AExecutor(AgentExecutor):
    """Expose the supervisor workflow as an A2A agent."""

    def __init__(self, workflow_executor: SupervisorWorkflowExecutor) -> None:
        self.workflow_executor = workflow_executor

    async def execute(self, context: RequestContext, event_queue: EventQueue) -> None:
        task_id = cast(str, context.task_id)
        context_id = cast(str, context.context_id)
        await event_queue.enqueue_event(self._initial_task(context, task_id, context_id))
        updater = TaskUpdater(event_queue, task_id, context_id)
        payload: dict[str, Any] = {}

        try:
            payload = self._extract_payload(context.message)
            request = WorkflowRequest.model_validate(payload)
            await updater.start_work(self._agent_text(updater, "Supervisor workflow started."))
            state = await self.workflow_executor.run(request)
            await updater.add_artifact(
                [dict_to_data_part(state.model_dump(mode="json"))],
                artifact_id=state.global_task_id,
                name="shared_task_state",
                metadata={"global_task_id": state.global_task_id, "workflow_status": state.status.value},
                last_chunk=True,
            )
            if state.status == WorkflowStatus.COMPLETED:
                await updater.complete(self._agent_text(updater, "Supervisor workflow completed."))
            elif state.status == WorkflowStatus.INPUT_REQUIRED:
                await updater.requires_input(self._agent_text(updater, "Supervisor workflow requires input."))
            else:
                await updater.failed(self._agent_text(updater, "Supervisor workflow failed."))
        except ValidationError as exc:
            details = [f"{'.'.join(str(part) for part in error['loc'])}: {error['msg']}" for error in exc.errors()]
            await self._publish_error(updater, "invalid_workflow_request", "WorkflowRequest payload is invalid.", details, payload)
            await updater.requires_input(self._agent_text(updater, "WorkflowRequest payload is invalid."))
        except Exception as exc:
            await self._publish_error(updater, "supervisor_failed", str(exc), [], payload)
            await updater.failed(self._agent_text(updater, f"Supervisor failed: {exc}"))

    async def cancel(self, context: RequestContext, event_queue: EventQueue) -> None:
        task_id = cast(str, context.task_id)
        context_id = cast(str, context.context_id)
        updater = TaskUpdater(event_queue, task_id, context_id)
        await updater.cancel(self._agent_text(updater, "Supervisor workflow was canceled."))

    def _initial_task(self, context: RequestContext, task_id: str, context_id: str) -> Task:
        history = [context.message] if context.message is not None else []
        return Task(
            id=task_id,
            context_id=context_id,
            status=A2AStatus(
                state=A2ATaskState.TASK_STATE_SUBMITTED,
                timestamp=timestamp_now(),
            ),
            history=history,
        )

    def _extract_payload(self, message: Message | None) -> dict[str, Any]:
        if message is None:
            raise ValueError("A2A message is required.")

        text_parts: list[str] = []
        for part in message.parts:
            data = part_to_data(part)
            if data is not None:
                return data
            if part.WhichOneof("content") == "text":
                text_parts.append(part.text)

        if not text_parts:
            raise ValueError("A2A message must contain a data part or JSON text.")
        payload = json.loads("\n".join(text_parts))
        if not isinstance(payload, dict):
            raise ValueError("Workflow payload must be a JSON object.")
        return payload

    async def _publish_error(
        self,
        updater: TaskUpdater,
        error_code: str,
        message: str,
        details: list[str],
        payload: dict[str, Any],
    ) -> None:
        error = {
            "artifact_type": "error",
            "global_task_id": payload.get("global_task_id"),
            "error_code": error_code,
            "message": message,
            "details": details,
        }
        await updater.add_artifact(
            [dict_to_data_part(error)],
            artifact_id=f"error-{error_code}",
            name="error",
            last_chunk=True,
        )

    @staticmethod
    def _agent_text(updater: TaskUpdater, text: str) -> Message:
        return updater.new_agent_message([Part(text=text)], metadata={"source": "supervisor"})


def _clone_tasks(graph: TaskGraph) -> dict[str, TaskNode]:
    return {task_id: node.model_copy(deep=True) for task_id, node in graph.tasks.items()}


def _required_artifact(result: A2ATaskResult, name: str) -> dict[str, Any]:
    payload = result.artifact_data(name)
    if payload is None:
        raise ValueError(f"A2A task {result.task_id} did not return required artifact: {name}")
    return payload


def _error_message(error_artifact: dict[str, Any]) -> str:
    message = error_artifact.get("message")
    if isinstance(message, str) and message:
        return message
    return "A2A task failed."
