"""The Sales Engine pipeline as data: its stages left to right, what flows into what, which
settings each stage owns, and the tracking numbers the pipeline page shows.

Adding an agent to the pipeline is a new node here (and its edges); the page draws
whatever this module returns.
"""

from __future__ import annotations

import asyncio
from collections import Counter
from typing import Any

import frappe

from sales_engine import merchant
from sales_engine.merchant.runtime import skills
from sales_engine.vendor.merchant_agent.config import MerchantAgentConfig

# -- the graph -------------------------------------------------------------------------

COLUMNS: list[dict[str, Any]] = [
	{"title": "Operator", "nodes": [
		{"id": "page", "title": "Sales Engine page", "kind": "surface",
		 "subtitle": "/sales-engine, one API per skill"},
	]},
	{"title": "Agent", "nodes": [
		{"id": "agent", "title": "Merchant agent", "kind": "agent",
		 "subtitle": "LangChain loop on Claude"},
		{"id": "skills", "title": "Skills", "kind": "skills",
		 "subtitle": "Injected from the page, or loaded by the agent"},
	]},
	{"title": "Tools", "nodes": [
		{"id": "reads", "title": "Reads", "kind": "tools",
		 "subtitle": "Snapshot, metrics, listings, stock, orders, pricing, campaigns"},
		{"id": "staging", "title": "Staged writes", "kind": "tools",
		 "subtitle": "Listing, price, inventory, promotion, campaign"},
		{"id": "queue", "title": "Change queue", "kind": "tools",
		 "subtitle": "Pending changes, apply, discard"},
		{"id": "presentation", "title": "Screen components", "kind": "tools",
		 "subtitle": "Metrics, briefing, change preview, suggestions"},
	]},
	{"title": "Checks", "nodes": [
		{"id": "checks", "title": "Safety checks", "kind": "gate",
		 "subtitle": "Provenance, guardrails, approval gate"},
	]},
	{"title": "Systems", "nodes": [
		{"id": "data", "title": "Amazon", "kind": "system",
		 "subtitle": "Read-only, from production's SP-API connector over its API: listings, orders, FBA stock"},
	]},
	{"title": "Approval", "nodes": [
		{"id": "approval", "title": "Operator approval", "kind": "human",
		 "subtitle": "Approve or Discard on the page"},
	]},
]

EDGES: list[dict[str, Any]] = [
	{"from": "page", "to": "agent"},
	{"from": "agent", "to": "skills"},
	{"from": "agent", "to": "reads"},
	{"from": "agent", "to": "staging"},
	{"from": "agent", "to": "queue"},
	{"from": "agent", "to": "presentation"},
	{"from": "reads", "to": "data"},
	{"from": "staging", "to": "checks"},
	{"from": "queue", "to": "checks"},
	{"from": "checks", "to": "data"},
	{"from": "data", "to": "approval"},
]

# -- which stage owns which setting ----------------------------------------------------

# Values on Sales Engine Settings itself, not in MerchantAgentConfig.
DOC_FIELDS = {
	"anthropic_api_key": {"node": "agent", "type": "secret", "label": "Anthropic API key"},
	"refusal_fallback": {"node": "agent", "type": "boolean", "label": "Retry a safety refusal on another model"},
	"reply_instructions": {"node": "presentation", "type": "text", "label": "Reply instructions"},
	"production_url": {"node": "data", "type": "string", "label": "Production URL"},
	"production_api_key": {"node": "data", "type": "secret", "label": "Production API key"},
	"amazon_connection": {"node": "data", "type": "string", "label": "Amazon connection"},
}

AGENT_FIELD_NODES = {
	"agent": [
		"model", "thinking_effort", "max_tokens", "max_tool_iterations", "request_timeout_s",
		"brand_name", "assistant_name", "brand_voice", "max_context_chars", "close_on_presentation",
	],
	"reads": ["max_search_results", "max_fenced_chars"],
	"staging": ["enable_listing_edits", "enable_inventory", "enable_pricing"],
	"presentation": ["stage_shows_preview"],
	"checks": [
		"max_items_per_change", "max_price_delta_pct", "max_promotion_discount_pct",
		"max_restock_quantity", "max_campaign_budget", "max_listing_field_chars",
		"protected_fields", "price_bearing_fields", "listing_update_blocked_fields",
		"staging_followthrough_gate", "change_intent_terms", "change_intent_cues",
	],
	"approval": ["require_host_approval", "approval_surface"],
}

HELP = {
	"model": "Anthropic model id, e.g. claude-opus-5-5.",
	"thinking_effort": "How hard the model thinks: low, medium, high, xhigh or max.",
	"max_tokens": "Cap on each model reply, thinking included.",
	"max_tool_iterations": "Model calls per turn before it must answer in text.",
	"brand_voice": "Always in the system prompt, whatever skill is loaded.",
	"close_on_presentation": "End the turn when the suggestion buttons are shown, without another model call.",
	"max_price_delta_pct": "Largest permanent price move in one change.",
	"max_promotion_discount_pct": "Deepest promotion.",
	"protected_fields": "Fields the agent can never change. One per line.",
	"staging_followthrough_gate": "Remind the agent once when a change request ends with nothing staged.",
	"require_host_approval": "Only the Approve button can apply a change. Turning this off lets an approval typed in chat count.",
	"approval_surface": "What the agent calls the approval button when it points the operator to it.",
	"stage_shows_preview": "Staging a change shows its preview card on its own.",
	"reply_instructions": "How the agent writes replies: length, Markdown, tables, links. Replaces the reference rules (a sentence or two of plain prose, no tables). Empty keeps those.",
	"refusal_fallback": "Anthropic's server-side fallback (beta) when the model declines a request.",
	"production_url": "The Frappe site running the Amazon SP-API connector, e.g. https://desk.example.com.",
	"production_api_key": "api_key:api_secret of a user there who can read the Amazon tables and Sales Orders.",
	"amazon_connection": "The Amazon Connection on production to read, e.g. retailer-my-store.",
}


def _schema_type(spec: dict[str, Any]) -> tuple[str, list[Any] | None, bool]:
	"""(type, enum, nullable) for one field of MerchantAgentConfig's JSON schema."""
	options = spec.get("anyOf") or [spec]
	nullable = any(o.get("type") == "null" for o in options)
	main = next((o for o in options if o.get("type") != "null"), options[0])
	if "enum" in main:
		return "enum", main["enum"], nullable
	kind = main.get("type")
	if kind == "array":
		return "list", None, nullable
	return {"integer": "integer", "number": "number", "boolean": "boolean"}.get(kind, "string"), None, nullable


def settings_form() -> list[dict[str, Any]]:
	"""Every setting, with its stage, type and current value. Secrets show only whether
	they are set."""
	doc = merchant.settings()
	config = merchant.build_config()
	schema = MerchantAgentConfig.model_json_schema()["properties"]
	fields: list[dict[str, Any]] = []
	for name, meta in DOC_FIELDS.items():
		row = {"name": name, "node": meta["node"], "type": meta["type"], "label": meta["label"],
			   "enum": meta.get("enum"), "nullable": False, "help": HELP.get(name), "source": "settings"}
		if meta["type"] == "secret":
			row["is_set"] = bool(doc.get_password(name, raise_exception=False))
		else:
			row["value"] = doc.get(name)
		fields.append(row)
	for node, names in AGENT_FIELD_NODES.items():
		for name in names:
			kind, enum, nullable = _schema_type(schema[name])
			value = getattr(config, name)
			row = {
				"name": name, "node": node, "type": kind, "enum": enum, "nullable": nullable,
				"label": name.replace("_", " ").capitalize(), "help": HELP.get(name),
				"value": list(value) if isinstance(value, tuple) else value, "source": "agent_config",
			}
			fields.append(row)
	return fields


def save_settings(values: dict[str, Any]) -> None:
	doc = frappe.get_single("Sales Engine Settings")
	saved = frappe.parse_json(doc.agent_config or "{}")
	agent_names = {n for names in AGENT_FIELD_NODES.values() for n in names}
	for name, value in values.items():
		if name in DOC_FIELDS:
			if DOC_FIELDS[name]["type"] == "secret":
				if value:  # an empty box leaves the stored secret alone
					doc.set(name, value)
			elif DOC_FIELDS[name]["type"] == "boolean":
				doc.set(name, 1 if value else 0)
			else:
				doc.set(name, (value or "").strip() or None)
		elif name in agent_names:
			saved[name] = value
		else:
			frappe.throw(f"Unknown setting {name!r}")
	try:
		MerchantAgentConfig(**{**saved, **merchant.UNSUPPORTED})
	except Exception as error:
		frappe.throw(str(error), title="Those settings don't validate")
	doc.agent_config = frappe.as_json(saved, indent=1)
	doc.save()
	frappe.clear_document_cache("Sales Engine Settings", "Sales Engine Settings")


# -- tracking ----------------------------------------------------------------------------


def tool_node(tool: str) -> str:
	if tool.startswith("present_"):
		return "presentation"
	if tool.startswith("stage_"):
		return "staging"
	if tool in ("get_pending_changes", "apply_change", "discard_change"):
		return "queue"
	if tool in ("load_skill", "save_memory", "recall_memories"):
		return "skills"
	return "reads"


def snapshot(limit: int = 200) -> dict[str, Any]:
	"""The graph, each node's numbers over the last ``limit`` turns, and the latest runs."""
	runs = frappe.get_all(
		"Sales Engine Run",
		fields=["name", "creation", "operator", "skill", "message", "model", "tool_calls", "components",
				"input_tokens", "cache_read_tokens", "output_tokens", "elapsed_ms", "stop_reason"],
		order_by="creation desc",
		limit=limit,
	)
	calls: Counter[str] = Counter()
	blocked: Counter[str] = Counter()
	errors: Counter[str] = Counter()
	gates: Counter[str] = Counter()
	tools: dict[str, Counter[str]] = {}
	for run in runs:
		run.tool_calls = frappe.parse_json(run.tool_calls or "[]")
		run.components = frappe.parse_json(run.components or "[]")
		for call in run.tool_calls:
			node = tool_node(call["tool"])
			calls[node] += 1
			tools.setdefault(node, Counter())[call["tool"]] += 1
			if call["status"] == "blocked":
				blocked[node] += 1
				gates[call.get("reason") or "other"] += 1
			elif call["status"] == "error":
				errors[node] += 1

	config = merchant.build_config()
	backend = merchant.build_backend(config)
	changes = Counter(c.status.value for c in asyncio.run(backend.all_changes()))
	turns = len(runs)
	input_tokens = sum(r.input_tokens or 0 for r in runs)
	cached = sum(r.cache_read_tokens or 0 for r in runs)

	def node_stats(node: str) -> dict[str, Any]:
		return {"calls": calls[node], "blocked": blocked[node], "errors": errors[node],
				"by_tool": dict(tools.get(node, {}))}

	stats = {
		"page": {"turns": turns, "by_skill": dict(Counter(r.skill or "any" for r in runs))},
		"agent": {
			"model": config.model, "effort": config.thinking_effort, "turns": turns,
			"avg_seconds": round(sum(r.elapsed_ms or 0 for r in runs) / turns / 1000, 1) if turns else None,
			"input_tokens": input_tokens, "output_tokens": sum(r.output_tokens or 0 for r in runs),
			"cache_hit_pct": round(cached / input_tokens * 100) if input_tokens else None,
		},
		"skills": {**node_stats("skills"), "names": skills().names,
				   "by_skill": dict(Counter(r.skill for r in runs if r.skill))},
		"reads": node_stats("reads"),
		"staging": node_stats("staging"),
		"queue": node_stats("queue"),
		"presentation": {**node_stats("presentation"),
						 "shown": dict(Counter(c for r in runs for c in r.components))},
		"checks": {"blocked": sum(blocked.values()), "by_gate": dict(gates)},
		"data": {"calls": calls["reads"] + calls["staging"] + calls["queue"], "backend": "Amazon (read-only)"},
		"approval": {"staged": changes.get("staged", 0), "applied": changes.get("applied", 0),
					 "discarded": changes.get("discarded", 0)},
	}
	return {
		"columns": COLUMNS,
		"edges": EDGES,
		"stats": stats,
		"runs": [dict(r, creation=str(r.creation)) for r in runs[:30]],
		"window": turns,
	}
