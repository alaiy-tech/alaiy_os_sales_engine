import frappe
from frappe.utils import now_datetime

from sales_engine.sourcing import claude

USES = {"variant_main", "gallery", "skip"}
ACTIONS = {"keep", "clean", "brand_on_product"}
HAZARDOUS = {"no", "yes", "unsure"}


def problems(reply, variant_ids, photo_count, brands=None, feedback_ids=None):
	found = []
	if feedback_ids:
		replies = reply.get("feedback_replies")
		answered = {str(r.get("id")) for r in replies if isinstance(r, dict) and str(r.get("reply") or "").strip()} if isinstance(replies, list) else set()
		missing = [str(i) for i in feedback_ids if str(i) not in answered]
		if missing:
			found.append(f"`feedback_replies` needs a reply to every reviewer comment; missing: {', '.join(missing)}.")
	if brands and reply.get("brand") not in [*brands, "none"]:
		found.append(f"`brand` must be one of {', '.join(brands)} or none.")
	titles = reply.get("title_per_variant")
	titles = titles if isinstance(titles, dict) else {}
	for variant_id in variant_ids:
		title = titles.get(variant_id)
		if not isinstance(title, str) or not title.strip():
			found.append(f"Variant {variant_id} has no title.")
		elif len(title) > 150:
			found.append(f"The title for variant {variant_id} is {len(title)} characters; the limit is 150.")
	bullets = reply.get("bullets")
	if not isinstance(bullets, list) or len(bullets) != 5:
		found.append("There must be exactly 5 bullets.")
	else:
		for n, bullet in enumerate(bullets, 1):
			if not isinstance(bullet, str) or not bullet.strip():
				found.append(f"Bullet {n} is empty.")
			elif len(bullet) > 500:
				found.append(f"Bullet {n} is {len(bullet)} characters; the limit is 500.")
	if not isinstance(reply.get("description"), str) or not reply["description"].strip():
		found.append("The description is empty.")
	keywords = reply.get("keywords")
	if not isinstance(keywords, str):
		found.append("The keywords must be one string.")
	elif len(keywords.encode()) > 250:
		found.append(f"The keywords are {len(keywords.encode())} bytes; the limit is 250.")
	if reply.get("hazardous") not in HAZARDOUS:
		found.append(f"`hazardous` must be one of {sorted(HAZARDOUS)}.")
	photos = reply.get("photos")
	photos = photos if isinstance(photos, list) else []
	numbers = sorted(p.get("photo") for p in photos if isinstance(p, dict) and isinstance(p.get("photo"), int))
	if numbers != list(range(1, photo_count + 1)):
		found.append(f"`photos` must have one entry for each photo, numbered 1 to {photo_count}.")
	for p in photos:
		if not isinstance(p, dict):
			continue
		if p.get("use") not in USES or p.get("action") not in ACTIONS:
			found.append(f"Photo {p.get('photo')} needs a `use` from {sorted(USES)} and an `action` from {sorted(ACTIONS)}.")
		elif p["action"] == "clean" and not (p.get("remove") or "").strip():
			found.append(f"Photo {p.get('photo')} is marked clean but `remove` does not say what to remove.")
	return found


def preview(reply):
	"""What Claude wrote, short, for the live view: the first title and the bullets."""
	titles = reply.get("title_per_variant")
	title = next((t for t in titles.values() if isinstance(t, str)), None) if isinstance(titles, dict) else None
	bullets = reply.get("bullets")
	return {
		"title": title,
		"bullets": [b[:200] for b in bullets if isinstance(b, str)][:5] if isinstance(bullets, list) else [],
	}


def write(product, photos, tracker=None):
	"""Claude's listing copy for the product, asked again once with what was wrong in its reply.
	`tracker` (listing.progress) is told when each ask goes to Claude and how it came back."""
	system = open(frappe.get_app_path("sales_engine", "listing", "prompt.md")).read()
	user = frappe.as_json(product)
	variant_ids = [v["variant_id"] for v in product["variants"]]
	brands = [b["brand"] for b in product.get("brands") or []]
	feedback_ids = [c["id"] for c in (product.get("reviewer_feedback") or {}).get("comments") or []]
	model = frappe.db.get_single_value("Sales Engine Settings", "listing_model")
	reply, found = {}, []
	for attempt in range(2):
		message = user if not attempt else user + "\n\nYour last reply had these problems; fix them:\n- " + "\n- ".join(found)
		if tracker:
			label = "Claude is writing the listing" if not attempt else f"Claude is fixing {len(found)} problem{'' if len(found) == 1 else 's'} in its reply"
			tracker.step("claude", label, model=model, attempt=attempt + 1, photos=len(photos), started=str(now_datetime()))
		try:
			answer = claude.ask(system, message, photos, model_field="listing_model", tokens_field="listing_max_tokens")
		except ValueError as e:
			found = found + [str(e)] if reply else [str(e)]
			if tracker:
				tracker.note(seconds_to_answer=tracker.elapsed(), rejected=str(e))
			continue
		reply = answer if isinstance(answer, dict) else {}
		if tracker:
			seconds = tracker.elapsed()
			tracker.note(f"Claude answered in {seconds}s" if not attempt else f"Claude fixed its reply in {seconds}s", seconds_to_answer=seconds)
			tracker.step("checking")
		if brands and reply.get("brand") == "none":
			return reply, []
		found = problems(reply, variant_ids, len(photos), brands, feedback_ids) if reply else ["The reply was not a JSON object."]
		if tracker:
			tracker.note(problems=len(found), preview=preview(reply))
		if not found:
			break
	return reply, found
