# -*- coding: utf-8 -*-
"""The unified agent class in AgentScope library."""
import asyncio
import collections
from datetime import datetime
import inspect
import json
import re
import uuid
import warnings
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from asyncio import Queue
from copy import deepcopy
from typing import (
    Any,
    AsyncGenerator,
    Sequence,
    Literal,
    List,
    TYPE_CHECKING,
)

import jsonschema

from ._config import ContextConfig, InjectionConfig, ModelConfig, ReActConfig
from ..state import AgentState
from ._utils import _ToolCallBatch
from .._logging import logger
from .._utils._common import _json_loads_with_repair
from ..event import (
    AgentEvent,
    CustomEvent,
    ModelCallEndEvent,
    ModelCallStartEvent,
    HintBlockEvent,
    ReplyEndEvent,
    ReplyStartEvent,
    TextBlockDeltaEvent,
    TextBlockEndEvent,
    TextBlockStartEvent,
    ThinkingBlockDeltaEvent,
    ThinkingBlockEndEvent,
    ThinkingBlockStartEvent,
    ToolCallDeltaEvent,
    ToolCallEndEvent,
    ToolCallStartEvent,
    ToolResultDataDeltaEvent,
    ToolResultEndEvent,
    ToolResultStartEvent,
    ToolResultTextDeltaEvent,
    RequireUserConfirmEvent,
    RequireExternalExecutionEvent,
    ExternalExecutionResultEvent,
      UserInterruptEvent,
    UserConfirmResultEvent,
    DataBlockStartEvent,
    DataBlockDeltaEvent,
    DataBlockEndEvent,
    ExceedMaxItersEvent,
)
from ..exception import AgentOrientedException
from ..model import (
    ChatResponse,
    ChatUsage,
    ChatModelBase,
)
from ..message import (
    Msg,
    AssistantMsg,
    HintBlock,
    SystemMsg,
    UserMsg,
    TextBlock,
    ThinkingBlock,
    ToolCallBlock,
    ToolResultBlock,
    DataBlock,
    Base64Source,
    URLSource,
    ToolCallState,
    ToolResultState,
    Usage,
)
from ..tool import (
    FunctionTool,
    Toolkit,
    ToolChunk,
    ToolChoice,
    ToolResponse,
)
from ..permission import (
    PermissionBehavior,
    PermissionEngine,
    PermissionDecision,
)
from .._offload_protocol import Offloader
from ..types import ReplyFinishedReason

if TYPE_CHECKING:
    from ..middleware import MiddlewareBase
else:
    MiddlewareBase = Any

_COMPRESSION_TOOL_NAME = "CompressContext"
_TOOL_RESULT_PREVIEW_MAX_LINES = 2_000
_TOOL_RESULT_PREVIEW_MAX_BYTES = 50 * 1024
_TOOL_RESULT_TRUNCATION_MARKER = "... output truncated ..."


def _resolve_timezone(timezone: str) -> ZoneInfo:
    """Resolve a configured timezone, defaulting to UTC on invalid input."""
    try:
        return ZoneInfo(timezone)
    except ZoneInfoNotFoundError:
        logger.warning("Unknown timezone %r, falling back to UTC.", timezone)
        return ZoneInfo("UTC")


class _AlwaysAllowedFunctionTool(FunctionTool):
    """FunctionTool variant used for agent-owned internal tools."""

    async def check_permissions(
        self,
        *_args: Any,
        **_kwargs: Any,
    ) -> PermissionDecision:
        """Allow the agent's own internal tool without extra confirmation."""
        return PermissionDecision(
            behavior=PermissionBehavior.ALLOW,
            message=f"{self.name} is always allowed.",
        )


def _utf8_take_prefix(text: str, maximum_bytes: int) -> str:
    """Take a UTF-8 safe prefix without splitting a code point."""
    collected: list[str] = []
    used_bytes = 0
    for char in text:
        char_bytes = len(char.encode("utf-8"))
        if used_bytes + char_bytes > maximum_bytes:
            break
        collected.append(char)
        used_bytes += char_bytes
    return "".join(collected)


def _utf8_take_suffix(text: str, maximum_bytes: int) -> str:
    """Take a UTF-8 safe suffix without splitting a code point."""
    collected: list[str] = []
    used_bytes = 0
    for char in reversed(text):
        char_bytes = len(char.encode("utf-8"))
        if used_bytes + char_bytes > maximum_bytes:
            break
        collected.append(char)
        used_bytes += char_bytes
    return "".join(reversed(collected))


def _count_lines(text: str) -> int:
    """Count text lines using newline separators."""
    return text.count("\n") + 1


def _preview_sample(text: str, max_lines: int, max_bytes: int) -> tuple[str, str]:
    """Build a bounded head/tail sample of the input text."""
    lines = text.split("\n")
    head_lines = (max_lines + 1) // 2
    tail_lines = max_lines // 2
    if len(lines) <= max_lines:
        sampled = text
    else:
        sampled = "\n".join(
            [
                lines[:head_lines] and "\n".join(lines[:head_lines]) or "",
                *(["\n".join(lines[-tail_lines:])] if tail_lines > 0 else []),
            ],
        )

    if len(sampled.encode("utf-8")) <= max_bytes:
        if len(lines) <= max_lines:
            return sampled, ""
        return (
            "\n".join(lines[:head_lines]),
            "\n".join(lines[-tail_lines:]) if tail_lines > 0 else "",
        )

    head_bytes = (max_bytes + 1) // 2
    tail_bytes = max_bytes // 2
    return (
        _utf8_take_prefix(sampled, head_bytes),
        _utf8_take_suffix(sampled, tail_bytes),
    )


def _build_bounded_preview(text: str, max_lines: int, max_bytes: int) -> str:
    """Build an opencode-style bounded preview for oversized text."""
    marker_only = "\n".join(
        _utf8_take_prefix(
            _TOOL_RESULT_TRUNCATION_MARKER,
            max_bytes,
        ).split("\n")[:max_lines],
    )
    marker_bytes = len(_TOOL_RESULT_TRUNCATION_MARKER.encode("utf-8"))
    if max_lines <= 4 or max_bytes <= marker_bytes + 4:
        return marker_only

    head, tail = _preview_sample(
        text,
        max_lines - 4,
        max_bytes - marker_bytes - 4,
    )
    if tail:
        return (
            f"{head}\n\n{_TOOL_RESULT_TRUNCATION_MARKER}\n\n{tail}"
        )
    return f"{head}\n\n{_TOOL_RESULT_TRUNCATION_MARKER}"


class Agent:
    """The agent class."""

    def __init__(
        self,
        name: str,
        system_prompt: str,
        model: ChatModelBase,
        toolkit: Toolkit | None = None,
        middlewares: list[MiddlewareBase] | None = None,
        state: AgentState | None = None,
        offloader: Offloader | None = None,
        # The agent configurations
        model_config: ModelConfig | None = None,
        context_config: ContextConfig | None = None,
        react_config: ReActConfig | None = None,
        injection_config: InjectionConfig | None = None,
    ) -> None:
        """Initialize the agent class in AgentScope.

        Args:
            name (`str`):
                The agent identifier.
            system_prompt (`str`):
                The agent's system prompt. Additional instructions may be
                appended to it dynamically during operation.
            model (`ChatModelBase`):
                The chat model/llm used for this agent.
            toolkit (`Toolkit | None`, optional):
                The toolkit used for registering tools, MCPs and skills as the
                sole source.
            middlewares (`list[MiddlewareBase] | None`):
                Middlewares applied to the agent to modify its behavior
                without altering its source code. Supported hook points
                include: reply, reasoning, acting, model call, and system
                prompt retrieval.
            state (`AgentState`):
                The agent state. A new state will be created if not provided.
            offloader (`Offloader | None`, optional):
                The context offloader. If provided, the compressed context and
                tool result will be offloaded.
            model_config (`ModelConfig`):
                The additional chat model configuration including fallback
                model and retries.
            context_config (`CompressionConfig`):
                The context config for context compression and tool result
                compression.
            react_config (`ReActConfig`):
                The config for the reasoning-acting loop.
            injection_config (`InjectionConfig | None`, optional):
                The runtime-state injection config, which controls how the
                time, task state and context usage are injected into the
                context to help the agent better reason and act.
        """
        self.name = name
        self._system_prompt = system_prompt
        self.model = model
        self.state = state or AgentState()

        self.model_config = model_config or ModelConfig()
        self.context_config = context_config or ContextConfig()
        self.react_config = react_config or ReActConfig()
        self.injection_config = injection_config or InjectionConfig()
        if self.injection_config.context_buffer_ratio is not None:
            warnings.warn(
                "The 'context_buffer_ratio' of the injection config is "
                "deprecated, set it in the context config instead.",
                DeprecationWarning,
                stacklevel=2,
            )
            self.context_config.context_buffer_ratio = (
                self.injection_config.context_buffer_ratio
            )
        self._validate_configs()

        # The permission engine
        self._engine = PermissionEngine(self.state.permission_context)

        # The offloader/workspace
        self.offloader = offloader

        # ====================================================================
        # The Tool-related logics
        # ====================================================================
        self.toolkit = toolkit or Toolkit()
        self._compression_tool = _AlwaysAllowedFunctionTool(
            self._compress_context_tool,
            name=_COMPRESSION_TOOL_NAME,
            is_concurrency_safe=False,
        )

        # ====================================================================
        # The Middleware-related attributes
        # ====================================================================
        # Filter middlewares by implemented hooks (only once)
        middlewares = middlewares or []
        self._reply_middlewares = [
            _ for _ in middlewares if _.is_implemented("on_reply")
        ]
        self._reasoning_middlewares = [
            _ for _ in middlewares if _.is_implemented("on_reasoning")
        ]
        self._check_permission_middlewares = [
            _ for _ in middlewares if _.is_implemented("on_check_permission")
        ]
        self._acting_middlewares = [
            _ for _ in middlewares if _.is_implemented("on_acting")
        ]
        self._model_call_middlewares = [
            _ for _ in middlewares if _.is_implemented("on_model_call")
        ]
        self._system_prompt_middlewares = [
            _ for _ in middlewares if _.is_implemented("on_system_prompt")
        ]
        self._compress_context_middlewares = [
            _ for _ in middlewares if _.is_implemented("on_compress_context")
        ]

    def _validate_configs(self) -> None:
        """Validate cross-config constraints before the agent starts."""
        if (
            self.context_config.reserve_ratio
            >= self.context_config.trigger_ratio
        ):
            raise ValueError(
                "The 'reserve_ratio' of the context config must be smaller "
                "than its 'trigger_ratio', got "
                f"{self.context_config.reserve_ratio} and "
                f"{self.context_config.trigger_ratio}.",
            )

        if (
            self.injection_config.inject_runtime_state
            or self.context_config.compression_tool_enabled
        ) and (
            self.context_config.context_buffer_ratio
            >= self.context_config.trigger_ratio
        ):
            raise ValueError(
                "The 'context_buffer_ratio' of the context config must be "
                "smaller than its 'trigger_ratio', got "
                f"{self.context_config.context_buffer_ratio} and "
                f"{self.context_config.trigger_ratio}.",
            )

    # =======================================================================
    # Agent public methods
    # =======================================================================

    async def reply_stream(
        self,
        inputs: Msg
        | list[Msg]
        | UserConfirmResultEvent
        | ExternalExecutionResultEvent
          | UserInterruptEvent
        | None = None,
    ) -> AsyncGenerator[AgentEvent, None]:
        """Reply to the given inputs and stream agent events.


        **NOTE**:

        - If requiring outside interaction for multiple tool calls and only
         receive partial confirmation or execution results, the agent won't
         re-send the requiring events for the unconfirmed or unexecuted tool
         calls.
        """
        try:
            async for chunk in self._reply(inputs=inputs):
                if not isinstance(chunk, Msg):
                    yield chunk
        finally:
            pass

    async def reply(
        self,
        inputs: Msg
        | list[Msg]
        | UserConfirmResultEvent
        | ExternalExecutionResultEvent
          | UserInterruptEvent
        | None = None,
    ) -> Msg:
        """Reply to the given inputs, consuming all streamed events.

        Args:
            inputs (`Msg | list[Msg] | UserConfirmResultEvent | \
              ExternalExecutionResultEvent | UserInterruptEvent | None`, \
            optional):
                The inputs that trigger this reply. It can be:

                - a single `Msg` or a list of `Msg` objects to start a new
                  reply,
                - a `UserConfirmResultEvent` or
                  `ExternalExecutionResultEvent` or
                  `UserInterruptEvent` to continue from the
                  outside interaction required by the previous reply,
                - `None` if there is nothing new to feed in (e.g. just
                  continue from the current state).

        Returns:
            `Msg`:
                A final reply message.
        """
        try:
            final_msg: Msg | None = None
            async for evt_or_msg in self._reply(inputs=inputs):
                if isinstance(evt_or_msg, Msg):
                    final_msg = evt_or_msg
            if final_msg is None:
                raise RuntimeError("Agent did not produce a final message.")
            return final_msg
        finally:
            pass

    async def observe(self, msgs: Msg | list[Msg] | None = None) -> None:
        """Receive external observation message(s) and save them into
        context."""
        await self._handle_incoming_messages(msgs)

    async def compress_context(
        self,
        context_config: ContextConfig | None = None,
        instructions: HintBlock | None = None,
    ) -> AsyncGenerator[AgentEvent, None]:
        """Compress the agent's context if the token count exceeds the
        threshold and stream display-only events for the current reply.

        Args:
            context_config (`ContextConfig | None`, optional):
                If provided, compress the context with the given context
                config. Otherwise, use the default context config in the
                agent.
            instructions (`HintBlock | None`, optional):
                Optional hints or instructions injected into the compression
                context to guide the summarization behavior.

        Yields:
            `AgentEvent`:
                Display-only tool-call events describing the compression.
                These events are intended for reply-stream persistence and
                UI rendering only; they are not written into
                ``agent.state.context``.
        """
        if not self._compress_context_middlewares:
            async for event in self._compress_context_impl(
                context_config=context_config,
                instructions=instructions,
            ):
                yield event
        else:

            async def execute_chain(
                index: int = 0,
                context_config: ContextConfig | None = context_config,
                instructions: HintBlock | None = instructions,
            ) -> AsyncGenerator[AgentEvent, None]:
                """Execute the compress_context middleware chain."""
                if index >= len(self._compress_context_middlewares):
                    async for event in self._compress_context_impl(
                        context_config=context_config,
                        instructions=instructions,
                    ):
                        yield event
                else:
                    mw = self._compress_context_middlewares[index]
                    input_kwargs = {
                        "context_config": context_config,
                        "instructions": instructions,
                    }

                    async def next_handler(
                        **kwargs: Any,
                    ) -> AsyncGenerator[AgentEvent, None]:
                        async for event in execute_chain(
                            index + 1,
                            **{**input_kwargs, **kwargs},
                        ):
                            yield event

                    async for event in mw.on_compress_context(
                        agent=self,
                        input_kwargs=input_kwargs,
                        next_handler=next_handler,
                    ):
                        yield event

            async for event in execute_chain():
                yield event

    async def _compress_context_impl(
        self,
        context_config: ContextConfig | None = None,
        instructions: HintBlock | None = None,
    ) -> AsyncGenerator[AgentEvent, None]:
        """Compress the agent's context if the token count exceeds the
        threshold and stream display-only events for the reply stream.

        Args:
            context_config (`ContextConfig | None`, optional):
                If provided, compress the context with the given context
                config. Otherwise, use the default context config in the
                agent.
            instructions (`HintBlock | None`, optional):
                Optional hints or instructions injected into the compression
                context to guide the summarization behavior.

        Yields:
            `AgentEvent`:
                Display-only tool-call events for the compression. The events
                are intentionally not saved into ``agent.state.context`` so
                they won't be sent back to the model in later turns.
        """
        cfg: ContextConfig = context_config or self.context_config

        # Count the current tokens
        kwargs = await self._prepare_model_input()
        estimated_tokens = await self.model.count_tokens(**kwargs)

        # Skip if no compression is needed
        threshold = cfg.trigger_ratio * self.model.context_size
        if estimated_tokens < threshold:
            return

        logger.info(
            "[AGENT %s]: Current token count %d exceeds the threshold %d, "
            "activating compression.",
            self.name,
            int(estimated_tokens),
            int(threshold),
        )

        if len(self.state.context) == 0:
            # The system prompt and the summary (if exists) exceeds the
            # threshold, which cannot be compressed, raise the error to the
            # developer!
            suffix = ""
            if self.state.summary:
                suffix = "and the compression summary "
            raise RuntimeError(
                f"The system prompt {suffix}exceed(s) the compression "
                f"threshold ({threshold} tokens), cannot be compressed.",
            )

        await self._limit_context_images(cfg)

        # Split the context into the ones to be compressed, and the others to
        # be reserved
        tools = kwargs.get("tools", [])
        (
            msgs_to_compress,
            msgs_to_reserve,
        ) = await self._split_context_for_compression(
            cfg.reserve_ratio * self.model.context_size,
            tools,
        )

        if len(msgs_to_compress) == 0:
            # The reserve ratio is too large so that although it exceeds the
            # trigger threshold, the context to be compressed is empty
            # Fallback by lowering the reserve ratio to compress more context.
            logger.warning(
                "The reserve ratio %.2f is too large to compress any context."
                "Lower the reserve ratio to 0 as a fallback.",
                cfg.reserve_ratio,
            )
            (
                msgs_to_compress,
                msgs_to_reserve,
            ) = await self._split_context_for_compression(
                0 * self.model.context_size,
                tools,
            )

            # The msgs to be compressed cannot be empty here, unless the
            # system prompt and summary (if any) already exceed the context
            # length, which we have handled before.

        # Prepare the messages to compress
        msgs_system = [
            SystemMsg(
                name="system",
                content=await self._get_system_prompt(),
            ),
        ]
        if self.state.summary:
            msgs_system.append(UserMsg("user", self.state.summary))

        instruction_msgs: list[Msg] = []
        if instructions is not None:
            instruction_msgs.append(
                AssistantMsg(
                    name=self.name,
                    content=[instructions],
                ),
            )

        timezone = self.injection_config.timezone
        now = datetime.now(_resolve_timezone(timezone))
        compression_prompt = cfg.compression_prompt.replace(
            "{current_time}",
            f"{now.strftime(self.injection_config.time_format)} ({timezone})",
        )

        messages = (
            msgs_system
            + msgs_to_compress
            + instruction_msgs
            + [
                UserMsg(name="user", content=compression_prompt),
            ]
        )

        # The compression prompt may exceed the context length, here we mark
        # the overflow by a bool flag
        compression_tool_schema = [
            {
                "type": "function",
                "function": {
                    "name": "generate_structured_output",
                    "description": "Call this function to generate "
                    "structured output required by "
                    "the user.",
                    "parameters": cfg.summary_schema,
                },
            },
        ]
        context_overflow = False
        estimated_compression_tokens = await self.model.count_tokens(
            messages,
            compression_tool_schema,
            conversation_kind=self.state.conversation_kind,
        )
        if estimated_compression_tokens > self.model.context_size:
            logger.warning(
                "The current context length exceeds the model's context "
                "length (%d tokens), the compression maybe failed due to "
                "insufficient reserved context for compression.",
                self.model.context_size,
            )
            context_overflow = True

        tool_call_id = uuid.uuid4().hex
        yield ToolCallStartEvent(
            reply_id=self.state.reply_id,
            tool_call_id=tool_call_id,
            tool_call_name=_COMPRESSION_TOOL_NAME,
        )
        yield ToolCallDeltaEvent(
            reply_id=self.state.reply_id,
            tool_call_id=tool_call_id,
            delta=self._build_context_compression_call_input(
                estimated_tokens=int(estimated_tokens),
                input_tokens=int(estimated_compression_tokens),
                threshold_tokens=int(threshold),
                compressed_message_count=len(msgs_to_compress),
                reserved_message_count=len(msgs_to_reserve),
            ),
        )
        yield ToolCallEndEvent(
            reply_id=self.state.reply_id,
            tool_call_id=tool_call_id,
        )
        yield ToolResultStartEvent(
            reply_id=self.state.reply_id,
            tool_call_id=tool_call_id,
            tool_call_name=_COMPRESSION_TOOL_NAME,
        )

        # Compress the messages
        res = None
        try:
            res = await self.model.generate_structured_output(
                messages=messages,
                structured_model=cfg.summary_schema,
                conversation_kind=self.state.conversation_kind,
            )

        except Exception as error:
            if context_overflow:
                logger.warning(
                    "Failed to compress context, which may be caused by "
                    "insufficient reserved context for compression. "
                    "Trying to compress by removing the oldest context.",
                )
                for i in range(1, len(msgs_to_compress) + 1):
                    messages = (
                        msgs_system
                        + msgs_to_compress[i:]
                        + instruction_msgs
                        + [
                            UserMsg(
                                name="user",
                                content=compression_prompt,
                            ),
                        ]
                    )
                    estimated_compression_tokens = await self.model.count_tokens(
                        messages,
                        compression_tool_schema,
                        conversation_kind=self.state.conversation_kind,
                    )
                    # Considering trigger_ratio <= 0.9, at least reserve 10%
                    # tokens for compression response
                    if (
                        estimated_compression_tokens
                        < self.model.context_size * cfg.trigger_ratio
                    ):
                        break

                try:
                    res = await self.model.generate_structured_output(
                        messages=messages,
                        structured_model=cfg.summary_schema,
                        conversation_kind=self.state.conversation_kind,
                    )
                except Exception as retry_error:
                    error = retry_error

            if res is None:
                if not cfg.compression_fallback_to_truncation:
                    raise error
                logger.warning(
                    "[AGENT %s]: Summary generation failed: %s. Falling back "
                    "to context truncation.",
                    self.name,
                    error,
                )

        if res is not None:
            self.state.summary = cfg.summary_template.format(**res.content)
        elif not self.state.summary:
            self.state.summary = (
                "<system-info>Some earlier messages were truncated for "
                "limited context.</system-info>"
            )

        path: str | None = None
        if self.offloader:
            path = await self.offloader.offload_context(
                self.state.session_id,
                msgs=msgs_to_compress,
            )

            self.state.summary += (
                f"\n<system-reminder>The compressed context is offloaded to "
                f"'{path}', you can refer to it when needed.</system-reminder>"
            )

        await self._clear_unreserved_file_cache(msgs_to_reserve)

        # Update the context
        self.state.context = msgs_to_reserve

        logger.info(
            "[AGENT %s]: The context compression finished.",
            self.name,
        )
        usage = res.usage if res is not None else None
        input_tokens = usage.input_tokens if usage is not None else None
        output_tokens = usage.output_tokens if usage is not None else None
        yield ToolResultTextDeltaEvent(
            reply_id=self.state.reply_id,
            tool_call_id=tool_call_id,
            delta=self._build_context_compression_result_output(
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                summary=self.state.summary,
                offload_path=path if self.offloader else None,
            ),
        )
        yield ToolResultEndEvent(
            reply_id=self.state.reply_id,
            tool_call_id=tool_call_id,
            state=ToolResultState.SUCCESS,
        )

    async def _compress_context_tool(self) -> ToolChunk:
        """Allow the agent to request context compression explicitly."""
        context_config = self.context_config.model_copy(
            update={
                "trigger_ratio": self.context_config.trigger_ratio
                - self.context_config.context_buffer_ratio,
            },
        )
        previous_msg_count = len(self.state.context)
        previous_summary = self.state.summary or ""
        try:
            async for _ in self.compress_context(context_config=context_config):
                pass
        except Exception as error:  # pylint: disable=broad-exception-caught
            return ToolChunk(
                content=[
                    TextBlock(
                        text=f"Context compression failed: {error}",
                    ),
                ],
                state=ToolResultState.ERROR,
            )

        if len(self.state.context) == previous_msg_count:
            summary = (
                "The context is not long enough to compress, so it remains "
                "unchanged."
            )
        else:
            summary = self.state.summary or previous_summary or (
                "Context compressed successfully."
            )

        return ToolChunk(
            content=[
                TextBlock(
                    text=self._build_context_compression_result_output(
                        input_tokens=None,
                        output_tokens=None,
                        summary=summary,
                        offload_path=None,
                    ),
                ),
            ],
            state=ToolResultState.SUCCESS,
        )

    async def _limit_context_images(self, cfg: ContextConfig) -> None:
        """Limit the number of images kept in context."""
        max_image_num = cfg.max_image_num
        if max_image_num < 0:
            return

        def _is_image(block: Any) -> bool:
            return isinstance(block, DataBlock) and block.source.media_type.startswith(
                "image/",
            )

        images: list[tuple[list, int, DataBlock, bool, str]] = []
        for msg in self.state.context:
            for index, block in enumerate(msg.content):
                if _is_image(block):
                    images.append((msg.content, index, block, True, msg.role))
                elif isinstance(block, ToolResultBlock) and isinstance(
                    block.output,
                    list,
                ):
                    for sub_index, sub_block in enumerate(block.output):
                        if _is_image(sub_block):
                            images.append(
                                (
                                    block.output,
                                    sub_index,
                                    sub_block,
                                    False,
                                    msg.role,
                                ),
                            )
                elif isinstance(block, HintBlock) and isinstance(block.hint, list):
                    for sub_index, sub_block in enumerate(block.hint):
                        if _is_image(sub_block):
                            images.append(
                                (
                                    block.hint,
                                    sub_index,
                                    sub_block,
                                    False,
                                    msg.role,
                                ),
                            )

        n_exceed = len(images) - max_image_num
        if n_exceed <= 0:
            return

        replacements: list[tuple[list, int, HintBlock | TextBlock]] = []
        for container, index, block, is_top_level, role in images[:n_exceed]:
            url = ""
            if isinstance(block.source, URLSource):
                url = str(block.source.url)
            elif self.offloader is not None:
                offload_data_block = getattr(self.offloader, "offload_data_block", None)
                if offload_data_block is None:
                    offload_data_block = getattr(
                        self.offloader,
                        "_offload_data_block",
                        None,
                    )
                if offload_data_block is not None:
                    saved_block = await offload_data_block(block)
                    if isinstance(saved_block.source, URLSource):
                        url = str(saved_block.source.url)

            block_name = f"named '{block.name}' " if block.name else ""
            if url:
                text = (
                    f"<system-reminder>The image {block_name}is offloaded into "
                    f"{url}, you can refer to it when needed.</system-reminder>"
                )
            else:
                text = (
                    f"<system-reminder>The image {block_name}is removed to free "
                    "up context space.</system-reminder>"
                )

            if is_top_level and role != "user":
                replacement: HintBlock | TextBlock = HintBlock(hint=text)
            else:
                replacement = TextBlock(text=text)
            replacements.append((container, index, replacement))

        for container, index, replacement in replacements:
            container[index] = replacement

    def _build_context_compression_call_input(
        self,
        *,
        estimated_tokens: int,
        input_tokens: int,
        threshold_tokens: int,
        compressed_message_count: int,
        reserved_message_count: int,
    ) -> str:
        """Build the display payload for the compression pseudo tool call."""
        return json.dumps(
            {
                "estimated_tokens": estimated_tokens,
                "input_tokens": input_tokens,
                "threshold_tokens": threshold_tokens,
                "compressed_message_count": compressed_message_count,
                "reserved_message_count": reserved_message_count,
            },
            ensure_ascii=False,
        )

    def _build_context_compression_result_output(
        self,
        *,
        input_tokens: int | None,
        output_tokens: int | None,
        summary: str,
        offload_path: str | None,
    ) -> str:
        """Build the final display payload for the compression result."""
        return json.dumps(
            {
                "input_tokens": input_tokens,
                "output_tokens": output_tokens,
                "summary": summary,
                "offload_path": offload_path,
            },
            ensure_ascii=False,
        )

    async def _build_context_usage_metadata(self) -> dict[str, Any] | None:
        """Build reply-level context usage metadata for UI display.

        The value reflects the context that would be used for the next model
        call after the current reply has been written back into state.
        """
        max_context_tokens = int(getattr(self.model, "context_size", 0) or 0)
        if max_context_tokens <= 0:
            return None

        try:
            kwargs = await self._prepare_model_input()
            current_tokens = int(await self.model.count_tokens(**kwargs))
        except Exception:
            logger.warning(
                "Failed to calculate context usage for agent %s reply %s.",
                self.name,
                self.state.reply_id,
                exc_info=True,
            )
            return None

        return {
            "context_usage": {
                "current_tokens": current_tokens,
                "max_context_tokens": max_context_tokens,
                "usage_ratio": current_tokens / max_context_tokens,
            },
        }

    async def _finalize_reply_metadata(
        self,
        reply_msg: Msg | None = None,
    ) -> dict[str, Any]:
        """Attach reply-level metadata to the current reply and return it."""
        metadata = await self._build_context_usage_metadata()
        if not metadata:
            return {}

        last_msg = self._get_last_msg()
        if last_msg is not None and last_msg.id == self.state.reply_id:
            last_msg.metadata.update(metadata)

        if reply_msg is not None:
            reply_msg.metadata.update(metadata)

        return metadata

    # ======================================================================
    # Agent core methods, including _reply, _reasoning, _acting, etc.
    # ======================================================================

    async def _reply(
        self,
        inputs: Msg
        | list[Msg]
        | UserConfirmResultEvent
        | ExternalExecutionResultEvent
        | UserInterruptEvent
        | CustomEvent
        | None = None,
    ) -> AsyncGenerator[AgentEvent | Msg, None]:
        """Reply entry point (maybe wrapped by middleware)."""
        if not self._reply_middlewares:
            async for item in self._reply_impl(inputs=inputs):
                yield item
        else:

            async def execute_chain(
                index: int = 0,
                inputs: Msg
                | list[Msg]
                | UserConfirmResultEvent
                | ExternalExecutionResultEvent
                | UserInterruptEvent
                | CustomEvent
                | None = inputs,
            ) -> AsyncGenerator[AgentEvent | Msg, None]:
                if index >= len(self._reply_middlewares):
                    async for item in self._reply_impl(inputs=inputs):
                        yield item
                else:
                    mw = self._reply_middlewares[index]
                    input_kwargs = {"inputs": inputs}

                    async def next_handler(
                        **kwargs: Any,
                    ) -> AsyncGenerator[AgentEvent | Msg, None]:
                        async for item in execute_chain(index + 1, **kwargs):
                            yield item

                    async for item in mw.on_reply(
                        agent=self,
                        input_kwargs=input_kwargs,
                        next_handler=next_handler,
                    ):
                        yield item

            async for item in execute_chain():
                yield item

    async def _reply_impl(
        self,
        inputs: Msg
        | list[Msg]
        | UserConfirmResultEvent
        | ExternalExecutionResultEvent
        | UserInterruptEvent
        | CustomEvent
        | None = None,
    ) -> AsyncGenerator[AgentEvent | Msg, None]:
        """Core reply logic."""
        # Dispatch the unified inputs by type into the legacy local variables
        event: (
            UserConfirmResultEvent
            | ExternalExecutionResultEvent
            | UserInterruptEvent
            | CustomEvent
            | None
        )
        msgs: Msg | list[Msg] | None
        if isinstance(
            inputs,
            (
                UserConfirmResultEvent,
                ExternalExecutionResultEvent,
                UserInterruptEvent,
                CustomEvent,
            ),
        ):
            event = inputs
            msgs = None
        else:
            event = None
            msgs = inputs

        if isinstance(inputs, UserInterruptEvent):
            if self._has_interruptible_tool_calls():
                async for evt in self._handle_incoming_event(inputs):
                    yield evt
                reply_metadata = await self._finalize_reply_metadata()
                end_event = ReplyEndEvent(
                    session_id=self.state.session_id,
                    reply_id=self.state.reply_id,
                    finished_reason=ReplyFinishedReason.INTERRUPTED,
                    metadata=reply_metadata,
                )
                yield end_event
                last_msg = self._get_last_msg()
                if last_msg is not None:
                    last_msg.append_event(end_event)
                    yield last_msg
            return

        # ===================================================================
        # Step 1: Checking agent input:
        #  - if incoming event and agent is waiting for an event
        #  - if event is None and agent is not waiting for an event
        # ===================================================================
        is_awaiting = await self._check_incoming_event(event)

        # ===================================================================
        # Step 2: Handling agent event if applicable
        #  - yield tool result events for the denied tool calls, or
        #  - update the reply state as a new reply process
        # ===================================================================
        if is_awaiting:
            async for evt in self._handle_incoming_event(event):
                yield evt
            if isinstance(event, UserInterruptEvent):
                reply_metadata = await self._finalize_reply_metadata()
                end_event = ReplyEndEvent(
                    session_id=self.state.session_id,
                    reply_id=self.state.reply_id,
                    finished_reason=ReplyFinishedReason.INTERRUPTED,
                    metadata=reply_metadata,
                )
                yield end_event
                last_msg = self._get_last_msg()
                if last_msg is not None:
                    last_msg.append_event(end_event)
                    yield last_msg
                return
        else:
            await self._handle_incoming_messages(msgs)
            # Update the context with the incoming message and state
            self.state.reply_id = uuid.uuid4().hex
            self.state.cur_iter = 0

            yield ReplyStartEvent(
                session_id=self.state.session_id,
                reply_id=self.state.reply_id,
                name=self.name,
            )

        # ===================================================================
        # Step 3: Enter the reasoning-acting loop until reaching max_iters or
        #  no more tool calls to execute
        # ===================================================================
        while self.state.cur_iter < self.react_config.max_iters:
            # ===============================================================
            # Step 3.1:
            # ===============================================================
            action, data = self._check_next_action()
            if action == "exit" and isinstance(data, Msg):
                yield data
                return

            # ===============================================================
            # Step 3.2: Execute reasoning if no more tools to be executed
            # ===============================================================
            if action == "reasoning":
                # Compressed the memory if needed before reasoning
                async for evt in self.compress_context():
                    yield evt
                # Inject runtime state if needed before reasoning
                async for evt in self._inject_runtime_state():
                    yield evt
                # Perform reasoning
                async for evt in self._reasoning():
                    # Exit the loop when no tool calls generated and the reply
                    # message is generated
                    if isinstance(evt, Msg):
                        evt.finished_reason = ReplyFinishedReason.COMPLETED
                        reply_metadata = await self._finalize_reply_metadata(evt)
                        yield ReplyEndEvent(
                            session_id=self.state.session_id,
                            reply_id=self.state.reply_id,
                            finished_reason=ReplyFinishedReason.COMPLETED,
                            metadata=reply_metadata,
                        )
                        yield evt
                        return
                    yield evt

            # ===============================================================
            # Step 3.3: Getting batches of tool calls to be executed
            #  - If not, finish the loop by yielding RunFinishedEvent and exit
            #  - Otherwise, execute by batch and continue the loop
            # ===============================================================
            for batch in await self._batch_tool_calls():
                if batch.type == "sequential":
                    evt_generator = self._execute_sequential_tool_calls(
                        batch.tool_calls,
                    )

                elif batch.type == "concurrent":
                    evt_generator = self._execute_concurrent_tool_calls(
                        batch.tool_calls,
                    )

                else:
                    raise ValueError(
                        f"Invalid batch type: {batch.type}",
                    )

                break_execution = False
                async for evt in evt_generator:
                    yield evt
                    if isinstance(
                        evt,
                        (
                            RequireUserConfirmEvent,
                            RequireExternalExecutionEvent,
                        ),
                    ):
                        break_execution = True

                # If it requires outside interaction stop executing the next
                # batch and wait for outside trigger events
                if break_execution:
                    # Yield a Msg object for outside handling
                    yield AssistantMsg(
                        id=self.state.reply_id,
                        name=self.name,
                        content="Waiting for tool calls to be confirmed or "
                        "executed from outside ...",
                    )

                    return

            # Update the iteration count after each round of reasoning-acting
            runtime_context = self.state.tool_context.runtime_context
            if (
                runtime_context is not None
                and runtime_context.restart_session_requested
            ):
                return
            self.state.cur_iter += 1

        # ===================================================================
        # Step 4: Handling the max iteration executed
        # ===================================================================
        hint_block = HintBlock(
            hint=(
                f"<system-reminder>You have reached the maximum of "
                f"{self.react_config.max_iters} reasoning-acting "
                f"iterations. Summarize the work and findings so far "
                f"and return the final answer as text. Do not call any "
                f"tools.</system-reminder>"
            ),
            source='{"label": "System", "sublabel": "Max Iterations Reached"}',
        )
        current_reply = self._get_last_msg()
        if (
            current_reply is not None
            and current_reply.role == "assistant"
            and current_reply.name == self.name
            and current_reply.id == self.state.reply_id
        ):
            current_reply.content.append(hint_block)
        else:
            self.state.context.append(
                AssistantMsg(
                    id=self.state.reply_id,
                    name=self.name,
                    content=[hint_block],
                ),
            )
        yield HintBlockEvent(
            reply_id=self.state.reply_id,
            block_id=hint_block.id,
            source=hint_block.source,
            hint=hint_block.hint,
        )

        async for evt in self._reasoning(tool_choice=ToolChoice(mode="none")):
            if isinstance(evt, Msg):
                evt.finished_reason = ReplyFinishedReason.EXCEED_MAX_ITERS
                reply_metadata = await self._finalize_reply_metadata(evt)
                yield ExceedMaxItersEvent(
                    reply_id=self.state.reply_id,
                    name=self.name,
                )
                yield ReplyEndEvent(
                    session_id=self.state.session_id,
                    reply_id=self.state.reply_id,
                    finished_reason=ReplyFinishedReason.EXCEED_MAX_ITERS,
                    metadata=reply_metadata,
                )
                yield evt
                return
            yield evt

        logger.warning(
            "Agent %s exceeds the max iteration numbers %d. "
            "Stop the react loop.",
            self.name,
            self.react_config.max_iters,
        )

        final_msg = AssistantMsg(
            id=self.state.reply_id,
            name=self.name,
            content="Executed maximum iterations of reasoning-acting loop "
            "without finishing the task.",
            finished_reason=ReplyFinishedReason.EXCEED_MAX_ITERS,
        )
        reply_metadata = await self._finalize_reply_metadata(final_msg)
        yield ExceedMaxItersEvent(
            reply_id=self.state.reply_id,
            name=self.name,
        )
        yield ReplyEndEvent(
            session_id=self.state.session_id,
            reply_id=self.state.reply_id,
            finished_reason=ReplyFinishedReason.EXCEED_MAX_ITERS,
            metadata=reply_metadata,
        )

        yield final_msg

    async def _reasoning(
        self,
        tool_choice: ToolChoice | None = None,
    ) -> AsyncGenerator[
        ModelCallStartEvent
        | TextBlockStartEvent
        | TextBlockDeltaEvent
        | TextBlockEndEvent
        | ToolCallBlock
        | ToolCallDeltaEvent
        | ToolCallEndEvent
        | ThinkingBlockStartEvent
        | ThinkingBlockDeltaEvent
        | ThinkingBlockEndEvent
        | DataBlockStartEvent
        | DataBlockDeltaEvent
        | DataBlockEndEvent
        | ModelCallEndEvent
        | Msg,
        None,
    ]:
        """Reasoning entry point (maybe wrapped by middleware)."""
        if not self._reasoning_middlewares:
            async for item in self._reasoning_impl(tool_choice=tool_choice):
                yield item
        else:

            async def execute_chain(
                index: int = 0,
                tool_choice: ToolChoice = tool_choice,
            ) -> AsyncGenerator:
                if index >= len(self._reasoning_middlewares):
                    async for item in self._reasoning_impl(
                        tool_choice=tool_choice,
                    ):
                        yield item
                else:
                    mw = self._reasoning_middlewares[index]
                    input_kwargs = {"tool_choice": tool_choice}

                    async def next_handler(**kwargs: Any) -> AsyncGenerator:
                        async for item in execute_chain(index + 1, **kwargs):
                            yield item

                    async for item in mw.on_reasoning(
                        agent=self,
                        input_kwargs=input_kwargs,
                        next_handler=next_handler,
                    ):
                        yield item

            async for item in execute_chain():
                yield item

    async def _reasoning_impl(
        self,
        tool_choice: ToolChoice | None = None,
    ) -> AsyncGenerator[
        ModelCallStartEvent
        | TextBlockStartEvent
        | TextBlockDeltaEvent
        | TextBlockEndEvent
        | ToolCallBlock
        | ToolCallDeltaEvent
        | ToolCallEndEvent
        | ThinkingBlockStartEvent
        | ThinkingBlockDeltaEvent
        | ThinkingBlockEndEvent
        | DataBlockStartEvent
        | DataBlockDeltaEvent
        | DataBlockEndEvent
        | ModelCallEndEvent
        | Msg,
        None,
    ]:
        """Core reasoning logic. Yields chunks with is_last flag."""

        yield ModelCallStartEvent(
            reply_id=self.state.reply_id,
            model_name=self.model.model,
        )

        # Get the input arguments for the chat model, including messages and
        # tools
        kwargs = await self._prepare_model_input()

        # Call the chat model
        res = await self._call_model(
            tool_choice=tool_choice,
            **kwargs,
        )

        block_ids: dict = {
            "text": None,
            "thinking": None,
            "tools": [],
            "data": [],
        }
        completed_response: ChatResponse | None = None

        # Check if res is an async generator (streaming response)
        if inspect.isasyncgen(res):
            async for chunk in res:
                # Save the last chunk with completed response
                if chunk.is_last:
                    completed_response = chunk

                else:
                    # Convert the chunk into events
                    async for evt in self._convert_chat_response_to_event(
                        block_ids,
                        chunk,
                    ):
                        yield evt

        elif isinstance(res, ChatResponse):
            completed_response = res
            async for evt in self._convert_chat_response_to_event(
                block_ids,
                res,
            ):
                yield evt

        # Send the ended events for the remaining active blocks
        if block_ids["text"] is not None:
            yield TextBlockEndEvent(
                reply_id=self.state.reply_id,
                block_id=block_ids["text"],
            )
        if block_ids["thinking"] is not None:
            yield ThinkingBlockEndEvent(
                reply_id=self.state.reply_id,
                block_id=block_ids["thinking"],
            )
        for tool_call_id in block_ids["tools"]:
            yield ToolCallEndEvent(
                reply_id=self.state.reply_id,
                tool_call_id=tool_call_id,
            )
        for data_block_id in block_ids["data"]:
            yield DataBlockEndEvent(
                reply_id=self.state.reply_id,
                block_id=data_block_id,
            )

        # Send the model call ended event with usage if available
        yield ModelCallEndEvent(
            reply_id=self.state.reply_id,
            input_tokens=completed_response.usage.input_tokens
            if completed_response.usage
            else 0,
            output_tokens=completed_response.usage.output_tokens
            if completed_response.usage
            else 0,
        )

        self._save_to_context(
            list(completed_response.content),
            completed_response.usage,
        )

        # If no tool call is generated, return the final message directly
        if not any(
            isinstance(_, ToolCallBlock) for _ in completed_response.content
        ):
            last_ctx = self._get_last_msg()
            final_usage = (
                Usage(
                    input_tokens=last_ctx.usage.input_tokens,
                    output_tokens=last_ctx.usage.output_tokens,
                )
                if last_ctx is not None and last_ctx.usage is not None
                else None
            )
            yield AssistantMsg(
                id=self.state.reply_id,
                name=self.name,
                content=list(completed_response.content),
                usage=final_usage,
            )

    def _get_repeated_tool_error(self) -> tuple[str, int] | None:
        """Detect repeated failures of the same tool call."""
        last_msg = self._get_last_msg()
        if last_msg is None:
            return None

        results = last_msg.get_content_blocks("tool_result")
        if not results or results[-1].state != ToolResultState.ERROR:
            return None

        tool_name = results[-1].name
        streak: list[str] = []
        for result in reversed(results):
            if (
                result.state != ToolResultState.ERROR
                or result.name != tool_name
            ):
                break
            streak.append(result.id)

        limit = self.injection_config.tool_retries_limit
        if len(streak) < limit:
            return None

        inputs = {
            block.id: block.input
            for block in last_msg.get_content_blocks("tool_call")
        }
        normalized_arguments: list[str] = []
        for block_id in streak:
            raw_input = inputs.get(block_id, "")
            try:
                normalized_arguments.append(
                    json.dumps(json.loads(raw_input), sort_keys=True),
                )
            except (TypeError, ValueError):
                normalized_arguments.append(raw_input.strip())

        count = 0
        for value in normalized_arguments:
            if value != normalized_arguments[0]:
                break
            count += 1

        if count < limit:
            return None
        return tool_name, count

    async def _inject_runtime_state(
        self,
    ) -> AsyncGenerator[HintBlockEvent, None]:
        """Inject runtime-state hints into the persistent conversation context."""
        if not self.injection_config.inject_runtime_state:
            return

        injections: dict[str, str] = {}
        now = datetime.now(_resolve_timezone(self.injection_config.timezone))
        injection_source = self.injection_config.injection_source

        task_status: dict[str, int] = collections.defaultdict(int)
        for task in self.state.tasks_context.tasks:
            task_status[task.state] += 1
        has_uncompleted_tasks = (
            task_status["pending"] > 0 or task_status["in_progress"] > 0
        )

        last_time_text: str | None = None
        aware_of_tasks = not has_uncompleted_tasks
        for msg in reversed(self.state.context):
            if last_time_text is not None and aware_of_tasks:
                break
            if msg.role != "assistant":
                continue
            for block in reversed(msg.content):
                if (
                    isinstance(block, HintBlock)
                    and block.source == injection_source
                ):
                    if isinstance(block.hint, str):
                        text = block.hint
                    else:
                        text = "".join(
                            item.text
                            for item in block.hint
                            if isinstance(item, TextBlock)
                        )
                    if last_time_text is None and "<current-time>" in text:
                        last_time_text = text
                    if not aware_of_tasks and "<tasks>" in text:
                        aware_of_tasks = True
                elif (
                    isinstance(block, ToolCallBlock)
                    and block.name in self.injection_config.task_tool_names
                ):
                    aware_of_tasks = True

        inject_time = True
        if last_time_text is not None:
            match = re.search(
                r"<current-time>(.*?)</current-time>",
                last_time_text,
            )
            last_time = None
            if match is not None:
                try:
                    last_time = datetime.strptime(
                        match.group(1).strip(),
                        self.injection_config.time_format,
                    )
                except ValueError:
                    last_time = None

            if last_time is not None:
                if last_time.tzinfo is None:
                    match_tz = re.search(
                        r"<timezone>(.*?)</timezone>",
                        last_time_text,
                    )
                    last_time = last_time.replace(
                        tzinfo=_resolve_timezone(
                            match_tz.group(1).strip()
                            if match_tz
                            else self.injection_config.timezone,
                        ),
                    )
                elapsed_hours = (now - last_time).total_seconds() / 3600
                inject_time = not (
                    0 <= elapsed_hours <= self.injection_config.time_interval
                )

        if inject_time:
            injections["current-time"] = now.strftime(
                self.injection_config.time_format,
            )
            injections["timezone"] = self.injection_config.timezone

        if has_uncompleted_tasks and not aware_of_tasks:
            injections["tasks"] = (
                f"You have {task_status['in_progress']} in-progress tasks "
                f"and {task_status['pending']} pending tasks. "
                "Use `TaskList` to view them if you don't know."
            )

        if self.state.cur_iter == 0:
            kwargs = await self._prepare_model_input()
            input_tokens = await self.model.count_tokens(**kwargs)
            trigger_tokens = int(
                self.context_config.trigger_ratio * self.model.context_size,
            )
            if input_tokens > (
                (
                    self.context_config.trigger_ratio
                    - self.context_config.context_buffer_ratio
                )
                * self.model.context_size
            ):
                hint = (
                    f"Your current context contains {input_tokens} tokens. "
                    f"When reaching {trigger_tokens} tokens, your context "
                    "will be compressed."
                )
                if (
                    self.context_config.compression_tool_enabled
                    and task_status["in_progress"] == 0
                ):
                    hint += (
                        " No task is in progress, so judge by yourself "
                        "whether the context should be compressed now by "
                        f"calling `{_COMPRESSION_TOOL_NAME}`."
                    )
                injections["context-length"] = hint

        repeated_error = self._get_repeated_tool_error()
        if repeated_error is not None:
            tool_name, count = repeated_error
            injections["tool-error"] = (
                self.injection_config.tool_retries_hint
                .replace("{tool_name}", tool_name)
                .replace("{count}", str(count))
            )

        if not injections:
            return

        injections.update(self.injection_config.extra_fields)
        hint_block = HintBlock(
            source=injection_source,
            hint=self.injection_config.template.replace(
                "{runtime_state}",
                "\n".join(f"<{k}>{v}</{k}>" for k, v in injections.items()),
            ),
        )
        self.state.append_context(self.name, [hint_block])
        if self.injection_config.emit_hint_event:
            yield HintBlockEvent(
                reply_id=self.state.reply_id,
                block_id=hint_block.id,
                source=hint_block.source,
                hint=hint_block.hint,
            )

    async def _check_incoming_event(
        self,
          event: UserConfirmResultEvent | ExternalExecutionResultEvent | UserInterruptEvent | None,
    ) -> bool:
        """Check if the agent is waiting for the incoming event, if no, raise
        error.

        Args:
            event (`UserConfirmResultEvent | ExternalExecutionResultEvent \
              | UserInterruptEvent | None`):
                The incoming event to be checked.

        Raises:
            `ValueError`:
                If the agent is not waiting for the incoming event, or the
                event is not valid.

        Returns:
            `bool`:
                If the agent is waiting for the incoming event, that means
                this reply calling continues from the previous one. If not,
                the reply id and iteration count should be updated for the new
                reply.
        """
        awaiting_confirmations = []
        awaiting_external_executions = []

        last_msg = self._get_last_msg()
        if last_msg:
            # ``TOOL_RESULT_START`` persists a running placeholder result
            # before external execution finishes. Only terminal results mean
            # a submitted tool call is no longer awaiting an external reply.
            tool_result_ids = [
                tool_result.id
                for tool_result in last_msg.get_content_blocks("tool_result")
                if tool_result.state != ToolResultState.RUNNING
            ]

            for tool_call in last_msg.get_content_blocks("tool_call"):
                if tool_call.state == ToolCallState.ASKING:
                    awaiting_confirmations.append(tool_call.id)
                elif (
                    tool_call.state == ToolCallState.SUBMITTED
                    and tool_call.id not in tool_result_ids
                ):
                    # submitted but no result yet, i.e. external execution
                    awaiting_external_executions.append(tool_call.id)

        # No incoming event but needed
        if event is None and (
            awaiting_confirmations or awaiting_external_executions
        ):
            raise ValueError(
                f"Agent is waiting for {len(awaiting_confirmations)} tool "
                f"calls and external execution results for "
                f"{len(awaiting_external_executions)} tool calls, "
                f"but received no event.",
            )

        if isinstance(event, UserInterruptEvent):
            return True

        if isinstance(event, CustomEvent):
            if event.name != "restart_session":
                raise ValueError(
                    f"Unsupported custom event for reply continuation: {event.name}",
                )
            if event.value.get("reply_id") != self.state.reply_id:
                raise ValueError(
                    "Received restart_session event for a different reply id.",
                )
            return True

        if isinstance(event, UserConfirmResultEvent):
            if not awaiting_confirmations:
                raise ValueError(
                    f"Agent is not waiting for user confirmation, "
                    f"but received UserConfirmResultEvent: {event}",
                )

            # Given event, required but not match
            extra_ids = set(
                _.tool_call.id for _ in event.confirm_results
            ) - set(awaiting_confirmations)
            if extra_ids:
                raise ValueError(
                    f"Received UserConfirmResultEvent with tool call ids "
                    f"{extra_ids} that are not waiting for confirmation.",
                )

        if isinstance(event, ExternalExecutionResultEvent):
            if not awaiting_external_executions:
                raise ValueError(
                    f"Agent is not waiting for external execution result, "
                    f"but received ExternalExecutionResultEvent: {event}",
                )

            extra_ids = set(_.id for _ in event.execution_results) - set(
                awaiting_external_executions,
            )
            if extra_ids:
                raise ValueError(
                    f"Received ExternalExecutionResultEvent with tool call "
                    f"ids {extra_ids} that are not waiting for external "
                    f"execution results.",
                )

        return event is not None

    async def _handle_incoming_event(
        self,
        event: UserConfirmResultEvent | ExternalExecutionResultEvent | UserInterruptEvent | CustomEvent | None,
    ) -> AsyncGenerator[
        ToolResultStartEvent
        | ToolResultTextDeltaEvent
        | ToolResultDataDeltaEvent
        | ToolResultEndEvent,
        None,
    ]:
        """Handle the incoming event and update the context accordingly.

        Args:
            event (`UserConfirmResultEvent | ExternalExecutionResultEvent \
            | UserInterruptEvent | None`):
                The incoming event to be handled.

        Yields:
            `ToolResultStartEvent \
            | ToolResultTextDeltaEvent \
            | ToolResultDataDeltaEvent \
            | ToolResultEndEvent`:
                The events generated during the handling of the incoming event.
        """
        # Return directly if no event
        if event is None or len(self.state.context) == 0:
            return

        if isinstance(event, CustomEvent):
            return

        if isinstance(event, UserConfirmResultEvent):
            # The confirmed tool calls
            confirmed_tool_calls = {
                _.tool_call.id: _ for _ in event.confirm_results
            }

            # Update the state with the confirmed tool calls
            last_msg = self.state.context[-1]
            for tool_call in last_msg.get_content_blocks("tool_call"):
                if len(confirmed_tool_calls) == 0:
                    break

                if tool_call.id in confirmed_tool_calls:
                    confirmation = confirmed_tool_calls[tool_call.id]
                    if confirmation.confirmed:
                        # Update state and wait for execution in the next step
                        self._update_tool_call_state(
                            tool_call.id,
                            ToolCallState.ALLOWED,
                        )

                        # Update name and  input in case user modification is
                        # allowed
                        tool_call.name = confirmation.tool_call.name
                        tool_call.input = confirmation.tool_call.input

                        # Update the permission rule if accepted
                        if confirmation.rules:
                            for rule in confirmation.rules:
                                self._engine.add_rule(rule)

                    else:
                        # Update the state to deny and handling
                        async for evt in self._handle_error_tool_call(
                            tool_call,
                            message=(
                                "<system-reminder>The execution of tool "
                                f'"{tool_call.name}" is denied by user!'
                                "</system-reminder>"
                            ),
                            state=ToolResultState.DENIED,
                        ):
                            yield evt

                    # Delete for quick lookup and later processing
                    confirmed_tool_calls.pop(tool_call.id)

        elif isinstance(event, ExternalExecutionResultEvent):
            # Directly append the execution results into context
            for tool_result in event.execution_results:
                async for evt in self._convert_tool_chunk_to_event(
                    tool_result.id,
                    tool_result.output,
                ):
                    yield evt

                yield ToolResultEndEvent(
                    reply_id=self.state.reply_id,
                    tool_call_id=tool_result.id,
                    state=tool_result.state,
                    metadata=tool_result.metadata,
                )

                self._save_to_context([tool_result])

                # Update the state according to the execution result state
                self._update_tool_call_state(
                    tool_result.id,
                    ToolCallState.FINISHED,
                )

        elif isinstance(event, UserInterruptEvent):
            last_msg = self.state.context[-1]
            for tool_call in last_msg.get_content_blocks("tool_call"):
                if tool_call.state not in (
                    ToolCallState.ASKING,
                    ToolCallState.SUBMITTED,
                    ToolCallState.PENDING,
                    ToolCallState.ALLOWED,
                ):
                    continue
                async for evt in self._handle_error_tool_call(
                    tool_call,
                    message=(
                        "<system-reminder>The execution of tool "
                        f'"{tool_call.name}" is interrupted by the user. '
                        "Any previously streamed tool output may be partial "
                        "and must not be treated as a complete tool result."
                        "</system-reminder>"
                    ),
                    state=ToolResultState.INTERRUPTED,
                ):
                    yield evt

        return

    async def _handle_incoming_messages(
        self,
        msgs: Msg | list[Msg] | None,
    ) -> None:
        """Check and handle the incoming messages before the reasoning-acting
        loop."""
        if msgs:
            copied_msgs: list = deepcopy(msgs)
            if isinstance(copied_msgs, Msg):
                copied_msgs = [copied_msgs]
            for msg in copied_msgs:
                if (
                    not isinstance(msg, Msg)
                    or msg.role == "system"
                    or msg.has_content_blocks(
                        ["tool_call", "tool_result", "thinking"],
                    )
                ):
                    raise ValueError(
                        f"Invalid message in the input: {msg}. "
                        f"The message should be a Msg object with "
                        f"role 'user' or 'assistant', "
                        f"and should not contain tool calls, "
                        f"tool results or thinking blocks.",
                    )

                self.state.context.append(msg)

    async def _batch_tool_calls(self) -> list[_ToolCallBatch]:
        """Batch the tool calls into a sequence of batches that should be
        executed **sequentially** or **concurrently** according to the tool
        properties `is_concurrency_safe` and `is_read_only`.
        """
        # All tool calls that haven't the corresponding results in the context
        tool_calls = self._get_executable_tool_calls()

        # Batch the tool calls according to whether they can be executed
        # concurrently or not
        batches: list[_ToolCallBatch] = []
        for tool_call in tool_calls:
            tool = await self.toolkit.get_tool(tool_call.name)

            # Treat unregistered or unavailable tools as concurrent tools since
            # it will not generate side effects and be blocked with acting
            if tool is None or tool.is_concurrency_safe:
                if len(batches) == 0 or batches[-1].type != "concurrent":
                    batches.append(
                        _ToolCallBatch(
                            type="concurrent",
                            tool_calls=[tool_call],
                        ),
                    )
                else:
                    batches[-1].tool_calls.append(tool_call)
            else:
                if len(batches) == 0 or batches[-1].type != "sequential":
                    batches.append(
                        _ToolCallBatch(
                            type="sequential",
                            tool_calls=[tool_call],
                        ),
                    )
                else:
                    batches[-1].tool_calls.append(tool_call)

        return batches

    async def _execute_sequential_tool_calls(
        self,
        tool_calls: list[ToolCallBlock],
    ) -> AsyncGenerator[
        RequireUserConfirmEvent
        | RequireExternalExecutionEvent
        | ToolResultStartEvent
        | ToolResultTextDeltaEvent
        | ToolResultDataDeltaEvent
        | ToolResultEndEvent,
        None,
    ]:
        """Execute the given tool calls sequentially and yield the events.

        If "RequireUserConfirmEvent" or "RequireExternalExecutionEvent" is
        yielded during the execution, the execution will be paused in the
        sequential mode and wait for the outside trigger events.

        Args:
            tool_calls (`list[ToolCallBlock]`):
                The tool calls to be executed sequentially.

        Yields:
            `RequireUserConfirmEvent \
            | RequireExternalExecutionEvent \
            | ToolResultStartEvent \
            | ToolResultTextDeltaEvent \
            | ToolResultDataDeltaEvent \
            | ToolResultEndEvent`:
                The events generated during the execution of the tool calls.
        """
        break_execution = False
        for tool_call in tool_calls:
            async for evt in self._execute_tool_call(tool_call):
                yield evt
                if isinstance(
                    evt,
                    (
                        RequireUserConfirmEvent,
                        RequireExternalExecutionEvent,
                    ),
                ):
                    break_execution = True
                    break
            runtime_context = self.state.tool_context.runtime_context
            if (
                runtime_context is not None
                and runtime_context.restart_session_requested
            ):
                break_execution = True
            if break_execution:
                break

    async def _execute_concurrent_tool_calls(
        self,
        tool_calls: list[ToolCallBlock],
    ) -> AsyncGenerator[
        RequireUserConfirmEvent
        | RequireExternalExecutionEvent
        | ToolResultStartEvent
        | ToolResultTextDeltaEvent
        | ToolResultDataDeltaEvent
        | ToolResultEndEvent,
        None,
    ]:
        """Execute the given tool calls concurrently and yield the events.

        All tool calls are executed concurrently. If one or more tool calls
        fail, the remaining ones are **not** cancelled and will run to
        completion. After all tool calls finish, every exception is collected
        and re-raised together as an :py:exc:`ExceptionGroup` so the caller
        can inspect each failure individually.

        The event stream is guaranteed to be complete: the loop exits only
        after a sentinel value placed by the gather task is received, which
        means every ``queue.put`` from every worker has already finished
        before the generator returns.

        Args:
            tool_calls (`list[ToolCallBlock]`):
                The tool calls to be executed concurrently.

        Yields:
            `RequireUserConfirmEvent \
            | RequireExternalExecutionEvent \
            | ToolResultStartEvent \
            | ToolResultTextDeltaEvent \
            | ToolResultDataDeltaEvent \
            | ToolResultEndEvent`:
                The events generated during the execution of the tool calls.

        Raises:
            `ExceptionGroup`:
                Raised after all tool calls finish when one or more of them
                raised an exception. Each individual exception is included in
                the group.
        """
        # A sentinel object that signals all worker tasks have finished and
        # all events have already been put into the queue.
        sentinel = object()

        # Create a queue to collect events from all concurrent workers.
        queue: Queue = Queue()

        async def _run_all() -> list[BaseException | None]:
            """Run all tool calls concurrently and push the sentinel when done.

            Returns:
                `list[BaseException | None]`:
                    One entry per tool call. Each entry is either ``None``
                    (success) or the exception raised by that tool call.
            """
            # return_exceptions=True keeps all tasks running even when some
            # fail, and returns exceptions as values instead of re-raising.
            results = await asyncio.gather(
                *[self._into_queue(tc, queue) for tc in tool_calls],
                return_exceptions=True,
            )
            # The sentinel is placed AFTER gather returns, which guarantees
            # that every queue.put inside _into_queue has already completed.
            await queue.put(sentinel)
            return results  # type: ignore[return-value]

        gather_task = asyncio.create_task(_run_all())

        # Drain the queue until the sentinel is encountered.
        while True:
            event = await queue.get()
            if event is sentinel:
                break
            yield event

        # All tasks are done at this point; collect and re-raise exceptions.
        results = await gather_task
        exceptions = [r for r in results if isinstance(r, Exception)]
        if exceptions:
            raise ExceptionGroup(
                "One or more tool calls raised an exception",
                exceptions,
            )

    async def _into_queue(
        self,
        tool_call: ToolCallBlock,
        queue: Queue,
    ) -> None:
        """Execute a single tool call and forward every event into *queue*.

        Args:
            tool_call (`ToolBlockCall`):
                The tool call to execute.
            queue (`Queue`):
                The shared async queue that collects events from all
                concurrent workers.
        """
        async for evt in self._execute_tool_call(tool_call):
            await queue.put(evt)

    async def _check_permission(
        self,
        tool_call: ToolCallBlock,
        tool: ToolResponse | ToolChunk | Any,
        tool_input: dict[str, Any],
    ) -> PermissionDecision:
        """Run permission checking through the middleware onion.

        The middleware chain receives copies of the tool call and tool input;
        changes to these copies do not alter the eventual tool invocation. A
        call already allowed by user confirmation still traverses the
        middleware chain, but skips re-evaluation by the built-in engine.

        Args:
            tool_call (`ToolCallBlock`):
                The validated tool call metadata.
            tool (`ToolBase`):
                The resolved tool instance.
            tool_input (`dict[str, Any]`):
                The parsed and schema-validated tool input.

        Returns:
            `PermissionDecision`:
                The decision that the agent should consume.
        """
        if not self._check_permission_middlewares:
            return await self._check_permission_impl(
                tool_call,
                tool,
                tool_input,
            )

        tool_call = deepcopy(tool_call)
        tool_input = deepcopy(tool_input)

        async def execute_chain(
            index: int = 0,
            tool_call: ToolCallBlock = tool_call,
            tool: Any = tool,
            tool_input: dict[str, Any] = tool_input,
        ) -> PermissionDecision:
            """Execute the check_permission middleware chain."""
            if index >= len(self._check_permission_middlewares):
                return await self._check_permission_impl(
                    tool_call,
                    tool,
                    tool_input,
                )

            mw = self._check_permission_middlewares[index]
            input_kwargs = {
                "tool_call": tool_call,
                "tool": tool,
                "tool_input": tool_input,
            }

            async def next_handler(**kwargs: Any) -> PermissionDecision:
                return await execute_chain(
                    index + 1,
                    **{**input_kwargs, **kwargs},
                )

            return await mw.on_check_permission(
                agent=self,
                input_kwargs=input_kwargs,
                next_handler=next_handler,
            )

        return await execute_chain()

    async def _check_permission_impl(
        self,
        tool_call: ToolCallBlock,
        tool: Any,
        tool_input: dict[str, Any],
    ) -> PermissionDecision:
        """Resolve permission for one tool call without middleware."""
        if tool_call.state == ToolCallState.ALLOWED:
            return PermissionDecision(
                behavior=PermissionBehavior.ALLOW,
                message="Already allowed by user confirmation.",
            )
        return await self._engine.check_permission(tool, tool_input)

    async def _execute_tool_call(
        self,
        tool_call: ToolCallBlock,
    ) -> AsyncGenerator[
        RequireUserConfirmEvent
        | RequireExternalExecutionEvent
        | ToolResultStartEvent
        | ToolResultTextDeltaEvent
        | ToolResultDataDeltaEvent
        | ToolResultEndEvent,
        None,
    ]:
        """Execute a single tool call with permission checking and context
        management.

        This method handles the full tool call lifecycle: input validation,
        permission checking, event emission, and context writes.  The raw
        tool execution (``toolkit.call_tool``) is delegated to
        :meth:`_acting`, which is the hook point for ``on_acting``
        middleware.

        Args:
            tool_call (`ToolCallBlock`):
                The tool call block to be executed.

        Yields:
            `RequireUserConfirmEvent \
            | RequireExternalExecutionEvent \
            | ToolResultStartEvent \
            | ToolResultTextDeltaEvent \
            | ToolResultDataDeltaEvent \
            | ToolResultEndEvent`:
                The events generated during the tool call execution.
        """
        # ===================================================================
        # Step 1: Check and parse the tool call input:
        #  - if failed, directly return the error message to the agent
        #  - if success, continue to permission checking and tool execution
        # ===================================================================
        try:
            # Check if the tool is available
            tool = await self.toolkit.check_tool_available(
                tool_call.name,
                self.state.tool_context.activated_groups,
            )

            # Try to parse the input with the tool schema
            parsed_input = _json_loads_with_repair(
                tool_call.input,
                tool.input_schema,
            )

            # Validate the parsed input with the tool schema
            # TODO: Maybe some logic to mix the validation error in runtime
            try:
                jsonschema.validate(parsed_input, tool.input_schema)
            except jsonschema.ValidationError as e:
                raise AgentOrientedException(
                    f"Input validation failed for tool '{tool_call.name}': "
                    f"{e.message}",
                ) from e

        # The exceptions that
        #  - cannot found tool
        #  - tool not available
        #  - input parsing failure
        except AgentOrientedException as e:
            async for evt in self._handle_error_tool_call(
                tool_call,
                e.message,
                state=ToolResultState.ERROR,
            ):
                yield evt

            return

        # ===================================================================
        # Step 2: Check permission by toolkit and permission engine
        # ===================================================================
        decision = await self._check_permission(
            tool_call,
            tool,
            parsed_input,
        )

        # ===================================================================
        # Step 3: Handle the permission and execute the tool call if allowed
        # ===================================================================

        # Case 1: Ask for user confirmation if needed
        if decision.behavior in [
            PermissionBehavior.ASK,
            PermissionBehavior.PASSTHROUGH,
        ]:
            # Set the state of the tool call to "ask"
            # **Note** the update must be done before yielding the event
            self._update_tool_call_state(
                tool_call.id,
                ToolCallState.ASKING,
            )

            tool_call.suggested_rules = decision.suggested_rules or []
            yield RequireUserConfirmEvent(
                reply_id=self.state.reply_id,
                tool_calls=[tool_call],
            )
            return

        # Case 2: Denied by the permission system
        if decision.behavior == PermissionBehavior.DENY:
            async for evt in self._handle_error_tool_call(
                tool_call,
                decision.message,
                state=ToolResultState.DENIED,
            ):
                yield evt

            return

        # Case 3: Allowed by the permission system, execute the tool call and
        #  yield the events
        if decision.behavior == PermissionBehavior.ALLOW:
            self._update_tool_call_state(
                tool_call.id,
                ToolCallState.ALLOWED,
            )
            # Send start event
            yield ToolResultStartEvent(
                reply_id=self.state.reply_id,
                tool_call_id=tool_call.id,
                tool_call_name=tool_call.name,
            )
            # Send requiring external execution event if it's an external tool
            if tool.is_external_tool:
                # Update the state to "submitted" BEFORE yielding
                # because the outer loop will break immediately after
                # receiving this event, preventing any code after yield
                # from executing
                self._update_tool_call_state(
                    tool_call.id,
                    ToolCallState.SUBMITTED,
                )
                yield RequireExternalExecutionEvent(
                    reply_id=self.state.reply_id,
                    tool_calls=[tool_call],
                )
                return

            # ================================================================
            # Step 4: Delegate raw execution to _acting (middleware hook point)
            # ================================================================
            async for chunk in self._acting(tool_call):
                # The ToolResponse is the last and completed tool result here
                if isinstance(chunk, ToolResponse):
                    runtime_context = self.state.tool_context.runtime_context
                    if runtime_context is not None and chunk.restart_session:
                        runtime_context.restart_session_requested = True

                    tool_result_block = ToolResultBlock(
                        id=tool_call.id,
                        name=tool_call.name,
                        output=[TextBlock(text=chunk.content)]
                        if isinstance(chunk.content, str)
                        else chunk.content,
                        state=chunk.state,
                        metadata=chunk.metadata,
                    )

                    # ========================================================
                    # Step 5: Truncate the tool result if exceed
                    # ========================================================
                    (
                        reserved_tool_result_block,
                        offload_tool_result_block,
                    ) = await self._split_tool_result_for_compression(
                        tool_result_block,
                    )

                    # If there are oversized merged text blocks, optionally
                    # offload their full text and attach reminders to the
                    # corresponding preview blocks in context.
                    if offload_tool_result_block is not None:
                        offload_paths: dict[str, str] = {}
                        offload_outputs = offload_tool_result_block.output
                        if isinstance(offload_outputs, str):
                            offload_outputs = [TextBlock(text=offload_outputs)]

                        if self.offloader:
                            for block in offload_outputs:
                                if not isinstance(block, TextBlock):
                                    continue
                                path = await self.offloader.offload_tool_result(
                                    self.state.session_id,
                                    ToolResultBlock(
                                        id=tool_call.id,
                                        name=tool_call.name,
                                        output=block.text,
                                        state=chunk.state,
                                    ),
                                )
                                offload_paths[block.id] = path

                        reserved_output = reserved_tool_result_block.output
                        if isinstance(reserved_output, str):
                            reserved_output = [TextBlock(text=reserved_output)]
                            reserved_tool_result_block.output = reserved_output

                        reminder_template = (
                            "\n<<<TRUNCATED>>>\n<system-reminder>The "
                            "complete content has been truncated for "
                            "limited context.{offload_reminder}"
                            "</system-reminder>"
                        )

                        for block in reserved_output:
                            if not isinstance(block, TextBlock):
                                continue
                            if not any(
                                isinstance(offload_block, TextBlock)
                                and offload_block.id == block.id
                                for offload_block in offload_outputs
                            ):
                                continue

                            offload_reminder = ""
                            path = offload_paths.get(block.id)
                            if path is not None:
                                offload_reminder = (
                                    f" You can refer to the file in "
                                    f"'{path}' for the complete content if "
                                    "needed."
                                )

                            block.text += reminder_template.format(
                                offload_reminder=offload_reminder,
                            )

                    self._save_to_context([reserved_tool_result_block])
                    # Ends the tool call lifecycle.
                    self._update_tool_call_state(
                        tool_call.id,
                        ToolCallState.FINISHED,
                    )
                    # The ended event for the tool result
                    yield ToolResultEndEvent(
                        reply_id=self.state.reply_id,
                        tool_call_id=tool_call.id,
                        state=chunk.state,
                        metadata=chunk.metadata,
                    )

                else:
                    # Intermediate ToolChunk — convert to streaming events
                    async for evt in self._convert_tool_chunk_to_event(
                        tool_call.id,
                        chunk.content,
                    ):
                        yield evt

            return

        raise ValueError(
            f"Invalid permission decision behavior: {decision.behavior}",
        )

    async def _acting(
        self,
        tool_call: ToolCallBlock,
    ) -> AsyncGenerator["ToolChunk | ToolResponse", None]:
        """Raw tool execution entry point (maybe wrapped by middleware).

        This method is the hook point for ``on_acting`` middleware.  It
        delegates to :meth:`_acting_impl` which wraps
        ``toolkit.call_tool`` directly.  Permission checking and context
        writes are **not** part of this method — they are handled by
        :meth:`_execute_tool_call` before and after this call.

        Args:
            tool_call (`ToolCallBlock`):
                The tool call block to execute.

        Yields:
            `ToolChunk | ToolResponse`:
                Intermediate :class:`~agentscope.tool.ToolChunk` objects
                followed by a final :class:`~agentscope.tool.ToolResponse`.
        """
        if not self._acting_middlewares:
            async for item in self._acting_impl(tool_call):
                yield item
        else:

            async def execute_chain(
                index: int = 0,
                tool_call: ToolCallBlock = tool_call,
            ) -> AsyncGenerator:
                if index >= len(self._acting_middlewares):
                    async for item in self._acting_impl(tool_call):
                        yield item
                else:
                    mw = self._acting_middlewares[index]
                    input_kwargs = {"tool_call": tool_call}

                    async def next_handler(**kwargs: Any) -> AsyncGenerator:
                        async for item in execute_chain(index + 1, **kwargs):
                            yield item

                    async for item in mw.on_acting(
                        agent=self,
                        input_kwargs=input_kwargs,
                        next_handler=next_handler,
                    ):
                        yield item

            async for item in execute_chain():
                yield item

    async def _acting_impl(
        self,
        tool_call: ToolCallBlock,
    ) -> AsyncGenerator["ToolChunk | ToolResponse", None]:
        """Core tool execution logic.

        Wraps :meth:`~agentscope.tool.Toolkit.call_tool` and yields its
        output unchanged.  Does **not** perform permission checking or
        write to the agent context — those responsibilities belong to
        :meth:`_execute_tool_call`.

        .. note::
            Tools with ``is_state_injected=True`` receive the live
            ``agent.state`` object.  Offloading such tools to a background
            task (via ``on_acting`` middleware) may cause concurrent state
            mutations.  TODO: block background offloading for
            state-injected tools.

        Args:
            tool_call (`ToolCallBlock`):
                The tool call block to execute.

        Yields:
            `ToolChunk | ToolResponse`:
                Intermediate :class:`~agentscope.tool.ToolChunk` objects
                followed by a final :class:`~agentscope.tool.ToolResponse`.
        """
        async for chunk in self.toolkit.call_tool(tool_call, self.state):
            yield chunk

    async def _handle_error_tool_call(
        self,
        tool_call: ToolCallBlock,
        message: str,
        state: ToolResultState,
    ) -> AsyncGenerator[
        ToolResultStartEvent
        | ToolResultTextDeltaEvent
        | ToolResultDataDeltaEvent
        | ToolResultEndEvent,
        None,
    ]:
        """A quick handling for the non-streaming tool results, and ends the
        lifecycle of the tool call by updating its state to "finished".

        Args:
            tool_call (`ToolCallBlock`):
                The tool call block that has errors.
            message (`str`):
                The error message to be returned for the tool call.
            state (`ToolResultState`):
                The state of the tool result, which can be "error", "denied",

        Yields:
            `ToolResultStartEvent \
            | ToolResultTextDeltaEvent \
            | ToolResultDataDeltaEvent \
            | ToolResultEndEvent`:
                The events generated for the error tool call.
        """

        yield ToolResultStartEvent(
            reply_id=self.state.reply_id,
            tool_call_id=tool_call.id,
            tool_call_name=tool_call.name,
        )

        result = ToolChunk(
            content=[TextBlock(text=message)],
            state=state,
        )

        # Return the result directly to the agent
        self._save_to_context(
            [
                ToolResultBlock(
                    id=tool_call.id,
                    name=tool_call.name,
                    output=message,
                    state=state,
                ),
            ],
        )

        async for evt in self._convert_tool_chunk_to_event(
            tool_call.id,
            result.content,
        ):
            yield evt

        yield ToolResultEndEvent(
            reply_id=self.state.reply_id,
            tool_call_id=tool_call.id,
            state=state,
        )

        self._update_tool_call_state(
            tool_call.id,
            ToolCallState.FINISHED,
        )

    # =======================================================================
    # Context management related methods
    # =======================================================================

    async def _split_context_for_compression(
        self,
        to_reserved_tokens: float,
        tools: list[dict],
    ) -> tuple[list[Msg], list[Msg]]:
        """Split context into parts to compress and parts to keep recent.

        Args:
            to_reserved_tokens (`float`):
                The tokens to be reserved.
            tools (`list[dict]`):
                The tools JSON schemas used for token counting.

        Returns:
            `tuple[list[Msg], list[Msg]]`:
                The message objects to be compressed and reserved during
                context compression.
        """

        # The system prompt
        system_msg = [
            SystemMsg(name="system", content=await self._get_system_prompt()),
        ]

        # Append the current summary if exists
        if self.state.summary:
            system_msg.append(
                UserMsg("user", self.state.summary),
            )

        msg_index = len(self.state.context) - 1
        while msg_index >= 0:
            # Count the tokens when msgs after msg_index are reserved
            reserved_tokens = await self.model.count_tokens(
                system_msg + self.state.context[msg_index:],
                tools,
                conversation_kind=self.state.conversation_kind,
            )
            # If reserved tokens exceed the limit
            if reserved_tokens >= to_reserved_tokens:
                break
            msg_index -= 1

        if msg_index < 0:
            return [], deepcopy(self.state.context)

        unfinished_tool_call_ids: set[str] = set()
        last_msg = self._get_last_msg()
        if last_msg is not None:
            finished_ids = {
                block.id for block in last_msg.get_content_blocks("tool_result")
            }
            unfinished_tool_call_ids = {
                block.id
                for block in last_msg.get_content_blocks("tool_call")
                if block.id not in finished_ids
            }

        for index, msg in enumerate(self.state.context[: msg_index + 1]):
            if any(
                block.id in unfinished_tool_call_ids
                for block in msg.get_content_blocks("tool_call")
            ):
                msg_index = index
                break

        # The msgs that won't exceed the reserved token limit
        msgs_to_compress = self.state.context[:msg_index]
        msgs_to_reserve = self.state.context[msg_index + 1 :]
        boundary_msg = self.state.context[msg_index]

        # Handle the boundary Msg
        boundary_msg_to_compress = deepcopy(boundary_msg)
        boundary_msg_to_reserve = deepcopy(boundary_msg)

        attempt_msg = deepcopy(boundary_msg)

        boundary_msg_content = boundary_msg.get_content_blocks()
        block_index = len(boundary_msg_content) - 1
        while block_index >= 0:
            attempt_msg.content = boundary_msg_content[block_index:]

            try_reserved = system_msg + [attempt_msg] + msgs_to_reserve
            reserved_tokens = await self.model.count_tokens(
                try_reserved,
                tools,
                conversation_kind=self.state.conversation_kind,
            )
            if reserved_tokens > to_reserved_tokens:
                break
            block_index -= 1

        unfinished_block_indexes = [
            index
            for index, block in enumerate(boundary_msg_content)
            if isinstance(block, ToolCallBlock)
            and block.id in unfinished_tool_call_ids
        ]
        if unfinished_block_indexes:
            block_index = min(block_index, min(unfinished_block_indexes) - 1)

        while True:
            remain_result_ids = {}
            for i in range(len(boundary_msg_content) - 1, block_index, -1):
                block = boundary_msg_content[i]
                if isinstance(block, ToolResultBlock):
                    remain_result_ids[block.id] = i
                elif isinstance(block, ToolCallBlock):
                    remain_result_ids.pop(block.id, None)

            if not remain_result_ids:
                break

            new_block_index = max(remain_result_ids.values())
            if unfinished_block_indexes and new_block_index >= min(
                unfinished_block_indexes,
            ):
                block_index = (
                    min(
                        index
                        for index, block in enumerate(boundary_msg_content)
                        if isinstance(block, ToolCallBlock)
                        and block.id in remain_result_ids
                    )
                    - 1
                )
            else:
                block_index = new_block_index

        # Split the boundary msg content
        boundary_msg_to_compress.content = boundary_msg_content[
            : block_index + 1
        ]
        boundary_msg_to_reserve.content = boundary_msg_content[
            block_index + 1 :
        ]

        if len(boundary_msg_to_compress.content) > 0:
            msgs_to_compress += [boundary_msg_to_compress]

        if len(boundary_msg_to_reserve.content) > 0:
            msgs_to_reserve = [boundary_msg_to_reserve] + msgs_to_reserve

        return msgs_to_compress, msgs_to_reserve

    async def _clear_unreserved_file_cache(
        self,
        msgs_to_reserve: list[Msg],
    ) -> None:
        """Clean file caches not backed by reserved successful tool results."""
        call_id_to_path: dict[str, str] = {}
        successful_call_ids: set[str] = set()

        reserved_paths: set[str] = set()
        for msg in msgs_to_reserve:
            for block in msg.get_content_blocks("tool_call"):
                if not isinstance(block, ToolCallBlock) or block.name not in {
                    "Read",
                    "Write",
                    "Edit",
                }:
                    continue

                try:
                    tool_input = _json_loads_with_repair(block.input)
                except Exception:  # pylint: disable=broad-exception-caught
                    continue

                file_path = tool_input.get("file_path")
                if isinstance(file_path, str):
                    call_id_to_path[block.id] = file_path

            for block in msg.get_content_blocks("tool_result"):
                if not isinstance(block, ToolResultBlock) or block.name not in {
                    "Read",
                    "Write",
                    "Edit",
                }:
                    continue
                if block.state == ToolResultState.SUCCESS:
                    successful_call_ids.add(block.id)

        for call_id in successful_call_ids:
            file_path = call_id_to_path.get(call_id)
            if file_path is not None:
                reserved_paths.add(file_path)

        await self.state.tool_context.clean_file_cache(
            reserved_file_paths=reserved_paths,
        )

    async def _split_tool_result_for_compression(
        self,
        tool_result: ToolResultBlock,
    ) -> tuple[ToolResultBlock, ToolResultBlock | None]:
        """Split tool results into preview content and optional offload text.

        Args:
            tool_result (`ToolResultBlock`):
                The tool result block.

        Returns:
            `tuple[ToolResultBlock, ToolResultBlock | None]`:
                A tuple containing the tool result kept in context and the
                oversized merged text blocks to offload (if any).
        """
        normalized_output = self._normalize_tool_result_output(
            tool_result.output,
        )
        merged_output = self._merge_consecutive_text_blocks(
            normalized_output,
        )

        reserved_blocks: list[TextBlock | DataBlock] = []
        offload_blocks: list[TextBlock] = []

        for block in merged_output:
            if isinstance(block, DataBlock):
                reserved_blocks.append(block)
                continue

            if self._tool_result_text_within_preview_limit(block.text):
                reserved_blocks.append(block)
                continue

            reserved_blocks.append(
                TextBlock(
                    text=self._build_tool_result_text_preview(block.text),
                    id=block.id,
                ),
            )
            offload_blocks.append(TextBlock(text=block.text, id=block.id))

        if len(offload_blocks) == 0:
            return (
                tool_result.model_copy(update={"output": reserved_blocks}),
                None,
            )

        # Create new ToolResultBlock instances for reserved and offload
        reserved_tool_result = ToolResultBlock(
            id=tool_result.id,
            name=tool_result.name,
            output=reserved_blocks,
            state=tool_result.state,
        )
        offload_tool_result = ToolResultBlock(
            id=tool_result.id,
            name=tool_result.name,
            output=offload_blocks,
            state=tool_result.state,
        )

        return reserved_tool_result, offload_tool_result

    @staticmethod
    def _normalize_tool_result_output(
        output: str | list[TextBlock | DataBlock],
    ) -> list[TextBlock | DataBlock]:
        """Normalize tool result output into content blocks."""
        if isinstance(output, str):
            return [TextBlock(text=output)]
        return [deepcopy(block) for block in output]

    @staticmethod
    def _merge_consecutive_text_blocks(
        blocks: list[TextBlock | DataBlock],
    ) -> list[TextBlock | DataBlock]:
        """Merge consecutive text blocks and preserve DataBlock boundaries."""
        merged_blocks: list[TextBlock | DataBlock] = []
        text_parts: list[str] = []
        text_block_id: str | None = None

        def flush_text() -> None:
            nonlocal text_parts, text_block_id
            if text_block_id is None:
                return
            merged_blocks.append(
                TextBlock(text="".join(text_parts), id=text_block_id),
            )
            text_parts = []
            text_block_id = None

        for block in blocks:
            if isinstance(block, TextBlock):
                if text_block_id is None:
                    text_block_id = block.id
                text_parts.append(block.text)
                continue

            flush_text()
            merged_blocks.append(deepcopy(block))

        flush_text()
        return merged_blocks

    @staticmethod
    def _tool_result_text_within_preview_limit(text: str) -> bool:
        """Return whether the merged tool-result text fits preview limits."""
        return (
            _count_lines(text) <= _TOOL_RESULT_PREVIEW_MAX_LINES
            and len(text.encode("utf-8")) <= _TOOL_RESULT_PREVIEW_MAX_BYTES
        )

    @staticmethod
    def _build_tool_result_text_preview(text: str) -> str:
        """Build the bounded preview for an oversized tool-result text."""
        return _build_bounded_preview(
            text,
            _TOOL_RESULT_PREVIEW_MAX_LINES,
            _TOOL_RESULT_PREVIEW_MAX_BYTES,
        )

    # ======================================================================
    # Agent internal utility methods
    # ======================================================================
    async def _get_system_prompt(self) -> str:
        """Get the system prompt of the agent."""
        prompt = [self._system_prompt]

        # Skill related instructions
        skill_instructions = await self.toolkit.get_skill_instructions(
            self.state.tool_context.activated_groups,
        )
        if skill_instructions:
            prompt.append(skill_instructions)

        # Workspace & offloader instructions
        get_instructions = getattr(self.offloader, "get_instructions", None)
        if callable(get_instructions):
            offload_instructions = await get_instructions()
            if offload_instructions:
                prompt.append(offload_instructions)

        result = "\n".join(prompt)

        # Apply system_prompt middlewares sequentially (transformer pattern)
        for mw in self._system_prompt_middlewares:
            result = await mw.on_system_prompt(self, result)

        return result

    async def _prepare_model_input(self) -> dict[str, Any]:
        """A unified method to prepare the chat model input according to
        the current context.

        Returns:
            `dict[str, Any]`
                The keyword arguments passed to the model.
        """
        # The system prompt
        messages = [
            SystemMsg(name="system", content=await self._get_system_prompt()),
        ]
        # The compressed summary
        if self.state.summary:
            messages.append(
                UserMsg(name="user", content=self.state.summary),
            )
        # The conversation context
        messages.extend(self.state.context)

        if self.context_config.compression_tool_enabled and (
            await self.toolkit.get_tool(_COMPRESSION_TOOL_NAME)
            is not self._compression_tool
        ):
            await self.toolkit.add_tool(self._compression_tool)

        # Get the tools schemas
        tools = await self.toolkit.get_tool_schemas(
            self.state.tool_context.activated_groups,
        )

        return {
            "messages": messages,
            "tools": tools,
            "conversation_kind": self.state.conversation_kind,
        }

    async def _call_model(
        self,
        messages: list[Msg],
        tools: list[dict],
        tool_choice: ToolChoice | None = None,
        conversation_kind: str | None = None,
    ) -> ChatResponse | AsyncGenerator[ChatResponse, None]:
        """Perform model inference with retry logic and middleware support.

        Args:
            messages (`list[Msg]`):
                The input messages to the model.
            tools (`list[dict]`):
                The function schemas of the tools.
            tool_choice (`ToolChoice | None`, optional):
                The tool choice strategy for the model call.

        Returns:
            `ChatResponse | AsyncGenerator[ChatResponse, None]`:
                The model response, which can be a `ChatResponse` for
                non-streaming models, or an async generator yielding
                `ChatResponse` chunks for streaming models.
        """
        models = [self.model]

        # Fallback to the secondary model if the primary model fails after
        # retries
        if self.model_config.fallback_model:
            models.append(self.model_config.fallback_model)

        last_exception = None
        # ``max_retries`` is the number of retries on top of the initial
        # call (mirrors ``ChatModelBase.max_retries``), so total attempts
        # per model is ``max_retries + 1``.
        for index, model in enumerate(models):
            if index > 0:
                logger.info(
                    "Fallback to model '%s'",
                    model.model,
                )

            for attempt in range(self.model_config.max_retries + 1):
                try:
                    # Apply middleware to wrap the actual model() call
                    if not self._model_call_middlewares:
                        return await model(
                            messages=messages,
                            tools=tools,
                            tool_choice=tool_choice,
                            conversation_kind=conversation_kind,
                        )
                    else:
                        # pylint: disable=cell-var-from-loop
                        async def execute_chain(
                            index: int = 0,
                            current_model: ChatModelBase = model,
                            messages: list[Msg] = messages,
                            tools: list[dict] = tools,
                            tool_choice: ToolChoice = tool_choice,
                            conversation_kind: str | None = conversation_kind,
                        ) -> ChatResponse | AsyncGenerator[ChatResponse, None]:
                            """Execute the model chain."""
                            if index >= len(self._model_call_middlewares):
                                return await current_model(
                                    messages=messages,
                                    tools=tools,
                                    tool_choice=tool_choice,
                                    conversation_kind=conversation_kind,
                                )
                            else:
                                mw = self._model_call_middlewares[index]
                                input_kwargs = {
                                    "current_model": current_model,
                                    "messages": messages,
                                    "tools": tools,
                                    "tool_choice": tool_choice,
                                    "conversation_kind": conversation_kind,
                                }

                                async def next_handler(
                                    **kwargs: Any,
                                ) -> (
                                    ChatResponse
                                    | AsyncGenerator[ChatResponse, None]
                                ):
                                    # pylint: disable=cell-var-from-loop
                                    return await execute_chain(
                                        index + 1,
                                        **kwargs,
                                    )

                                return await mw.on_model_call(
                                    agent=self,
                                    input_kwargs=input_kwargs,
                                    next_handler=next_handler,
                                )

                        return await execute_chain()
                except Exception as e:
                    last_exception = e
                    # Only log a "Retrying" message when there's actually a
                    # next attempt left for this model. When ``max_retries=0``
                    # or the last retry has been used, the outer loop either
                    # falls over to the fallback or raises.
                    if attempt < self.model_config.max_retries:
                        logger.warning(
                            "Model %s call failed for agent %s. "
                            "Retrying (%d/%d)...",
                            model.model,
                            self.name,
                            attempt + 1,
                            self.model_config.max_retries,
                        )
                    else:
                        logger.warning(
                            "Model %s exhausted all %d attempt(s) "
                            "for agent %s.",
                            model.model,
                            self.model_config.max_retries + 1,
                            self.name,
                        )

        if last_exception:
            raise last_exception from None

        raise RuntimeError(
            "Model call failed after retries, but no exception was raised.",
        )

    def _update_tool_call_state(
        self,
        tool_call_id: str,
        state: ToolCallState,
    ) -> None:
        """Update the tool call state. This function is to avoid the update
        not reflected in the context due to the shallow copy of the content
        blocks somewhere in the code.

        Args:
            tool_call_id (`str`):
                The tool call id to be updated.
            state (`ToolCallState`):
                The new state of the tool call.
        """
        if len(self.state.context) == 0:
            return
        last_msg = self.state.context[-1]
        if last_msg.role != "assistant" or last_msg.name != self.name:
            return
        for block in last_msg.get_content_blocks():
            if isinstance(block, ToolCallBlock) and block.id == tool_call_id:
                block.state = state
                break

    def _save_to_context(
        self,
        blocks: Sequence[
            TextBlock
            | ThinkingBlock
            | ToolCallBlock
            | ToolResultBlock
            | DataBlock
        ],
        usage: ChatUsage | None = None,
    ) -> None:
        """Save content blocks into the context.

        Newly created :class:`AssistantMsg` uses ``self.state.reply_id`` as
        its id so that one reply corresponds to one message and the message
        id matches the ``reply_id`` carried by streaming events.
        """
        msg_usage = (
            Usage(
                input_tokens=usage.input_tokens,
                output_tokens=usage.output_tokens,
            )
            if usage is not None
            else None
        )

        # Assistant-produced audio (e.g. qwen-omni speaking aloud) is delivered
        # to the user via streaming events; the raw bytes don't belong in
        # conversation memory. Filtering here keeps every downstream walker
        # (formatter, count_tokens, persistence) honest without each having
        # to remember.
        persisted_blocks = [
            b
            for b in blocks
            if not (
                isinstance(b, DataBlock)
                and isinstance(b.source, (Base64Source, URLSource))
                and b.source.media_type.startswith("audio/")
            )
        ]
        if not persisted_blocks and msg_usage is None:
            return

        if len(self.state.context) == 0:
            self.state.context.append(
                AssistantMsg(
                    id=self.state.reply_id,
                    name=self.name,
                    content=persisted_blocks,
                    usage=msg_usage,
                ),
            )
        else:
            last_msg = self.state.context[-1]
            if last_msg.role == "assistant" and last_msg.name == self.name:
                if isinstance(last_msg.content, str):
                    last_msg.content = [TextBlock(text=last_msg.content)]
                last_msg.content.extend(persisted_blocks)
                if msg_usage is not None:
                    if last_msg.usage is None:
                        last_msg.usage = msg_usage
                    else:
                        last_msg.usage.input_tokens += msg_usage.input_tokens
                        last_msg.usage.output_tokens += msg_usage.output_tokens
            else:
                self.state.context.append(
                    AssistantMsg(
                        id=self.state.reply_id,
                        name=self.name,
                        content=persisted_blocks,
                        usage=msg_usage,
                    ),
                )

    def _get_last_msg(self) -> Msg | None:
        """Get the last message in the context that belongs to this agent."""
        if len(self.state.context) == 0:
            return None
        last_msg = self.state.context[-1]
        if last_msg.role == "assistant" and last_msg.name == self.name:
            return last_msg
        return None

    def _has_interruptible_tool_calls(self) -> bool:
        """Return whether the current reply is waiting on tool interaction."""
        last_msg = self._get_last_msg()
        if last_msg is None:
            return False
        return any(
            tool_call.state
            in (
                ToolCallState.ASKING,
                ToolCallState.SUBMITTED,
                ToolCallState.PENDING,
                ToolCallState.ALLOWED,
            )
            for tool_call in last_msg.get_content_blocks("tool_call")
        )

    def _check_next_action(
        self,
    ) -> (
        tuple[Literal["exit"], Msg]
        | tuple[Literal["reasoning"], None]
        | tuple[Literal["acting"], None]
    ):
        """Check the next action for the agent

        Awaiting tool calls:
            The tool calls waiting for the outside events (confirmation or
            external execution results, state = "asking" or "submitted")
        Executable tool calls:
            The tool calls allowed by the incoming confirmation events and
            haven't been executed yet (state = "allowed")

        The next action:

        |                          | Awaiting tool calls          | No awaiting tool call        |
        | ------------------------ | ---------------------------- | ---------------------------- |
        | Executable tool calls    | Acting executable tool calls | Acting executable tool calls |
        | No executable tool calls | Exit the _reply              | Reasoning                    |

        Returns:
            `tuple[Literal["exit"], Msg]`:
                If there is no executable tool call and there are awaiting tool
                calls, which means the agent is waiting for the outside events
                and should not do anything before that, the next action is to
                exit the _reply and wait for the outside events.
            `tuple[Literal["reasoning"], None]`:
                If there is no executable tool call and no awaiting tool call,
                which means the agent has nothing to do in this iteration and
                can continue reasoning for the next step.
            `tuple[Literal["acting"], None]`:
                If there are executable tool calls, which means the agent can
                act by executing the tool calls.
        """  # noqa: E501
        last_msg = self._get_last_msg()
        if last_msg is None:
            return "reasoning", None

        # In case wrong tool call state, first filter with the results
        finished_ids = {
            _.id for _ in last_msg.get_content_blocks("tool_result")
        }
        unfinished_tool_calls = [
            _
            for _ in last_msg.get_content_blocks("tool_call")
            if _.id not in finished_ids
        ]

        # Find if there are executable or awaiting tool calls
        awaiting_tool_calls: list[ToolCallBlock] = []
        executable_tool_calls: list[ToolCallBlock] = []

        confirming_names, asking_names = [], []
        for _ in unfinished_tool_calls:
            if _.state in [ToolCallState.PENDING, ToolCallState.ALLOWED]:
                executable_tool_calls.append(_)

            elif _.state == ToolCallState.ASKING:
                asking_names.append(_.name)
                awaiting_tool_calls.append(_)

            elif _.state == ToolCallState.SUBMITTED:
                confirming_names.append(_.name)
                awaiting_tool_calls.append(_)

        if executable_tool_calls:
            return "acting", None

        if awaiting_tool_calls:
            # Prepare the message
            evt = ["I'm waiting for "]
            if asking_names:
                evt += [
                    f"user confirmation for {len(asking_names)} tool calls",
                ]

            if confirming_names:
                if evt:
                    evt += [", and "]
                evt += [
                    f"external execution results for {len(confirming_names)} "
                    f"tool calls",
                ]

            text = "".join(evt) + "."

            return "exit", AssistantMsg(
                name=self.name,
                content=[TextBlock(text=text)],
            )

        return "reasoning", None

    def _get_executable_tool_calls(self) -> list[ToolCallBlock]:
        """Get tool calls from the last message that to be executed, which
        means we should reserve the tool calls that:

        1. doesn't have results yet, **and**
        2. haven't been submitted for external execution (state != "submitted")
        """
        last_msg = self._get_last_msg()
        if last_msg is None:
            return []

        # The tool results
        result_ids = {_.id for _ in last_msg.get_content_blocks("tool_result")}
        # The tool calls that doesn't have results yet
        tool_calls_wo_results = [
            _
            for _ in last_msg.get_content_blocks("tool_call")
            if _.id not in result_ids
        ]

        # Filter the ones that are "submitted", which already report the
        # external execution requirement
        pending_tool_calls = [
            _
            for _ in tool_calls_wo_results
            if _.state
            in [
                ToolCallState.PENDING,
                ToolCallState.ALLOWED,
            ]
        ]
        return pending_tool_calls

    async def _convert_chat_response_to_event(
        self,
        block_ids: dict,
        chunk: ChatResponse,
    ) -> AsyncGenerator:
        """Convert a ChatResponse chunk into a sequence of agent events. To
        keep the identifiers of the content blocks reasonable, the input
        blocks_ids is used to track the block ids.

        Args:
            block_ids (`dict`):
                The block ids used to track the block generation.
            chunk (`ChatResponse`):
                The chat response chunk to be converted.
        """

        # Classify the content blocks into different types
        text_blocks, thinking_blocks, tool_call_blocks = [], [], []
        data_blocks: list = []
        for block in chunk.content:
            if isinstance(block, TextBlock):
                text_blocks.append(block)
            elif isinstance(block, ThinkingBlock):
                thinking_blocks.append(block)
            elif isinstance(block, ToolCallBlock):
                tool_call_blocks.append(block)
            elif isinstance(block, DataBlock):
                data_blocks.append(block)

        # Handle the text blocks. We only auto-close the open text block
        # when the current chunk has neither text NOR data — a chunk that
        # carries only data (e.g. an omni-style audio PCM delta arriving
        # between two text deltas) must keep the text stream alive so the
        # frontend doesn't fragment one logical text stream into many
        # separate bubbles. A chunk with tool calls (and no text/data)
        # still closes text, which preserves text → tool → text render
        # order via distinct text blocks.
        if text_blocks:
            # If the current chunk has text blocks but no text block id,
            # start with a start event
            if not block_ids.get("text"):
                block_ids["text"] = uuid.uuid4().hex
                yield TextBlockStartEvent(
                    reply_id=self.state.reply_id,
                    block_id=block_ids["text"],
                )
            # Go on using the existing text block id to generate delta events
            yield TextBlockDeltaEvent(
                reply_id=self.state.reply_id,
                block_id=block_ids["text"],
                delta="".join([_.text for _ in text_blocks]),
            )

        elif block_ids.get("text") and not data_blocks:
            yield TextBlockEndEvent(
                reply_id=self.state.reply_id,
                block_id=block_ids["text"],
            )
            block_ids["text"] = None

        # Same reasoning as the text block above — keep the thinking
        # stream open across data-only chunks.
        if thinking_blocks:
            # Generate a new thinking block id and start event
            if not block_ids.get("thinking"):
                block_ids["thinking"] = uuid.uuid4().hex
                yield ThinkingBlockStartEvent(
                    reply_id=self.state.reply_id,
                    block_id=block_ids["thinking"],
                )
            # Generate the thinking delta event with the existing id
            yield ThinkingBlockDeltaEvent(
                reply_id=self.state.reply_id,
                block_id=block_ids["thinking"],
                delta="".join([_.thinking for _ in thinking_blocks]),
            )

        elif block_ids.get("thinking") and not data_blocks:
            yield ThinkingBlockEndEvent(
                reply_id=self.state.reply_id,
                block_id=block_ids["thinking"],
            )
            block_ids["thinking"] = None

        # Handle the tool calls that exist in the current chunk
        for tool_call in tool_call_blocks:
            # Not in previous chunk, start with a start event
            if tool_call.id not in block_ids["tools"]:
                block_ids["tools"].append(tool_call.id)
                yield ToolCallStartEvent(
                    reply_id=self.state.reply_id,
                    tool_call_id=tool_call.id,
                    tool_call_name=tool_call.name,
                )
            yield ToolCallDeltaEvent(
                reply_id=self.state.reply_id,
                tool_call_id=tool_call.id,
                delta=tool_call.input,
            )

        # Handle the tool calls that exist in the previous chunk but not in the
        # current chunk
        finished_ids = set(block_ids["tools"]) - set(
            _.id for _ in tool_call_blocks
        )
        for finished_id in finished_ids:
            yield ToolCallEndEvent(
                reply_id=self.state.reply_id,
                tool_call_id=finished_id,
            )
            block_ids["tools"].remove(finished_id)

        # Handle the data blocks (streaming binary content, e.g. omni audio).
        # Each DataBlock chunk from the model carries a delta payload with a
        # stable block id; we open a stream the first time we see an id and
        # emit delta events for subsequent chunks with the same id.
        for data_block in data_blocks:
            if not isinstance(data_block.source, Base64Source):
                # Only Base64Source carries inline delta bytes; URLSource is
                # one-shot and not part of the streaming protocol.
                continue
            if data_block.id not in block_ids["data"]:
                block_ids["data"].append(data_block.id)
                yield DataBlockStartEvent(
                    reply_id=self.state.reply_id,
                    block_id=data_block.id,
                    media_type=data_block.source.media_type,
                )
            yield DataBlockDeltaEvent(
                reply_id=self.state.reply_id,
                block_id=data_block.id,
                data=data_block.source.data,
                media_type=data_block.source.media_type,
            )

    async def _convert_tool_chunk_to_event(
        self,
        tool_call_id: str,
        output_blocks: str | List[TextBlock | DataBlock],
    ) -> AsyncGenerator:
        """Convert a ToolChunk into a sequence of agent events."""
        if isinstance(output_blocks, str):
            yield ToolResultTextDeltaEvent(
                reply_id=self.state.reply_id,
                tool_call_id=tool_call_id,
                delta=output_blocks,
            )
            return

        for block in output_blocks:
            if isinstance(block, TextBlock):
                yield ToolResultTextDeltaEvent(
                    reply_id=self.state.reply_id,
                    tool_call_id=tool_call_id,
                    delta=block.text,
                )

            elif isinstance(block, DataBlock):
                if isinstance(block.source, Base64Source):
                    yield ToolResultDataDeltaEvent(
                        reply_id=self.state.reply_id,
                        tool_call_id=tool_call_id,
                        media_type=block.source.media_type,
                        name=block.name,
                        data=block.source.data,
                    )
                elif isinstance(block.source, URLSource):
                    yield ToolResultDataDeltaEvent(
                        reply_id=self.state.reply_id,
                        tool_call_id=tool_call_id,
                        media_type=block.source.media_type,
                        name=block.name,
                        url=str(block.source.url),
                    )
