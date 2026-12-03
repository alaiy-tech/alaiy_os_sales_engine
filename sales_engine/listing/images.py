import base64
import json
import mimetypes

import frappe
import requests
from alaiy_os import image_store
from google.auth.exceptions import GoogleAuthError
from google.auth.transport.requests import Request
from google.oauth2 import service_account

from sales_engine.sourcing import claude
from sales_engine.sourcing.common import NotSet, required

VERTEX = "https://aiplatform.googleapis.com/v1/projects/{project}/locations/global/publishers/google/models/{model}:generateContent"
WHITE = "Put the product on a pure white background (RGB 255,255,255), centred, filling about 85% of the frame."
KEEP_PRODUCT = "Do not change the product in any way: same shape, colours, parts, printed text and proportions."
CHECK_SYSTEM = """You check a photo edit for an Amazon listing. You get the original photo and the edited one, and what the edit was asked to do.

Answer two things:
1. Is what the edit was asked to remove gone, and is the background what was asked?
2. Is the product unchanged: same shape, colours, parts, printed text and proportions, with nothing added or missing?

The edit is ok only if both are yes. Reply with JSON only: {"ok": true or false, "reason": "<one sentence>"}"""


def access(key):
	credentials = service_account.Credentials.from_service_account_info(key, scopes=["https://www.googleapis.com/auth/cloud-platform"])
	credentials.refresh(Request())
	return credentials.token


def edit(url, instruction, file_name):
	settings = frappe.get_single("Sales Engine Settings")
	required(settings, "image_model", "request_timeout_s")
	key = settings.get_password("vertex_service_account_key", raise_exception=False)
	if not key:
		raise NotSet("not set: vertex_service_account_key")
	try:
		key = json.loads(key)
	except ValueError:
		raise NotSet("not a service account JSON key: vertex_service_account_key")
	image = claude.image_bytes(url, settings.request_timeout_s)
	if not image:
		raise ValueError("image edit failed: the photo could not be loaded")
	data, media_type = image
	body = {
		"contents": [{"role": "user", "parts": [
			{"text": f"{instruction} {KEEP_PRODUCT}"},
			{"inline_data": {"mime_type": media_type, "data": base64.b64encode(data).decode()}},
		]}],
		"generationConfig": {"responseModalities": ["IMAGE"]},
	}
	try:
		token = access(key)
		response = requests.post(
			VERTEX.format(project=key.get("project_id"), model=settings.image_model),
			headers={"Authorization": f"Bearer {token}"},
			json=body,
			timeout=settings.request_timeout_s,
		)
	except (requests.RequestException, GoogleAuthError) as e:
		raise ValueError(f"image edit failed: {e}")
	if response.status_code != 200:
		raise ValueError(f"image edit failed: Gemini answered {response.status_code}{google_reason(response)}")
	for candidate in response.json().get("candidates") or []:
		for part in (candidate.get("content") or {}).get("parts") or []:
			inline = part.get("inlineData") or part.get("inline_data")
			if inline and inline.get("data"):
				mime = inline.get("mimeType") or inline.get("mime_type")
				return image_store.save(file_name + (mimetypes.guess_extension(mime) or ""), base64.b64decode(inline["data"]), mime, category="listing")
	raise ValueError("image edit failed: Gemini sent no image back")


def google_reason(response):
	"""Google's own reason for a refused call, after a colon, or nothing: a 403 says whether the
	Vertex AI API is off, the service account lacks a role, or billing is off."""
	try:
		message = ((response.json() or {}).get("error") or {}).get("message")
	except ValueError:
		message = None
	return f": {message.strip()[:300]}" if message else ""


def check(original_url, edited_url, asked):
	reply = claude.ask(
		CHECK_SYSTEM,
		f"The edit was asked to: {asked}",
		[("Original", original_url), ("Edited", edited_url)],
		model_field="listing_model",
		tokens_field="listing_max_tokens",
	)
	return bool(reply.get("ok")), reply.get("reason") or ""
