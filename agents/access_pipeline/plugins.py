import logging

from google.adk.agents.base_agent import BaseAgent
from google.adk.agents.callback_context import CallbackContext
from google.adk.agents.invocation_context import InvocationContext
from google.adk.events import Event
from google.adk.models.llm_request import LlmRequest
from google.adk.models.llm_response import LlmResponse
from google.adk.plugins import BasePlugin
from google.genai import types
from google.genai.types import Content

from db import repo

_RETRIABLE_LLM_ERRORS = ["MALFORMED_RESPONSE"]
_MAX_RETRIES = 5

_NUDGE = types.Content(
    role="user",
    parts=[types.Part(text="Your previous answer had no content. Please try again and answer with the JSON.")],
)

logger = logging.getLogger(__name__)


def _is_empty_response(llm_response: LlmResponse) -> bool:
    """Response that 'finished normally' but carries no useful content."""
    if llm_response.partial:
        return False  # streaming chunk: partial empty is normal
    if llm_response.error_code:
        return False  # handled by the error path
    if llm_response.content and llm_response.content.parts:
        for part in llm_response.content.parts:
            if part.thought:
                continue  # a thought alone is not an answer
            if (part.text or part.function_call or part.function_response
                    or part.inline_data or part.executable_code
                    or part.code_execution_result):
                return False
    return True


class ModelRetryPlugin(BasePlugin):
    """Retries an empty or MALFORMED_RESPONSE model answer with a nudge appended."""

    def __init__(self, name: str | None = None):
        self.name = name or "model_retry_plugin"
        # In-flight requests per invocation (LLM calls within one invocation are sequential).
        self._pending_requests: dict[str, LlmRequest] = {}

    async def before_model_callback(
        self, *, callback_context: CallbackContext, llm_request: LlmRequest
    ) -> LlmResponse | None:
        """Keep the request for a possible retry in after_model."""
        self._pending_requests[callback_context.invocation_id] = llm_request
        return None

    async def after_model_callback(
        self, *, callback_context: CallbackContext, llm_response: LlmResponse
    ) -> LlmResponse | None:
        llm_request = self._pending_requests.pop(callback_context.invocation_id, None)

        code = getattr(llm_response.error_code, "name", llm_response.error_code)
        if (code not in _RETRIABLE_LLM_ERRORS and not _is_empty_response(llm_response)) or llm_request is None:
            return None

        # Copy with the nudge appended — a DIFFERENT request from the one that failed.
        retry_request = llm_request.model_copy(deep=True)
        retry_request.contents = list(retry_request.contents or []) + [_NUDGE]

        llm = callback_context._invocation_context.agent.canonical_model  # type: ignore

        for attempt in range(1, _MAX_RETRIES + 1):
            logger.warning("Response %s; retry %d/%d", code or "empty", attempt, _MAX_RETRIES)
            final_response = None
            async for response in llm.generate_content_async(retry_request, stream=False):
                final_response = response
            if (final_response is not None
                    and not final_response.error_code
                    and not _is_empty_response(final_response)):
                return final_response

        # Exhausted: let the empty answer through; the triage node treats a
        # request it cannot read as missing data and asks HR.
        return None

    async def after_agent_callback(
        self, *, agent: BaseAgent, callback_context: CallbackContext
    ) -> Content | None:
        self._pending_requests.pop(callback_context.invocation_id, None)
        return None


class AuditPlugin(BasePlugin):
    """Writes the path of each request through the graph to its audit trail.

    Hooks the whole App (`on_event_callback` sees every event of every node):
    - `no_workflow`: a node finished, with the route it chose when it routed;
    - `pausa`: a node paused waiting for a human (`adk_request_input`).

    The content of each step (extracted request, questions, answers, manager
    decision, every HTTP call) is written by the nodes and the HTTP observer: the
    output of an agent node does not reach plugins as a node output.
    """

    def __init__(self, name: str | None = None):
        self.name = name or "audit_plugin"

    async def on_event_callback(self, *, invocation_context: InvocationContext, event: Event) -> Event | None:
        request_id = invocation_context.session.state.get("request_id")
        if not request_id or event.partial:
            return None
        try:
            for call in event.get_function_calls():
                if call.name == _REQUEST_INPUT:
                    await repo.add_audit_entry(
                        request_id,
                        "pausa",
                        {"no": _node_name(event), "interrupt_id": call.id, "payload": (call.args or {}).get("payload")},
                    )
            route = event.actions.route if event.actions else None
            if event.output is not None or route:
                await repo.add_audit_entry(request_id, "no_workflow", {"no": _node_name(event), "rota": route})
        except Exception:  # the trail must never break the workflow
            logger.exception("audit plugin could not write the event of request %s", request_id)
        return None


_REQUEST_INPUT = "adk_request_input"


def _node_name(event: Event) -> str:
    path = event.node_info.path if event.node_info else ""
    return path.rsplit("/", 1)[-1] if path else event.author
