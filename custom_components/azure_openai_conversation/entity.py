"""Base entity for Azure OpenAI."""

from __future__ import annotations

import base64
from collections.abc import AsyncGenerator, Callable, Iterable
import json
from mimetypes import guess_file_type
from pathlib import Path
import re
from typing import TYPE_CHECKING, Any, Literal, cast

import openai
from openai._streaming import AsyncStream
from openai.types.responses import (
    EasyInputMessageParam,
    FunctionToolParam,
    ResponseCodeInterpreterToolCall,
    ResponseCodeInterpreterToolCallParam,
    ResponseCompletedEvent,
    ResponseErrorEvent,
    ResponseFailedEvent,
    ResponseFunctionCallArgumentsDeltaEvent,
    ResponseFunctionCallArgumentsDoneEvent,
    ResponseFunctionToolCall,
    ResponseFunctionToolCallParam,
    ResponseFunctionWebSearch,
    ResponseFunctionWebSearchParam,
    ResponseIncompleteEvent,
    ResponseInputFileParam,
    ResponseInputImageParam,
    ResponseInputMessageContentListParam,
    ResponseInputParam,
    ResponseInputTextParam,
    ResponseOutputItemAddedEvent,
    ResponseOutputItemDoneEvent,
    ResponseOutputMessage,
    ResponseReasoningItem,
    ResponseReasoningItemParam,
    ResponseReasoningSummaryTextDeltaEvent,
    ResponseStreamEvent,
    ResponseTextDeltaEvent,
    ToolParam,
    WebSearchToolParam,
)
from openai.types.responses.response_code_interpreter_tool_call_param import (
    Output as CodeInterpreterOutputParam,
)
from openai.types.responses.response_create_params import (
    Reasoning,
    ResponseCreateParamsStreaming,
)
from openai.types.responses.response_input_param import FunctionCallOutput
from openai.types.responses.tool_param import (
    CodeInterpreter,
    CodeInterpreterContainerCodeInterpreterToolAuto,
)
from openai.types.responses.web_search_tool_param import UserLocation
import probatio
from probatio import to_openapi

from homeassistant.components import conversation
from homeassistant.config_entries import ConfigSubentry
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr, issue_registry as ir, llm
from homeassistant.helpers.entity import Entity
from homeassistant.helpers.json import json_dumps
from homeassistant.util import slugify

from .const import (
    CONF_CHAT_MODEL,
    CONF_CODE_INTERPRETER,
    CONF_MAX_TOKENS,
    CONF_IMAGE_MODEL,
    CONF_MODEL_NAME,
    CONF_PRO_MODE,
    CONF_REASONING_EFFORT,
    CONF_REASONING_SUMMARY,
    CONF_SEND_SAMPLING_PARAMETERS,
    CONF_STORE_RESPONSES,
    CONF_TEMPERATURE,
    CONF_TOP_P,
    CONF_VERBOSITY,
    CONF_WEB_SEARCH,
    CONF_WEB_SEARCH_CITY,
    CONF_WEB_SEARCH_CONTEXT_SIZE,
    CONF_WEB_SEARCH_COUNTRY,
    CONF_WEB_SEARCH_INLINE_CITATIONS,
    CONF_WEB_SEARCH_REGION,
    CONF_WEB_SEARCH_TIMEZONE,
    CONF_WEB_SEARCH_USER_LOCATION,
    DOMAIN,
    LOGGER,
    RECOMMENDED_CHAT_MODEL,
    RECOMMENDED_MAX_TOKENS,
    RECOMMENDED_PRO_MODE,
    RECOMMENDED_REASONING_SUMMARY,
    RECOMMENDED_SEND_SAMPLING_PARAMETERS,
    RECOMMENDED_STORE_RESPONSES,
    RECOMMENDED_STT_MODEL,
    RECOMMENDED_TEMPERATURE,
    RECOMMENDED_TOP_P,
    RECOMMENDED_VERBOSITY,
    RECOMMENDED_WEB_SEARCH_CONTEXT_SIZE,
    RECOMMENDED_WEB_SEARCH_INLINE_CITATIONS,
    get_recommended_reasoning_effort,
)
from .schema import adjust_schema

if TYPE_CHECKING:
    from . import OpenAIConfigEntry


# Max number of back and forth with the LLM to generate a response
MAX_TOOL_ITERATIONS = 10

# Optional request parameters that a deployment may reject. Azure deployment
# names don't always reveal the underlying model, so a rejected parameter is
# dropped and remembered instead of failing every request.
OPTIONAL_REQUEST_PARAMS = (
    "temperature",
    "top_p",
    "reasoning",
    "reasoning.summary",
    "reasoning.mode",
    "text.verbosity",
    "store",
    "safety_identifier",
    "prompt_cache_key",
)
_UNSUPPORTED_PARAM_PATTERN = re.compile(r"parameter:? '([^']+)'", re.IGNORECASE)
_RETIREMENT_SCHEDULE_URL = (
    "https://learn.microsoft.com/azure/foundry/openai/concepts/"
    "model-retirement-schedule"
)


def _unsupported_request_param(err: openai.BadRequestError) -> str | None:
    """Return the optional request parameter rejected by the API, if any."""
    param = err.param
    if not param and (match := _UNSUPPORTED_PARAM_PATTERN.search(err.message)):
        param = match.group(1)
    if not param:
        return None
    if param.startswith("reasoning.") and param not in OPTIONAL_REQUEST_PARAMS:
        param = "reasoning"
    return param if param in OPTIONAL_REQUEST_PARAMS else None


def _remove_request_param(model_args: dict[str, Any], param: str) -> bool:
    """Remove an optional parameter from the request, return if it was present."""
    parent, _, key = param.rpartition(".")
    container = model_args.get(parent) if parent else model_args
    if not isinstance(container, dict) or key not in container:
        return False
    del container[key]
    if parent and not container:
        del model_args[parent]
    if param == "reasoning" and "include" in model_args:
        model_args["include"] = [
            item for item in model_args["include"] if not item.startswith("reasoning.")
        ]
        if not model_args["include"]:
            del model_args["include"]
    return True


def _format_structured_output(
    schema: probatio.Schema, llm_api: llm.APIInstance | None
) -> dict[str, Any]:
    """Format the schema to be compatible with OpenAI API."""
    result: dict[str, Any] = to_openapi(
        schema,
        custom_serializer=(
            llm_api.custom_serializer if llm_api else llm.selector_serializer
        ),
        openapi_version="3.1.0",
    )

    adjust_schema(result)

    return result


def _to_azure_tool_schema(schema: Any) -> dict[str, Any]:
    """Normalize schema to Azure/OpenAI function-tool requirements.

    Azure rejects top-level oneOf/anyOf/allOf/enum/not and requires
    an object at the top level.
    """
    if not isinstance(schema, dict):
        return {"type": "object", "properties": {}}

    normalized = dict(schema)

    # HA tool schemas can be emitted as anyOf(object, null) for optional
    # argument groups. Azure requires a top-level object.
    for combiner in ("anyOf", "oneOf", "allOf"):
        variants = normalized.get(combiner)
        if isinstance(variants, list):
            object_variant = next(
                (
                    variant
                    for variant in variants
                    if isinstance(variant, dict)
                    and (variant.get("type") == "object" or "properties" in variant)
                ),
                None,
            )
            if object_variant is not None:
                normalized = {**normalized, **object_variant}
            normalized.pop(combiner, None)

    normalized.pop("enum", None)
    normalized.pop("not", None)

    if normalized.get("type") != "object":
        normalized["type"] = "object"

    normalized.setdefault("properties", {})
    return normalized


def _format_tool(
    tool: llm.Tool, custom_serializer: Callable[[Any], Any] | None
) -> FunctionToolParam:
    """Format tool specification."""
    return FunctionToolParam(
        type="function",
        name=tool.name,
        parameters=_to_azure_tool_schema(
            to_openapi(
                tool.parameters,
                custom_serializer=custom_serializer,
                openapi_version="3.1.0",
            )
        ),
        description=tool.description,
        strict=False,
    )


def _convert_content_to_param(
    chat_content: Iterable[conversation.Content],
) -> ResponseInputParam:
    """Convert any native chat message for this agent to the native format."""
    messages: ResponseInputParam = []
    reasoning_summary: list[str] = []
    web_search_calls: dict[str, ResponseFunctionWebSearchParam] = {}
    code_interpreter_calls: dict[str, llm.ToolInput] = {}

    for content in chat_content:
        if isinstance(content, conversation.ToolResultContent):
            if (
                content.tool_name == "web_search_call"
                and content.tool_call_id in web_search_calls
            ):
                web_search_call = web_search_calls.pop(content.tool_call_id)
                web_search_call["status"] = content.result.data.get(  # type: ignore[typeddict-item]
                    "status", "completed"
                )
                messages.append(web_search_call)
            elif (
                content.tool_name == "code_interpreter"
                and content.tool_call_id in code_interpreter_calls
            ):
                tool_call = code_interpreter_calls.pop(content.tool_call_id)
                messages.append(
                    ResponseCodeInterpreterToolCallParam(
                        type="code_interpreter_call",
                        id=tool_call.id,
                        code=tool_call.tool_args["code"],
                        container_id=cast(str, content.result.data["container_id"]),
                        outputs=cast(
                            list[CodeInterpreterOutputParam] | None,
                            content.result.data["output"],
                        ),
                        status=content.result.data["status"],  # type: ignore[typeddict-item]
                    )
                )
            else:
                messages.append(
                    FunctionCallOutput(
                        type="function_call_output",
                        call_id=content.tool_call_id,
                        output=json_dumps(
                            {
                                "data": content.result.data,
                                "error": content.result.error,
                            }
                        ),
                    )
                )
            continue

        if content.content:
            role: Literal["user", "assistant", "system", "developer"] = content.role
            if role == "system":
                role = "developer"
            messages.append(
                EasyInputMessageParam(
                    type="message", role=role, content=content.content
                )
            )

        if isinstance(content, conversation.AssistantContent):
            if content.tool_calls:
                for tool_call in content.tool_calls:
                    if (
                        tool_call.external
                        and tool_call.tool_name == "web_search_call"
                        and "action" in tool_call.tool_args
                    ):
                        web_search_calls[tool_call.id] = ResponseFunctionWebSearchParam(
                            type="web_search_call",
                            id=tool_call.id,
                            action=tool_call.tool_args["action"],
                            status="completed",
                        )
                    elif (
                        tool_call.external and tool_call.tool_name == "code_interpreter"
                    ):
                        code_interpreter_calls[tool_call.id] = tool_call
                    else:
                        messages.append(
                            ResponseFunctionToolCallParam(
                                type="function_call",
                                name=tool_call.tool_name,
                                arguments=json_dumps(tool_call.tool_args),
                                call_id=tool_call.id,
                            )
                        )

            if content.thinking_content:
                reasoning_summary.append(content.thinking_content)

            if isinstance(content.native, ResponseReasoningItem):
                reasoning_item = ResponseReasoningItemParam(
                    type="reasoning",
                    id=content.native.id,
                    summary=(
                        [
                            {
                                "type": "summary_text",
                                "text": summary,
                            }
                            for summary in reasoning_summary
                        ]
                        if content.thinking_content
                        else []
                    ),
                )
                if content.native.encrypted_content:
                    reasoning_item["encrypted_content"] = (
                        content.native.encrypted_content
                    )
                messages.append(reasoning_item)
                reasoning_summary = []

    return messages


async def _transform_stream(  # noqa: C901 - This is complex, but better to have it in one place
    chat_log: conversation.ChatLog,
    stream: AsyncStream[ResponseStreamEvent],
    remove_citations: bool = False,
) -> AsyncGenerator[
    conversation.AssistantContentDeltaDict | conversation.ToolResultContentDeltaDict
]:
    """Transform an OpenAI delta stream into HA format."""
    last_summary_index = None
    last_role: Literal["assistant", "tool_result"] | None = None

    # Non-reasoning models don't follow our request to remove citations, so we remove
    # them manually here. They always follow the same pattern: the citation is always
    # in parentheses in Markdown format, the citation is always in a single delta event,
    # and sometimes the closing parenthesis is split into a separate delta event.
    remove_parentheses: bool = False
    citation_regexp = re.compile(r"\(\[([^\]]+)\]\((https?:\/\/[^\)]+)\)")

    async for event in stream:
        LOGGER.debug("Received event: %s", event)

        if isinstance(event, ResponseOutputItemAddedEvent):
            if isinstance(event.item, ResponseFunctionToolCall):
                # OpenAI has tool calls as individual events
                # while HA puts tool calls inside the assistant message.
                # We turn them into individual assistant content for HA
                # to ensure that tools are called as soon as possible.
                yield {"role": "assistant"}
                last_role = "assistant"
                last_summary_index = None
                current_tool_call = event.item
            elif (
                isinstance(event.item, ResponseOutputMessage)
                or (
                    isinstance(event.item, ResponseReasoningItem)
                    and last_summary_index is not None
                )  # Subsequent ResponseReasoningItem
                or last_role != "assistant"
            ):
                yield {"role": "assistant"}
                last_role = "assistant"
                last_summary_index = None
        elif isinstance(event, ResponseOutputItemDoneEvent):
            if isinstance(event.item, ResponseReasoningItem):
                yield {
                    "native": ResponseReasoningItem(
                        type="reasoning",
                        id=event.item.id,
                        summary=[],  # Remove summaries
                        encrypted_content=event.item.encrypted_content,
                    )
                }
                last_summary_index = len(event.item.summary) - 1
            elif isinstance(event.item, ResponseCodeInterpreterToolCall):
                yield {
                    "tool_calls": [
                        llm.ToolInput(
                            id=event.item.id,
                            tool_name="code_interpreter",
                            tool_args={"code": event.item.code},
                            external=True,
                        )
                    ]
                }
                yield {
                    "role": "tool_result",
                    "tool_call_id": event.item.id,
                    "tool_name": "code_interpreter",
                    "result": llm.ToolResult(
                        data={
                            "container_id": event.item.container_id,
                            "output": (
                                [output.to_dict() for output in event.item.outputs]  # type: ignore[misc]
                                if event.item.outputs is not None
                                else None
                            ),
                            "status": event.item.status,
                        },
                        error=event.item.status == "failed",
                    ),
                }
                last_role = "tool_result"
            elif isinstance(event.item, ResponseFunctionWebSearch):
                yield {
                    "tool_calls": [
                        llm.ToolInput(
                            id=event.item.id,
                            tool_name="web_search_call",
                            tool_args={
                                "action": event.item.action.to_dict()
                                if event.item.action is not None
                                else None,
                            },
                            external=True,
                        )
                    ]
                }
                yield {
                    "role": "tool_result",
                    "tool_call_id": event.item.id,
                    "tool_name": "web_search_call",
                    "result": llm.ToolResult(
                        data={"status": event.item.status},
                        error=event.item.status == "failed",
                    ),
                }
                last_role = "tool_result"
        elif isinstance(event, ResponseTextDeltaEvent):
            data = event.delta
            if remove_parentheses:
                data = data.removeprefix(")")
                remove_parentheses = False
            elif remove_citations and (match := citation_regexp.search(data)):
                match_start, match_end = match.span()
                # remove leading space if any
                if data[match_start - 1 : match_start] == " ":
                    match_start -= 1
                # remove closing parenthesis:
                if data[match_end : match_end + 1] == ")":
                    match_end += 1
                else:
                    remove_parentheses = True
                data = data[:match_start] + data[match_end:]
            if data:
                yield {"content": data}
        elif isinstance(event, ResponseReasoningSummaryTextDeltaEvent):
            # OpenAI can output several reasoning summaries
            # in a single ResponseReasoningItem. We split them as separate
            # AssistantContent messages. Only last of them will have
            # the reasoning `native` field set.
            if (
                last_summary_index is not None
                and event.summary_index != last_summary_index
            ):
                yield {"role": "assistant"}
                last_role = "assistant"
            last_summary_index = event.summary_index
            yield {"thinking_content": event.delta}
        elif isinstance(event, ResponseFunctionCallArgumentsDeltaEvent):
            current_tool_call.arguments += event.delta
        elif isinstance(event, ResponseFunctionCallArgumentsDoneEvent):
            current_tool_call.status = "completed"
            yield {
                "tool_calls": [
                    llm.ToolInput(
                        id=current_tool_call.call_id,
                        tool_name=current_tool_call.name,
                        tool_args=json.loads(current_tool_call.arguments),
                    )
                ]
            }
        elif isinstance(event, ResponseCompletedEvent):
            if (
                event.response.output
                and isinstance(
                    message := event.response.output[-1], ResponseOutputMessage
                )
                and message.status == "completed"
                and message.content
                and all(
                    part.type == "output_text" and part.text == ""
                    for part in message.content
                )
            ):
                yield {"content": ""}
            if event.response.usage is not None:
                chat_log.async_trace(
                    {
                        "stats": {
                            "input_tokens": event.response.usage.input_tokens,
                            "output_tokens": event.response.usage.output_tokens,
                        }
                    }
                )
        elif isinstance(event, ResponseIncompleteEvent):
            if event.response.usage is not None:
                chat_log.async_trace(
                    {
                        "stats": {
                            "input_tokens": event.response.usage.input_tokens,
                            "output_tokens": event.response.usage.output_tokens,
                        }
                    }
                )

            if (
                event.response.incomplete_details
                and event.response.incomplete_details.reason
            ):
                reason: str = event.response.incomplete_details.reason
            else:
                reason = "unknown reason"

            if reason == "max_output_tokens":
                reason = "max output tokens reached"
            elif reason == "content_filter":
                reason = "content filter triggered"

            raise HomeAssistantError(f"Azure OpenAI response incomplete: {reason}")
        elif isinstance(event, ResponseFailedEvent):
            if event.response.usage is not None:
                chat_log.async_trace(
                    {
                        "stats": {
                            "input_tokens": event.response.usage.input_tokens,
                            "output_tokens": event.response.usage.output_tokens,
                        }
                    }
                )
            reason = "unknown reason"
            if event.response.error is not None:
                reason = event.response.error.message
            raise HomeAssistantError(f"Azure OpenAI response failed: {reason}")
        elif isinstance(event, ResponseErrorEvent):
            raise HomeAssistantError(f"Azure OpenAI response error: {event.message}")


class AzureOpenAIBaseLLMEntity(Entity):
    """Azure OpenAI base LLM entity."""

    _attr_has_entity_name = True
    _attr_name: str | None = None

    def __init__(self, entry: OpenAIConfigEntry, subentry: ConfigSubentry) -> None:
        """Initialize the entity."""
        self.entry = entry
        self.subentry = subentry
        self._attr_unique_id = subentry.subentry_id
        self._attr_device_info = dr.DeviceInfo(
            identifiers={(DOMAIN, subentry.subentry_id)},
            name=subentry.title,
            manufacturer="Azure OpenAI",
            model=subentry.data.get(
                CONF_IMAGE_MODEL
                if subentry.subentry_type == "ai_task_image"
                else CONF_CHAT_MODEL,
                RECOMMENDED_CHAT_MODEL
                if subentry.subentry_type != "stt"
                else RECOMMENDED_STT_MODEL,
            ),
            entry_type=dr.DeviceEntryType.SERVICE,
        )
        self._unsupported_params: set[str] = set()

    def _deployment_issue_id(self, model_key: str) -> str:
        """Return the repair issue ID of one of the service's deployments."""
        return f"deployment_unavailable_{self.subentry.subentry_id}_{model_key}"

    @callback
    def _async_handle_request_error(
        self, err: openai.OpenAIError, model_key: str, deployment: str
    ) -> None:
        """Start reauth or raise a repair issue when the user can fix the error."""
        if isinstance(err, openai.AuthenticationError):
            # The key was rotated or the sign-in revoked since setup
            self.entry.async_start_reauth(self.hass)
            return
        if isinstance(err, openai.APIStatusError) and err.status_code == 410:
            # Azure answers 410 Gone once the deployment's model is retired
            translation_key = "deployment_retired"
        elif isinstance(err, openai.NotFoundError) and err.code == "DeploymentNotFound":
            translation_key = "deployment_not_found"
        else:
            return
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            self._deployment_issue_id(model_key),
            config_entry_id=self.entry.entry_id,
            config_subentry_id=self.subentry.subentry_id,
            is_fixable=False,
            learn_more_url=_RETIREMENT_SCHEDULE_URL
            if translation_key == "deployment_retired"
            else None,
            severity=ir.IssueSeverity.ERROR,
            translation_key=translation_key,
            translation_placeholders={
                "service": self.subentry.title,
                "deployment": deployment,
            },
        )

    @callback
    def _async_request_succeeded(self, model_key: str) -> None:
        """Remove the repair issue of a deployment that works again."""
        ir.async_delete_issue(self.hass, DOMAIN, self._deployment_issue_id(model_key))

    async def _async_create_response(
        self, model_args: ResponseCreateParamsStreaming
    ) -> AsyncStream[ResponseStreamEvent]:
        """Create a response, dropping optional parameters the deployment rejects."""
        args = cast(dict[str, Any], model_args)
        for param in self._unsupported_params:
            _remove_request_param(args, param)

        while True:
            try:
                stream = await self.entry.runtime_data.responses.create(**model_args)
            except openai.BadRequestError as err:
                param = _unsupported_request_param(err)
                if param is None or not _remove_request_param(args, param):
                    raise
                LOGGER.warning(
                    "Deployment `%s` does not support `%s`, retrying without it",
                    model_args["model"],
                    param,
                )
                self._unsupported_params.add(param)
            except openai.OpenAIError as err:
                self._async_handle_request_error(
                    err, CONF_CHAT_MODEL, model_args["model"]
                )
                raise
            else:
                self._async_request_succeeded(CONF_CHAT_MODEL)
                return stream

    async def _async_handle_chat_log(  # noqa: C901
        self,
        chat_log: conversation.ChatLog,
        structure_name: str | None = None,
        structure: probatio.Schema | None = None,
        max_iterations: int = MAX_TOOL_ITERATIONS,
    ) -> None:
        """Generate an answer for the chat log."""
        options = self.subentry.data

        messages = _convert_content_to_param(chat_log.content)

        model_args = ResponseCreateParamsStreaming(
            model=options.get(CONF_CHAT_MODEL, RECOMMENDED_CHAT_MODEL),
            input=messages,
            max_output_tokens=options.get(CONF_MAX_TOKENS, RECOMMENDED_MAX_TOKENS),
            safety_identifier=chat_log.conversation_id,
            prompt_cache_key=self.subentry.subentry_id,
            store=options.get(CONF_STORE_RESPONSES, RECOMMENDED_STORE_RESPONSES),
            stream=True,
        )
        model_name = options.get(CONF_MODEL_NAME, model_args["model"])

        reasoning: Reasoning | None = None
        if model_name.startswith(("o", "gpt-5", "gpt-6")):
            reasoning = {
                "effort": options.get(
                    CONF_REASONING_EFFORT,
                    get_recommended_reasoning_effort(model_name),
                )
                if not model_name.startswith("gpt-5-pro")
                else "high",  # GPT-5 pro only supports reasoning.effort: high
            }

            reasoning_summary = options.get(
                CONF_REASONING_SUMMARY, RECOMMENDED_REASONING_SUMMARY
            )
            if reasoning_summary != "off":
                reasoning["summary"] = reasoning_summary

            if options.get(CONF_PRO_MODE, RECOMMENDED_PRO_MODE):
                reasoning["mode"] = "pro"

            model_args["reasoning"] = reasoning
            # Azure needs the encrypted reasoning to continue without stored responses
            model_args["include"] = ["reasoning.encrypted_content"]

        if options.get(
            CONF_SEND_SAMPLING_PARAMETERS, RECOMMENDED_SEND_SAMPLING_PARAMETERS
        ) and (reasoning is None or reasoning["effort"] == "none"):
            model_args["top_p"] = options.get(CONF_TOP_P, RECOMMENDED_TOP_P)
            model_args["temperature"] = options.get(
                CONF_TEMPERATURE, RECOMMENDED_TEMPERATURE
            )

        if model_name.startswith(("gpt-5", "gpt-6")):
            model_args["text"] = {
                "verbosity": options.get(CONF_VERBOSITY, RECOMMENDED_VERBOSITY)
            }

        tools: list[ToolParam] = []
        if chat_log.llm_api:
            tools = [
                _format_tool(tool, chat_log.llm_api.custom_serializer)
                for tool in chat_log.llm_api.tools
            ]

        remove_citations = False
        if options.get(CONF_WEB_SEARCH):
            web_search = WebSearchToolParam(
                type="web_search",
                search_context_size=options.get(
                    CONF_WEB_SEARCH_CONTEXT_SIZE, RECOMMENDED_WEB_SEARCH_CONTEXT_SIZE
                ),
            )
            if options.get(CONF_WEB_SEARCH_USER_LOCATION):
                web_search["user_location"] = UserLocation(
                    type="approximate",
                    city=options.get(CONF_WEB_SEARCH_CITY, ""),
                    region=options.get(CONF_WEB_SEARCH_REGION, ""),
                    country=options.get(CONF_WEB_SEARCH_COUNTRY, ""),
                    timezone=options.get(CONF_WEB_SEARCH_TIMEZONE, ""),
                )
            if not options.get(
                CONF_WEB_SEARCH_INLINE_CITATIONS,
                RECOMMENDED_WEB_SEARCH_INLINE_CITATIONS,
            ):
                system_message = cast(EasyInputMessageParam, messages[0])
                content = system_message["content"]
                if isinstance(content, str):
                    system_message["content"] = [
                        ResponseInputTextParam(type="input_text", text=content)
                    ]
                system_message["content"].append(  # type: ignore[union-attr]
                    ResponseInputTextParam(
                        type="input_text",
                        text="When doing a web search, do not include source citations",
                    )
                )

                if not model_name.startswith("o"):
                    # o-series models handle this correctly with just a prompt
                    remove_citations = True

            tools.append(web_search)

        if options.get(CONF_CODE_INTERPRETER):
            tools.append(
                CodeInterpreter(
                    type="code_interpreter",
                    container=CodeInterpreterContainerCodeInterpreterToolAuto(
                        type="auto"
                    ),
                )
            )
            model_args.setdefault("include", []).append("code_interpreter_call.outputs")  # type: ignore[union-attr]

        if tools:
            model_args["tools"] = tools

        last_content = chat_log.content[-1]

        # Handle attachments by adding them to the last user message
        if last_content.role == "user" and last_content.attachments:
            files = await async_prepare_files_for_prompt(
                self.hass,
                [(a.path, a.mime_type) for a in last_content.attachments],
            )
            last_message = messages[-1]
            assert (
                last_message["type"] == "message"
                and last_message["role"] == "user"
                and isinstance(last_message["content"], str)
            )
            last_message["content"] = [
                {"type": "input_text", "text": last_message["content"]},
                *files,
            ]

        if structure and structure_name:
            model_args.setdefault("text", {})["format"] = {
                "type": "json_schema",
                "name": slugify(structure_name),
                "schema": _format_structured_output(structure, chat_log.llm_api),
                "strict": True,
            }

        # To prevent infinite loops, we limit the number of iterations
        for _iteration in range(max_iterations):
            try:
                stream = await self._async_create_response(model_args)

                content_stream = chat_log.async_add_delta_content_stream(
                    self.entity_id,
                    _transform_stream(chat_log, stream, remove_citations),
                )
                messages.extend(
                    _convert_content_to_param(
                        [content async for content in content_stream]
                    )
                )
            except openai.RateLimitError as err:
                LOGGER.error("Rate limited by Azure OpenAI: %s", err)
                raise HomeAssistantError("Rate limited by Azure OpenAI") from err
            except openai.OpenAIError as err:
                if (
                    isinstance(err, openai.BadRequestError)
                    and err.code == "content_filter"
                ):
                    LOGGER.error("Azure OpenAI content filter triggered: %s", err)
                    raise HomeAssistantError(
                        "Azure OpenAI content filter triggered"
                    ) from err
                LOGGER.error("Error talking to Azure OpenAI: %s", err)
                raise HomeAssistantError("Error talking to Azure OpenAI") from err

            if not chat_log.unresponded_tool_results:
                break


async def async_prepare_files_for_prompt(
    hass: HomeAssistant, files: list[tuple[Path, str | None]]
) -> ResponseInputMessageContentListParam:
    """Append files to a prompt.

    Caller needs to ensure that the files are allowed.
    """

    def append_files_to_content() -> ResponseInputMessageContentListParam:
        content: ResponseInputMessageContentListParam = []

        for file_path, mime_type in files:
            if not file_path.exists():
                raise HomeAssistantError(f"`{file_path}` does not exist")

            if mime_type is None:
                mime_type = guess_file_type(file_path)[0]

            if not mime_type or not mime_type.startswith(("image/", "application/pdf")):
                raise HomeAssistantError(
                    "Only images and PDF are supported by the Azure OpenAI API,"
                    f"`{file_path}` is not an image file or PDF"
                )

            base64_file = base64.b64encode(file_path.read_bytes()).decode("utf-8")

            if mime_type.startswith("image/"):
                content.append(
                    ResponseInputImageParam(
                        type="input_image",
                        image_url=f"data:{mime_type};base64,{base64_file}",
                        detail="auto",
                    )
                )
            elif mime_type.startswith("application/pdf"):
                content.append(
                    ResponseInputFileParam(
                        type="input_file",
                        filename=str(file_path),
                        file_data=f"data:{mime_type};base64,{base64_file}",
                    )
                )

        return content

    return await hass.async_add_executor_job(append_files_to_content)
