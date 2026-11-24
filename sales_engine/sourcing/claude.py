import base64
import json

import anthropic
import frappe
import requests

from sales_engine.sourcing.common import NotSet, required


SUPPORTED = {"image/jpeg", "image/png", "image/gif", "image/webp"}


def image_block(url, timeout):
	try:
		response = requests.get(url, timeout=timeout)
	except requests.RequestException:
		return None
	media_type = (response.headers.get("Content-Type") or "").split(";")[0].strip()
	if response.status_code != 200 or media_type not in SUPPORTED:
		return None
	return {"type": "image", "source": {"type": "base64", "media_type": media_type, "data": base64.b64encode(response.content).decode()}}


def ask(system, user, images=()):
	settings = frappe.get_single("Sales Engine Settings")
	required(settings, "match_model", "match_max_tokens")
	key = settings.get_password("anthropic_api_key", raise_exception=False)
	if not key:
		raise NotSet("not set: anthropic_api_key")
	content = [{"type": "text", "text": user}]
	for label, url in images:
		block = image_block(url, settings.request_timeout_s)
		content += [{"type": "text", "text": label}, block] if block else [{"type": "text", "text": f"{label} could not be loaded."}]
	reply = anthropic.Anthropic(api_key=key).messages.create(
		model=settings.match_model,
		max_tokens=settings.match_max_tokens,
		system=system,
		messages=[{"role": "user", "content": content}],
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
