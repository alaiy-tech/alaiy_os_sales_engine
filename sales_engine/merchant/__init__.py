from __future__ import annotations

from typing import Any

import frappe
from langchain_core.messages import messages_from_dict, messages_to_dict

from sales_engine.vendor.merchant_agent.config import MerchantAgentConfig
from sales_engine.vendor.merchant_agent.types import MerchantSessionContext, MerchantSessionState

SESSION_TTL_S = 24 * 3600
SETTINGS = "Sales Engine Settings"
# Features the LangChain runtime doesn't run: memory needs a store and an extraction call,
# analysis needs its delegate. They stay off whatever is saved. Web search stays off for
# chat; the nightly rank (sourcing/rank.py) turns it on for its own turn only, where the
# reply is read from the model's last message.
UNSUPPORTED = {"enable_memory": False, "enable_analysis": False, "enable_web_search": False}
# What Amazon has no system for; switched off so its tools disappear. Campaigns live in
# the Amazon Ads API, not SP-API.
AMAZON_UNSUPPORTED = {"enable_campaigns": False}
# Left empty, these mean no thinking, the main model for analysis, and facts kept forever.
# Any other empty field keeps the vendor default.
NULLABLE = {"thinking_effort", "analysis_model", "memory_retention_days"}


def settings():
	return frappe.get_cached_doc(SETTINGS)


def build_config(doc=None) -> MerchantAgentConfig:
	doc = doc or settings()
	values = {}
	for name, field in MerchantAgentConfig.model_fields.items():
		value = doc.get(name)
		if isinstance(field.default, tuple) and value:
			value = tuple(line.strip() for line in value.splitlines() if line.strip())
		if value in (None, "", ()):
			if name in NULLABLE:
				values[name] = None
			continue
		values[name] = value
	return MerchantAgentConfig(**{**values, **UNSUPPORTED, **AMAZON_UNSUPPORTED})


def build_backend(config: MerchantAgentConfig):
	from sales_engine.merchant.amazon_backend import AmazonMerchantBackend

	return AmazonMerchantBackend(config)


def build_agent():
	from sales_engine.merchant.runtime import LangChainMerchantAgent

	doc = settings()
	key = doc.get_password("anthropic_api_key", raise_exception=False)
	if not key:
		frappe.throw(
			"No Anthropic API key. Set it on /sales-engine-pipeline (Merchant agent).",
			title="Sales Engine is not configured",
		)
	config = build_config()
	return LangChainMerchantAgent(
		backend=build_backend(config),
		config=config,
		api_key=key,
		fallbacks=bool(doc.refusal_fallback),
		reply_instructions=doc.reply_instructions,
	)


def build_executor(session: MerchantSessionContext, state: MerchantSessionState):
	"""The agent's tool executor without a model: what the page's Approve and Discard
	buttons run through, so the same gates hold and no API key is needed."""
	from sales_engine.merchant.runtime import skills
	from sales_engine.vendor.merchant_agent.executor import MerchantToolExecutor, build_memory

	config = build_config()
	return MerchantToolExecutor(
		backend=build_backend(config),
		config=config,
		skills=skills(),
		session=session,
		state=state,
		memory=build_memory(config, None),
	)


def session_context(session_id: str) -> MerchantSessionContext:
	return MerchantSessionContext(
		session_id=session_id,
		merchant_id=frappe.local.site,
		operator=frappe.session.user,
		timezone=frappe.utils.get_system_timezone(),
	)


def _key(session_id: str) -> str:
	return f"sales_engine:session:{frappe.session.user}:{session_id}"


def load_session(session_id: str) -> tuple[list[Any], MerchantSessionState]:
	stored = frappe.cache.get_value(_key(session_id)) or {}
	history = messages_from_dict(stored.get("messages") or [])
	state = MerchantSessionState.model_validate(stored.get("state") or {})
	return history, state


def save_session(session_id: str, history: list[Any], state: MerchantSessionState) -> None:
	frappe.cache.set_value(
		_key(session_id),
		{"messages": messages_to_dict(history), "state": state.model_dump(mode="json")},
		expires_in_sec=SESSION_TTL_S,
	)


def clear_session(session_id: str) -> None:
	frappe.cache.delete_value(_key(session_id))
	frappe.cache.delete_value(_key(session_id) + ":events")


def queue_app_event(session_id: str, text: str) -> None:
	"""Record something the operator did on the page (an Approve or Discard click), for
	the agent to read at the start of their next message."""
	events = frappe.cache.get_value(_key(session_id) + ":events") or []
	frappe.cache.set_value(_key(session_id) + ":events", [*events, text], expires_in_sec=SESSION_TTL_S)


def take_app_events(session_id: str) -> list[str]:
	events = frappe.cache.get_value(_key(session_id) + ":events") or []
	frappe.cache.delete_value(_key(session_id) + ":events")
	return events


if __name__ == "__main__":
	print(settings())