import frappe
from frappe.utils import get_datetime
from alaiy_os import image_store
from alaiy_os_commerce.api.catalogue import resolve_customer
from alaiy_os_commerce.api.retailer_connect import channel_of
from alaiy_os_commerce.utils import as_administrator
from alaiy_os_connector_amazon_sp_api.spapi import listings

from sales_engine.listing import draft, images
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
	runs = listing_runs(candidate)
	plans = photo_plans(candidate, runs)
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
				# The stored URL, as enhance_image and revert_image take it.
				"source": image.image_url,
				"suggested_edit": None if image.original_url else suggested_edit(candidate, image, plans),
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
		"last_revision": last_revision(candidate, runs),
	}


@frappe.whitelist()
def get_draft(sku):
	return shown(own_draft(sku))


def request_of(row):
	"""The Sourcing Candidate the draft was written for; a family's parent has it on its children."""
	candidate = candidate_of(row) if row.product else None
	if candidate:
		return candidate
	child = frappe.db.get_value("Amazon Product Listing", {"parent_listing": row.name}, "product")
	return candidate_of(frappe._dict(product=child)) if child else None


@frappe.whitelist(methods=["GET"])
def progress(sku):
	"""What the Listing Agent is doing on the draft right now (listing.progress), for its review."""
	from sales_engine.listing import progress as live

	candidate = request_of(own_draft(sku))
	return live.shown(candidate) if candidate else None


@frappe.whitelist(methods=["POST"])
def save_draft(sku, title, bullets, description, keywords):
	row = own_draft(sku)
	bullets = frappe.parse_json(bullets) if isinstance(bullets, str) else bullets
	keywords = frappe.parse_json(keywords) if isinstance(keywords, str) else keywords
	row.title = (title or "").strip()
	row.description = (description or "").strip()
	row.set("bullet_points", [{"bullet": b.strip()} for b in bullets or [] if b and b.strip()])
	row.set("keywords", [{"keyword": k} for k in draft.keyword_rows(" ".join(keywords or []))])
	# Saved as Administrator; the change log still names who edited it.
	row.flags.updater_reference = edited_by(frappe.session.user)
	with as_administrator():
		row.save()
	return shown(row)


CLEAN = (
	"Clean this product photo for an Amazon listing: remove any text, watermark, price tag, badge or logo "
	"laid over the photo, and nothing else."
)


def skip_live_versions(doc, method=None):
	if not doc.flags.updater_reference and (doc.asin or doc.listing_status != "incomplete"):
		doc.flags.ignore_version = True


def listing_runs(candidate):
	return (frappe.parse_json(frappe.db.get_value("Sourcing Candidate", candidate, "listing_runs") or "[]") or []) if candidate else []


def photo_plans(candidate, runs=None):
	"""{photo URL: the clean-up the Listing Agent would do} from the candidate's latest draft run."""
	if not candidate:
		return {}
	runs = listing_runs(candidate) if runs is None else runs
	run = next((r for r in reversed(runs) if isinstance(r, dict) and r.get("skus")), None) or {}
	plans = {}
	for sku_log in (run.get("skus") or {}).values():
		plans.update((sku_log or {}).get("photo_plan") or {})
	return plans


def suggested_edit(candidate, image, plans=None):
	"""What to ask the image model for this photo: the Listing Agent's plan for it, else a white
	background for a main photo; None for a gallery photo it found nothing to clean on."""
	plan = (plans if plans is not None else photo_plans(candidate)).get(image.image_url)
	return plan or (images.WHITE if image.is_main else None)


def family_of(row):
	"""The listings that share the draft's photos: its family (parent and children), or itself."""
	parent = row.parent_listing or (row.name if row.is_variation_parent else None)
	if not parent:
		return [row.name]
	return [parent, *frappe.get_all("Amazon Product Listing", filters={"parent_listing": parent}, pluck="name")]


def _swap_photo(row, source, image_url, original_url, user):
	"""Every listing of the family that shows `source` shows `image_url` instead."""
	changed = False
	for name in family_of(row):
		listing = row if name == row.name else frappe.get_doc("Amazon Product Listing", name)
		hits = [image for image in listing.images if image.image_url == source]
		if not hits:
			continue
		for image in hits:
			image.image_url, image.original_url = image_url, original_url
		listing.flags.updater_reference = {"doctype": "User", "docname": user, "label": "Changed a photo"}
		with as_administrator():
			listing.save()
		changed = True
	return changed


@frappe.whitelist(methods=["POST"])
def enhance_image(sku, source, instruction=None):
	"""Clean one photo of the draft with the image model, as asked (the Listing Agent's suggestion
	when not said), check the edit kept the product, and use it on every listing of the family
	that shows the photo. The supplier's photo is kept, to go back to (revert_image)."""
	return enhance_photo(own_draft(sku), source, instruction)


def enhance_photo(row, source, instruction=None):
	"""enhance_image, for a draft already checked to be the caller's."""
	sku = row.name
	image = next((image for image in row.images if image.image_url == source), None)
	if not image:
		frappe.throw("That photo isn't on this draft any more. Reload the page.")
	original = image.original_url or image.image_url
	asked = (instruction or "").strip() or suggested_edit(candidate_of(row), frappe._dict(image_url=original, is_main=image.is_main)) or CLEAN
	with as_administrator():
		edited = images.edit(original, asked, f"{sku}-photo-{image.idx}")
		ok, reason = images.check(original, edited, asked)
	if not ok:
		frappe.throw(f"The edit was not used: {reason}")
	_swap_photo(row, source, edited, original, frappe.session.user)
	return shown(frappe.get_doc("Amazon Product Listing", sku))


@frappe.whitelist(methods=["POST"])
def revert_image(sku, source):
	"""Show the supplier's photo again in place of an edit, on every listing of the family."""
	return revert_photo(own_draft(sku), source)


def revert_photo(row, source):
	"""revert_image, for a draft already checked to be the caller's."""
	sku = row.name
	image = next((image for image in row.images if image.image_url == source), None)
	if not image or not image.original_url:
		frappe.throw("That photo has no supplier original to go back to.")
	_swap_photo(row, source, image.original_url, None, frappe.session.user)
	return shown(frappe.get_doc("Amazon Product Listing", sku))


def edited_by(user):
	"""The Version's updater_reference for a person's edit of a draft."""
	return {"doctype": "User", "docname": user, "label": "Edited the copy"}


@frappe.whitelist()
def history(sku):
	"""The draft's change log, newest first: see change_log."""
	return change_log(own_draft(sku))


# What the change log shows of a listing's own fields, and of its rows.
LOGGED_FIELDS = {
	"title": "Title",
	"description": "Description",
	"price": "Price",
	"quantity": "Quantity",
	"brand": "Brand",
	"product_type": "Product type",
	"review_notes": "Agent's notes",
	"not_listable": "Not listable",
	"asin": "ASIN",
}
LOGGED_ROWS = {"bullet_points": ("Bullets", "bullet"), "keywords": ("Keywords", "keyword"), "images": ("Photos", "image_url")}
# A Version of an agent's write lands just before its run is recorded.
RUN_WINDOW_S = 600


def change_log(row):
	"""What happened to the draft, newest first: [{"at", "kind", "actor", "summary", "changes",
	"note"}]. From the listing's Versions (copy edits, by the person named in the Version or the
	Listing Agent), the candidate's draft runs, and its publish proposals. `changes` are
	[{"label", "before", "after"}] for a field, or [{"label", "added", "removed"}] for rows."""
	candidate = candidate_of(row)
	runs = [r for r in frappe.parse_json(frappe.db.get_value("Sourcing Candidate", candidate, "listing_runs") or "[]") or [] if isinstance(r, dict) and r.get("at")] if candidate else []
	run_times = [get_datetime(r["at"]) for r in runs]
	events = []

	agent_changes = {}
	for version in frappe.get_all("Version", filters={"ref_doctype": "Amazon Product Listing", "docname": row.name}, fields=["owner", "creation", "data"], order_by="creation asc"):
		data = frappe.parse_json(version.data or "{}") or {}
		changes = version_changes(data)
		if not changes:
			continue
		reference = data.get("updater_reference") or {}
		by_agent = reference.get("doctype") == "Sourcing Candidate"
		run = next((n for n, at in enumerate(run_times) if 0 <= (at - version.creation).total_seconds() <= RUN_WINDOW_S), None)
		if (by_agent or (not reference and version.owner == "Administrator")) and run is not None:
			# Shown with the run that wrote it.
			agent_changes.setdefault(run, []).extend(changes)
			continue
		person = reference.get("docname") if reference.get("doctype") == "User" else (None if version.owner == "Administrator" else version.owner)
		events.append({
			"at": str(version.creation),
			"kind": "edited",
			"actor": frappe.utils.get_fullname(person) if person else ("Listing Agent" if by_agent else "Alaiy"),
			"summary": "Edited the copy" if person else "The listing changed",
			"changes": changes,
			"note": None,
		})

	for n, r in enumerate(runs):
		feedback = r.get("feedback") or []
		if r.get("error"):
			kind, summary = "failed", "Couldn't write the draft"
		elif feedback:
			kind, summary = "revised", f"Wrote a new draft from {len(feedback)} comment{'' if len(feedback) == 1 else 's'}"
		else:
			kind, summary = "drafted", "Wrote the draft"
		actor = f"{frappe.utils.get_fullname(r['by'])}'s Claude" if r.get("by") else "Listing Agent"
		events.append({"at": r["at"], "kind": kind, "actor": actor, "summary": summary, "changes": agent_changes.get(n, []), "note": r.get("error")})

	for p in frappe.get_all(PROPOSAL, filters={"kind": "publish_listing", "sku": row.name}, fields=["status", "creation", "modified", "decided_by", "decided_on", "reject_reason", "error", "dry_run"], order_by="creation asc"):
		events.append({"at": str(p.creation), "kind": "proposed", "actor": "Sales Engine", "summary": "Sent for approval", "changes": [], "note": None})
		if p.decided_on and p.status in ("Approved", "Applied", "Failed", "Rejected"):
			rejected = p.status == "Rejected"
			events.append({
				"at": str(p.decided_on),
				"kind": "rejected" if rejected else "approved",
				"actor": frappe.utils.get_fullname(p.decided_by) if p.decided_by else "Someone",
				"summary": "Rejected the listing" if rejected else "Approved the listing",
				"changes": [],
				"note": p.reject_reason if rejected else None,
			})
		if p.status == "Applied":
			events.append({"at": str(p.modified), "kind": "applied", "actor": "Sales Engine", "summary": "Dry run: recorded the call to Amazon" if p.dry_run else "Created the listing on Amazon", "changes": [], "note": None})
		elif p.status == "Failed":
			events.append({"at": str(p.modified), "kind": "publish_failed", "actor": "Sales Engine", "summary": "Creating the listing on Amazon failed", "changes": [], "note": p.error})

	return sorted(events, key=lambda e: get_datetime(e["at"]), reverse=True)


def version_changes(data):
	"""A Version's changes the change log shows: fields as before and after, rows by their
	text as added and removed (a save that writes the same rows again changes nothing)."""
	changes = []
	for field, before, after in data.get("changed") or []:
		if field in LOGGED_FIELDS and (before or None) != (after or None):
			changes.append({"label": LOGGED_FIELDS[field], "before": before, "after": after})
	for table, (label, column) in LOGGED_ROWS.items():
		added = [r.get(column) for t, r in data.get("added") or [] if t == table and isinstance(r, dict) and r.get(column)]
		removed = [r.get(column) for t, r in data.get("removed") or [] if t == table and isinstance(r, dict) and r.get(column)]
		for t, _idx, _name, row_changes in data.get("row_changed") or []:
			if t != table:
				continue
			for field, before, after in row_changes or []:
				if field == column:
					removed.append(before)
					added.append(after)
		still = set(added) & set(removed)
		added = [value for value in added if value not in still]
		removed = [value for value in removed if value not in still]
		if added or removed:
			changes.append({"label": label, "added": added, "removed": removed})
	return changes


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


def last_revision(candidate, runs=None):
	"""The candidate's latest draft run that followed reviewer comments: when it ran, its
	error, the comment ids it was given and the agent's reply to each; None when no run had any."""
	if not candidate:
		return None
	runs = listing_runs(candidate) if runs is None else runs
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
