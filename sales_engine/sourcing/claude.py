import json

import anthropic
import frappe

from sales_engine.sourcing.common import NotSet, required


def ask(system, user):
	settings = frappe.get_single("Sales Engine Settings")
	required(settings, "match_model", "match_max_tokens")
	key = settings.get_password("anthropic_api_key", raise_exception=False)
	if not key:
		raise NotSet("not set: anthropic_api_key")
	reply = anthropic.Anthropic(api_key=key).messages.create(
		model=settings.match_model,
		max_tokens=settings.match_max_tokens,
		system=system,
		messages=[{"role": "user", "content": user}],
	)
	if reply.stop_reason == "max_tokens":
		raise ValueError("match reply rejected: cut off at the token limit (Settings match_max_tokens)")
	text = "".join(block.text for block in reply.content if block.type == "text").strip()
	if text.startswith("```"):
		text = text.split("\n", 1)[1].rsplit("```", 1)[0]
	try:
		return json.loads(text)
	except ValueError:
		raise ValueError("match reply rejected: not JSON")
