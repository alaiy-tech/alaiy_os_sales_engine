import frappe
from alaiy_os import image_store
from alaiy_os_commerce.api.catalogue import resolve_customer
from alaiy_os_commerce.api.retailer_connect import channel_of
from alaiy_os_commerce.utils import as_administrator
from alaiy_os_connector_amazon_sp_api.spapi import listings

from sales_engine.listing import draft
from sales_engine.proposals import decide
from sales_engine.proposals.checks import NO_MAIN

PROPOSAL = "Sales Engine Proposal"


def own_draft(sku):
	channel = channel_of(resolve_customer(None), "Amazon")
	row = frappe.db.get_value("Amazon Product Listing", sku, ["connection", "asin", "listing_status"], as_dict=True) if sku else None
	if not row or not channel or not channel.connection or row.connection != channel.connection or row.asin or row.listing_status != "incomplete":
		frappe.throw("Not one of your draft listings.", frappe.PermissionError)
	return frappe.get_doc("Amazon Product Listing", sku)


def candidate_of(row):
	return frappe.db.get_value("Sourcing Candidate Variant", {"item": row.product, "parenttype": "Sourcing Candidate"}, "parent")


def proposal_of(sku):
	p = frappe.db.get_value(PROPOSAL, {"kind": "publish_listing", "sku": sku}, ["name", "status", "result", "error", "dry_run"], as_dict=True, order_by="creation desc")
	if not p:
		return None
	return {"name": p.name, "status": p.status, "result": frappe.parse_json(p.result) if p.result else None, "error": p.error, "dry_run": p.dry_run}


def shown(row):
	candidate = candidate_of(row)
	status = frappe.db.get_value("Sourcing Candidate", candidate, ["listing_status", "listing_error"], as_dict=True) or {}
	return {
		"sku": row.name,
		"title": row.title or "",
		"bullets": [b.bullet for b in row.bullet_points],
		"description": row.description or "",
		"keywords": [k.keyword for k in row.keywords],
		"images": [
			{
				"url": image_store.viewable_url(image.image_url),
				"original_url": image_store.viewable_url(image.original_url) if image.original_url else None,
				"is_main": image.is_main,
			}
			for image in row.images
		],
		"review_notes": [line for line in (row.review_notes or "").splitlines() if line.strip()],
		"not_listable": row.not_listable,
		"price": row.price,
		"quantity": row.quantity,
		"product_type": row.product_type,
		"brand": row.brand,
		"listing_status": status.get("listing_status") or None,
		"listing_error": status.get("listing_error") or None,
		"proposal": proposal_of(row.name),
		"last_revision": last_revision(candidate),
	}


@frappe.whitelist()
def get_draft(sku):
	return shown(own_draft(sku))


@frappe.whitelist(methods=["POST"])
def save_draft(sku, title, bullets, description, keywords):
	row = own_draft(sku)
	bullets = frappe.parse_json(bullets) if isinstance(bullets, str) else bullets
	keywords = frappe.parse_json(keywords) if isinstance(keywords, str) else keywords
	row.title = (title or "").strip()
	row.description = (description or "").strip()
	row.set("bullet_points", [{"bullet": b.strip()} for b in bullets or [] if b and b.strip()])
	row.set("keywords", [{"keyword": k} for k in draft.keyword_rows(" ".join(keywords or []))])
	with as_administrator():
		row.save()
	return shown(row)


@frappe.whitelist(methods=["POST"])
def redraft(sku, comments=None):
	"""Draft the product again. With `comments`, [{"id", "text"}], the agent starts from this
	draft and follows them, replying to each (see last_revision)."""
	row = own_draft(sku)
	candidate = candidate_of(row)
	if not candidate:
		frappe.throw("This draft did not come from Sourcing, so it can't be drafted again.")
	draft.queue(candidate, feedback_for(row, comments))
	return {"queued": True}


def feedback_for(row, comments):
	"""The current draft and the reviewer's comments, as draft.queue takes them, or None."""
	comments = frappe.parse_json(comments) if isinstance(comments, str) else comments
	comments = [
		{"id": str(c.get("id")), "text": str(c.get("text") or "").strip()}
		for c in comments or []
		if isinstance(c, dict) and c.get("id") and str(c.get("text") or "").strip()
	]
	if not comments:
		return None
	current = {
		"title": row.title or "",
		"bullets": [b.bullet for b in row.bullet_points],
		"description": row.description or "",
		"keywords": " ".join(k.keyword for k in row.keywords),
	}
	return {"current": current, "comments": comments}


def last_revision(candidate):
	"""The candidate's latest draft run that followed reviewer comments: when it ran, its
	error, the comment ids it was given and the agent's reply to each; None when no run had any."""
	if not candidate:
		return None
	runs = frappe.parse_json(frappe.db.get_value("Sourcing Candidate", candidate, "listing_runs") or "[]")
	run = next((r for r in reversed(runs or []) if isinstance(r, dict) and r.get("feedback")), None)
	if not run:
		return None
	return {"at": run.get("at"), "error": run.get("error"), "feedback": run.get("feedback") or [], "replies": run.get("replies") or {}}


@frappe.whitelist()
def preview_create(sku):
	row = own_draft(sku)
	with as_administrator():
		preview = listings.preview_asin_creation(sku)
	if not any(image.is_main for image in row.images):
		preview["blockers"] = [NO_MAIN, *preview["blockers"]]
		preview["ready"] = False
	return preview


def waiting(sku, statuses):
	name = frappe.db.get_value(PROPOSAL, {"kind": "publish_listing", "sku": sku, "status": ("in", statuses)}, "name", order_by="creation desc")
	if not name:
		frappe.throw("No change waiting for this draft.")
	return name


@frappe.whitelist(methods=["POST"])
def approve(sku):
	row = own_draft(sku)
	decide.decide(waiting(sku, ["Open", "Failed"]), "approve")
	return shown(row)


@frappe.whitelist(methods=["POST"])
def reject(sku, reason):
	row = own_draft(sku)
	decide.decide(waiting(sku, ["Open", "Failed"]), "reject", reason)
	return shown(row)
