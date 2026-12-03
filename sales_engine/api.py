"""Sales Engine HTTP API: one endpoint per merchant-agent skill, plus the change queue.

Every endpoint needs a logged-in user with System Manager, Admin or Operations, or a Retailer
of the customer that owns the store's Amazon connection. Call them as
``POST /api/method/sales_engine.api.<name>``. A turn takes ``message`` and an optional
``session_id`` (a new one is returned when it is left out); send the same id back to keep
the conversation going.
"""

from __future__ import annotations

import asyncio
from typing import Any

import frappe
from frappe import _
from frappe.model import no_value_fields
from alaiy_os_commerce.permissions import allowed_customers

from sales_engine import merchant
from sales_engine.sourcing.common import retailer

STAFF = ("System Manager", "Admin", "Operations")
# Operations is the retailer's own login: a Retailer of the store's customer uses the chat.
ROLES = (*STAFF, "Retailer")
MAX_MESSAGE_CHARS = 4000


def _guard() -> None:
	frappe.only_for(ROLES)
	if not set(STAFF) & set(frappe.get_roles()) and retailer() not in allowed_customers(frappe.session.user):
		frappe.throw("Only a Retailer of this store's customer may use its Sales Engine", frappe.PermissionError)


def _session_id(session_id: str | None) -> str:
	if session_id:
		if len(session_id) > 64 or not session_id.replace("-", "").isalnum():
			frappe.throw("session_id must be letters, digits and dashes, at most 64 characters")
		return session_id
	return frappe.generate_hash(length=16)


def _run(message: str, session_id: str | None, skill: str | None) -> dict[str, Any]:
	_guard()
	from sales_engine.merchant.runtime import skills

	if skill is not None and skill not in skills().names:
		frappe.throw(f"Unknown skill {skill!r}. Skills: {', '.join(skills().names)}")
	message = (message or "").strip()
	if not message:
		frappe.throw("message is required")
	if len(message) > MAX_MESSAGE_CHARS:
		frappe.throw(f"message is longer than {MAX_MESSAGE_CHARS} characters")

	sid = _session_id(session_id)
	agent = merchant.build_agent()
	history, state = merchant.load_session(sid)
	result = asyncio.run(
		agent.run_turn(
			history=history,
			user_text=message,
			session=merchant.session_context(sid),
			state=state,
			skill=skill,
			app_events=merchant.take_app_events(sid),
		)
	)
	merchant.save_session(sid, history, state)
	return {
		"session_id": sid,
		"skill": skill,
		"reply": result.reply,
		# Ordered: the page renders text and components in exactly this sequence.
		"events": result.events,
		"usage": result.usage,
		"stop_reason": result.stop_reason,
		"elapsed_ms": result.elapsed_ms,
	}


# -- one endpoint per skill ----------------------------------------------------------


@frappe.whitelist(methods=["POST"])
def performance_insights(message: str, session_id: str | None = None):
	"""Why a metric moved, which segment drove it, pace against a comparable or a goal."""
	return _run(message, session_id, "performance-insights")


@frappe.whitelist(methods=["POST"])
def catalog_listings(message: str, session_id: str | None = None):
	"""Listing titles, descriptions, attributes, categories, content audits and bulk fixes."""
	return _run(message, session_id, "catalog-listings")


@frappe.whitelist(methods=["POST"])
def inventory_operations(message: str, session_id: str | None = None):
	"""Stock alerts, restocks and pauses, order exceptions, and the daily briefing."""
	return _run(message, session_id, "inventory-operations")


@frappe.whitelist(methods=["POST"])
def pricing_promotions(message: str, session_id: str | None = None):
	"""Price changes and promotions within the guardrails, with the margin preview."""
	return _run(message, session_id, "pricing-promotions")


@frappe.whitelist(methods=["POST"])
def marketing_campaigns(message: str, session_id: str | None = None):
	"""Campaign drafts, copy and budget moves, and campaign result reviews."""
	return _run(message, session_id, "marketing-campaigns")


@frappe.whitelist(methods=["POST"])
def chat(message: str, session_id: str | None = None):
	"""No skill chosen up front: the agent picks one from its skill index."""
	return _run(message, session_id, None)


# -- skills, status, change queue ------------------------------------------------------


@frappe.whitelist()
def skills():
	_guard()
	from sales_engine.merchant.runtime import skills as registry

	return [{"name": s.name, "description": s.description} for s in registry()._skills]


@frappe.whitelist()
def status():
	_guard()
	config = merchant.build_config()
	return {
		"model": config.model,
		"effort": config.thinking_effort,
		"api_key_configured": bool(merchant.settings().get_password("anthropic_api_key", raise_exception=False)),
		"backend": "Amazon",
		"store": config.brand_name,
	}


# -- pipeline page -------------------------------------------------------------------------


@frappe.whitelist()
def pipeline():
	"""The pipeline graph with each stage's tracking numbers and the latest runs."""
	frappe.only_for(STAFF)
	from sales_engine import pipeline as graph

	return graph.snapshot()


@frappe.whitelist()
def settings():
	"""Every setting with its stage and current value; secrets show only whether they're set."""
	frappe.only_for("System Manager")
	from sales_engine import pipeline as graph

	return graph.settings_form()


@frappe.whitelist(methods=["POST"])
def save_settings(values: str | dict):
	frappe.only_for("System Manager")
	from sales_engine import pipeline as graph

	graph.save_settings(frappe.parse_json(values))
	return graph.settings_form()


GATE_TABLES = {"blocked_brands": "brand", "blocked_terms": "term", "restricted_categories": "category"}


@frappe.whitelist()
def gates():
	frappe.only_for("System Manager")
	doc = frappe.get_single("Sourcing Gates")
	out = {}
	for df in doc.meta.fields:
		if df.fieldname in GATE_TABLES:
			out[df.fieldname] = [row.get(GATE_TABLES[df.fieldname]) for row in doc.get(df.fieldname)]
		elif df.fieldtype not in no_value_fields:
			out[df.fieldname] = doc.get(df.fieldname)
	return out


@frappe.whitelist(methods=["POST"])
def save_gates(values: str | dict):
	frappe.only_for("System Manager")
	values = frappe.parse_json(values) or {}
	doc = frappe.get_single("Sourcing Gates")
	fields = {df.fieldname for df in doc.meta.fields if df.fieldtype not in no_value_fields}
	for name, value in values.items():
		if name not in fields and name not in GATE_TABLES:
			frappe.throw(_("Unknown gate {0!r}").format(name))
		if name in GATE_TABLES:
			doc.set(name, [{GATE_TABLES[name]: text} for text in value or []])
		else:
			doc.set(name, value)
	doc.save(ignore_permissions=True)
	return gates()


@frappe.whitelist()
def changes(session_id: str):
	"""The changes staged in this chat session, newest first, with each proposal's status."""
	_guard()
	backend = merchant.build_backend(merchant.build_config())
	groups = backend.grouped({"chat_session": _session_id(session_id), "owner": frappe.session.user})
	rows = [
		{
			**backend.change(change_id, proposals).model_dump(mode="json", exclude_none=True),
			"proposals": [{"name": p.name, "kind": p.kind, "sku": p.sku, "status": p.status, "error": p.error} for p in proposals],
		}
		for change_id, proposals in groups.items()
	]
	rows.sort(key=lambda c: c["created_at"], reverse=True)
	return rows


def _host_action(change_id: str, session_id: str, action: str) -> dict[str, Any]:
	_guard()
	sid = _session_id(session_id)
	history, state = merchant.load_session(sid)
	session = merchant.session_context(sid)
	executor = merchant.build_executor(session, state)

	async def go():
		# A change staged in another session enters this one's provenance through the
		# queue read, the same way the agent would see it.
		if change_id not in state.seen_changes:
			await executor.execute("get_pending_changes", {})
		if action == "apply":
			state.approved_change_ids.add(change_id)
			return await executor.execute("apply_change", {"change_id": change_id})
		state.host_action_change_ids.add(change_id)
		return await executor.execute("discard_change", {"change_id": change_id})

	outcome = asyncio.run(go())
	# A click approves once: the mark doesn't outlive it, so a later chat turn can't spend it.
	state.approved_change_ids.discard(change_id)
	state.host_action_change_ids.discard(change_id)
	merchant.save_session(sid, history, state)
	if outcome.refused:
		frappe.throw(outcome.result_text, title=f"Could not {action} {change_id}")
	verb = "approved" if action == "apply" else "discarded"
	merchant.queue_app_event(sid, f"Operator {verb} change {change_id} with the button on the page.")
	return {"change_id": change_id, "result": outcome.result_text}


@frappe.whitelist(methods=["POST"])
def approve_change(change_id: str, session_id: str):
	"""The operator's approval: approves what this user may decide; a background job applies it."""
	return _host_action(change_id, session_id, "apply")


@frappe.whitelist(methods=["POST"])
def discard_change(change_id: str, session_id: str):
	return _host_action(change_id, session_id, "discard")


@frappe.whitelist(methods=["POST"])
def reset_session(session_id: str):
	_guard()
	merchant.clear_session(_session_id(session_id))
	return {"ok": True}
