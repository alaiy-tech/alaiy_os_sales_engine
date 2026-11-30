import base64
import json

import anthropic
import frappe
import requests
from alaiy_os import image_store

from sales_engine.sourcing.common import NotSet, required


SUPPORTED = {"image/jpeg", "image/png", "image/gif", "image/webp"}


def image_bytes(url, timeout):
	stored = image_store.read(url)
	if stored:
		data, media_type = stored
	else:
		try:
			response = requests.get(url, timeout=timeout)
		except requests.RequestException:
			return None
		if response.status_code != 200:
			return None
		data, media_type = response.content, (response.headers.get("Content-Type") or "").split(";")[0].strip()
	if media_type not in SUPPORTED:
		return None
	return data, media_type


def image_block(url, timeout):
	image = image_bytes(url, timeout)
	if not image:
		return None
	data, media_type = image
	return {"type": "image", "source": {"type": "base64", "media_type": media_type, "data": base64.b64encode(data).decode()}}


def ask(system, user, images=(), model_field="match_model", tokens_field="match_max_tokens"):
	settings = frappe.get_single("Sales Engine Settings")
	required(settings, model_field, tokens_field)
	step = model_field.split("_")[0]
	key = settings.get_password("anthropic_api_key", raise_exception=False)
	if not key:
		raise NotSet("not set: anthropic_api_key")
	content = [{"type": "text", "text": user}]
	for label, url in images:
		block = image_block(url, settings.request_timeout_s)
		content += [{"type": "text", "text": label}, block] if block else [{"type": "text", "text": f"{label} could not be loaded."}]
	reply = anthropic.Anthropic(api_key=key).messages.create(
		model=settings.get(model_field),
		max_tokens=settings.get(tokens_field),
		system=system,
		messages=[{"role": "user", "content": content}],
	)
	if reply.stop_reason == "max_tokens":
		raise ValueError(f"{step} reply rejected: cut off at the token limit (Settings {tokens_field})")
	text = "".join(block.text for block in reply.content if block.type == "text").strip()
	if text.startswith("```"):
		text = text.split("\n", 1)[1].rsplit("```", 1)[0]
	try:
		return json.loads(text)
	except ValueError:
		pass
	start, end = text.find("{"), text.rfind("}")
	try:
		return json.loads(text[start:end + 1]) if 0 <= start < end else json.loads(text)
	except ValueError:
		raise ValueError(f"{step} reply rejected: not JSON")
