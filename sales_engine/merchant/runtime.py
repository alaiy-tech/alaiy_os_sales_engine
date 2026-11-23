from __future__ import annotations

import time
from dataclasses import dataclass, field
from functools import cache
from pathlib import Path
from typing import Any

from langchain_anthropic import ChatAnthropic
from langchain_core.messages import (
	AIMessage,
	BaseMessage,
	HumanMessage,
	SystemMessage,
	ToolMessage,
)

from sales_engine.vendor.commerce_common.skills import SkillRegistry
from sales_engine.vendor.commerce_common.streaming import AgentEvent
from sales_engine.vendor.commerce_common.turn import outcome_events, round_closes_turn
from sales_engine.vendor.merchant_agent.backend import MerchantBackend
from sales_engine.vendor.merchant_agent.config import MerchantAgentConfig
from sales_engine.vendor.merchant_agent.executor import MerchantToolExecutor, build_memory
from sales_engine.vendor.merchant_agent.gates import (
	STAGING_FOLLOWTHROUGH_REMINDER,
	turn_attempted_staging,
)
from sales_engine.vendor.merchant_agent.grounding import change_requested
from sales_engine.vendor.merchant_agent.prompt import build_dynamic_context, build_static_system
from sales_engine.vendor.merchant_agent.tools.registry import build_tools
from sales_engine.vendor.merchant_agent.types import MerchantSessionContext, MerchantSessionState

SKILLS_DIR = Path(__file__).parent / "skills"
# Server-side fallback on a safety refusal, routed by refusal category.
FALLBACK_BETA = "server-side-fallback-2026-07-01"
# Text written between tool calls comes back as readable progress updates.
UPDATES_BETA = "thinking-display-updates-2026-08-18"


@cache
def skills() -> SkillRegistry:
	return SkillRegistry.from_dir(SKILLS_DIR)


@dataclass
class TurnResult:
	reply: str
	# In the order they happened: text_delta, tool_call, ui, tool_result.
	events: list[dict[str, Any]] = field(default_factory=list)
	usage: dict[str, int] = field(default_factory=dict)
	stop_reason: str | None = None
	elapsed_ms: int = 0


class LangChainMerchantAgent:
	def __init__(
		self,
		*,
		backend: MerchantBackend,
		config: MerchantAgentConfig,
		api_key: str,
		fallbacks: bool,
		reply_instructions: str | None = None,
	) -> None:
		self.backend = backend
		self.config = config
		self._static_system = build_static_system(config, skills(), reply_instructions)
		self._tools = build_tools(config, skills().names)
		# Opus 5.5 returns what it writes before a tool call (the takeaway before a metrics
		# card, a note on what it found) as a thinking block, empty unless display is
		# "updates". With it, those blocks carry a short summary and reasoning stays hidden.
		kwargs: dict[str, Any] = {"betas": [UPDATES_BETA]}
		if config.thinking_effort:
			kwargs["output_config"] = {"effort": config.thinking_effort}
		if fallbacks:
			kwargs["betas"].append(FALLBACK_BETA)
			kwargs["model_kwargs"] = {"fallbacks": "default"}
		self._llm = ChatAnthropic(
			model=config.model,
			api_key=api_key,
			max_tokens=config.max_tokens,
			thinking={"type": "adaptive", "display": "updates"},
			timeout=config.request_timeout_s,
			**kwargs,
		)

	def _system(self, dynamic: str, skill: str | None) -> SystemMessage:
		blocks: list[dict[str, Any]] = [
			{"type": "text", "text": self._static_system, "cache_control": {"type": "ephemeral"}},
			{"type": "text", "text": dynamic},
		]
		if skill:
			instructions = skills().get_instructions(skill)
			blocks.append({
				"type": "text",
				"text": (
					f"# Active flow\n\nThe operator opened the `{skill}` flow from the Sales Engine "
					"page, so this skill is already loaded; do not call load_skill for it. Its "
					"instructions follow. If the request turns to another domain, load that "
					f"skill as usual.\n\n{instructions}"
				),
			})
		return SystemMessage(content=blocks)

	async def run_turn(
		self,
		*,
		history: list[BaseMessage],
		user_text: str,
		session: MerchantSessionContext,
		state: MerchantSessionState,
		skill: str | None = None,
		app_events: list[str] | None = None,
	) -> TurnResult:
		"""Run one turn. ``history`` is extended in place with the operator's message and
		the turn's model and tool messages, so the caller stores it as is."""
		started = time.monotonic()
		result = TurnResult(reply="", usage={"input_tokens": 0, "output_tokens": 0, "cache_read_input_tokens": 0})

		try:
			merchant_context = await self.backend.get_merchant_context(session)
		except Exception:
			merchant_context = None
		dynamic = build_dynamic_context(
			merchant_context=merchant_context,
			memory_facts=[],
			now=session.local_now(),
			merchant_context_max_chars=self.config.max_context_chars,
		)
		system = self._system(dynamic, skill)
		executor = MerchantToolExecutor(
			backend=self.backend,
			config=self.config,
			skills=skills(),
			session=session,
			state=state,
			memory=build_memory(self.config, None),
		)
		# What the operator did on the page since the last reply goes in front of their
		# message, so the agent's context matches the screen.
		if app_events:
			note = "[Page events since your last reply: " + " ".join(app_events) + "]"
			history.append(HumanMessage(content=[{"type": "text", "text": note}, {"type": "text", "text": user_text}]))
		else:
			history.append(HumanMessage(content=user_text))
		remind = change_requested(self.config, user_text)
		run_config = {"run_name": f"merchant-agent:{skill or 'chat'}"}

		for round_index in range(self.config.max_tool_iterations + 1):
			last_round = round_index == self.config.max_tool_iterations
			tool_choice = {"type": "none"} if last_round else {"type": "auto"}
			model = self._llm.bind_tools(self._tools, tool_choice=tool_choice)
			ai: AIMessage = await model.ainvoke([system, *history], config=run_config)
			history.append(ai)
			meta = ai.usage_metadata or {}
			result.usage["input_tokens"] += meta.get("input_tokens", 0)
			result.usage["output_tokens"] += meta.get("output_tokens", 0)
			result.usage["cache_read_input_tokens"] += (meta.get("input_token_details") or {}).get("cache_read", 0)
			result.stop_reason = ai.response_metadata.get("stop_reason")
			# In order: progress updates (non-empty thinking blocks under display "updates")
			# and the reply text. Empty thinking blocks are hidden reasoning.
			for block in ai.content if isinstance(ai.content, list) else [{"type": "text", "text": ai.content}]:
				text = block.get("thinking") if block.get("type") == "thinking" else block.get("text") if block.get("type") == "text" else None
				if text:
					result.events.append(AgentEvent.text_delta(text).model_dump())
			if result.stop_reason == "refusal":
				declined = "This request was declined by the model's safety checks."
				result.events.append(AgentEvent.text_delta(declined).model_dump())
				break

			calls = ai.tool_calls
			if turn_attempted_staging(call["name"] for call in calls):
				remind = False
			if not calls or last_round:
				if remind and not last_round:
					remind = False
					history.append(HumanMessage(content=STAGING_FOLLOWTHROUGH_REMINDER))
					continue
				break

			outcomes = []
			for call in calls:
				result.events.append(
					executor.tool_call_event(call["name"], call["id"], dict(call["args"] or {})).model_dump()
				)
				outcome = await executor.execute(call["name"], dict(call["args"] or {}))
				outcomes.append((call, outcome))
				for event in outcome_events(call["name"], call["id"], outcome):
					result.events.append(event.model_dump())
				history.append(
					ToolMessage(
						content=outcome.result_text,
						tool_call_id=call["id"],
						status="error" if outcome.is_error else "success",
					)
				)
			if self.config.close_on_presentation and round_closes_turn(
				((call["name"], outcome) for call, outcome in outcomes), executor.ends_clean
			):
				if remind:
					remind = False
					history.append(HumanMessage(content=STAGING_FOLLOWTHROUGH_REMINDER))
					continue
				result.stop_reason = "end_turn"
				break

		result.reply = "\n\n".join(e["data"]["text"] for e in result.events if e["type"] == "text_delta")
		result.elapsed_ms = int((time.monotonic() - started) * 1000)
		return result
