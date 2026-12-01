import frappe
from alaiy_os_commerce import catalogue_api
from frappe.utils import cint, now_datetime

from sales_engine.listing import draft
from sales_engine.proposals import checks, create, decide
from sales_engine.sourcing import price
from sales_engine.sourcing.common import gap, required

NOT_DRAFTED = {
	"Drafting": "The listing is still being drafted; approve it once the draft is ready.",
	"Failed": "The listing draft failed; draft it again, then approve.",
	None: "The listing has not been drafted yet; draft it, then approve.",
}


def shown_candidate(name):
	candidate = frappe.get_doc("Sourcing Candidate", name)
	if candidate.status != "Shown":
		frappe.throw(f"Sourcing Candidate {name} is {candidate.status}, not waiting for a decision.")
	return candidate


def decidable(name):
	candidate = shown_candidate(name)
	if not decide.may_decide("Operations", candidate.customer, frappe.session.user):
		frappe.throw("You may not decide this product", frappe.PermissionError)
	return candidate


@frappe.whitelist(methods=["POST"])
def approve(candidate, keep, prices, paired_ok, no_approval_needed):
	keep = frappe.parse_json(keep) if isinstance(keep, str) else keep
	prices = frappe.parse_json(prices) if isinstance(prices, str) else (prices or {})
	candidate = decidable(candidate)
	if candidate.listing_status == "Drafting" and any(row.passed and gap(candidate, row) for row in candidate.variants):
		frappe.throw(NOT_DRAFTED["Drafting"])
	if not (cint(paired_ok) and cint(no_approval_needed)):
		frappe.throw("Tick both boxes: the Amazon pairing is right, and the product needs no Amazon approval.")
	rows = {row.variant_id: row for row in candidate.variants if row.passed}
	if not keep or any(variant_id not in rows for variant_id in keep):
		frappe.throw("Keep at least one of the product's passing variants.")
	new_kept = [v for v in keep if gap(candidate, rows[v])]
	if new_kept and candidate.listing_status != "Drafted":
		frappe.throw(NOT_DRAFTED.get(candidate.listing_status, NOT_DRAFTED[None]))
	undrafted = [v for v in new_kept if not (rows[v].item and frappe.db.exists("Amazon Product Listing", draft.child_sku(candidate, rows[v])))]
	if undrafted:
		frappe.throw(f"Variant {', '.join(undrafted)} has no listing draft; draft the listing again, then approve.")
	if any(frappe.db.get_value("Amazon Product Listing", draft.child_sku(candidate, rows[v]), "parent_listing") for v in new_kept):
		frappe.throw("variation families are not supported by the connector yet")
	gates = frappe.get_single("Sourcing Gates")
	required(gates, "stock_buffer", "max_listed_qty", "fulfillment_channel", "price_cap")

	for variant_id, new_price in prices.items():
		if variant_id not in rows:
			frappe.throw(f"Variant {variant_id} is not one of the product's passing variants.")
		reprice(rows[variant_id], float(new_price), gates)

	stock = {str(variant["id"]): variant.get("stock") for variant in catalogue_api.detail(candidate.offer_id)["variants"]}
	offers = {variant_id: kept_offer(candidate, rows[variant_id], gates, stock.get(variant_id)) for variant_id in keep}

	candidate.status = "Approved"
	candidate.decided_by = frappe.session.user
	candidate.decided_on = now_datetime()
	if candidate.new_listing:
		discard_drafts(draft.child_sku(candidate, row) for row in candidate.variants if row.item and gap(candidate, row) and not row.kept)
		for variant_id in new_kept:
			frappe.db.set_value("Amazon Product Listing", offers[variant_id]["sku"], {"price": offers[variant_id]["price"], "quantity": offers[variant_id]["quantity"]})
	candidate.save(ignore_permissions=True)

	decision = {"status": "Approved", "decided_by": candidate.decided_by, "decided_on": candidate.decided_on, "sourcing_candidate": candidate.name}
	proposals = [
		create.create("publish_listing", candidate.customer, "sourcing", {}, f"Draft approved on the sourcing card for {candidate.name}", sku=offer["sku"], variant_id=variant_id, **decision)
		if variant_id in new_kept else
		create.create("list_product", candidate.customer, "sourcing", offer, f"Approved on the sourcing card for {candidate.name}", sku=offer["sku"], variant_id=variant_id, **decision)
		for variant_id, offer in offers.items()
	]
	for proposal in proposals:
		decide.queue_apply(proposal.name)
	return {"items": [offer["sku"] for offer in offers.values()], "proposals": [proposal.name for proposal in proposals]}


def kept_offer(candidate, row, gates, stock):
	if stock is None and gates.require_stock:
		frappe.throw(f"NayaGlobal gives no stock for variant {row.variant_id}; approve again once it does.")
	if not row.item:
		frappe.throw(f"Variant {row.variant_id} has no Item; it was priced before Items were made at pricing.")
	if not (row.sva and row.asp):
		frappe.throw(f"Variant {row.variant_id} is not priced.")
	row.stock = stock or 0
	row.stock_read_at = now_datetime()
	row.kept = 1
	row.listed_qty = 0 if stock is None else max(0, min(row.stock - gates.stock_buffer, gates.max_listed_qty))
	offer = {
		"sku": draft.child_sku(candidate, row) if gap(candidate, row) else row.item,
		"asin": row.asin,
		"product_type": row.product_type,
		"price": row.asp,
		"quantity": row.listed_qty,
		"condition": "new_new",
		"fulfillment_channel": gates.fulfillment_channel,
	}
	if not gap(candidate, row):
		row.offer = frappe.as_json(offer)
	return offer


def reprice(row, new_price, gates):
	results, values = checks.price_checks(row, new_price, gates)
	failed = next((c["reason"] for c in results if c["result"] != "pass"), None)
	if failed:
		frappe.throw(failed)
	row.update(values)
	price.set_buy_box_gap(row)


@frappe.whitelist(methods=["POST"])
def reject(candidate, reason):
	candidate = decidable(candidate)
	if not (reason or "").strip():
		frappe.throw("Give a reason to reject.")
	candidate.status = "Rejected"
	candidate.reject_reason = reason.strip()
	candidate.decided_by = frappe.session.user
	candidate.decided_on = now_datetime()
	if candidate.new_listing:
		discard_drafts([draft.child_sku(candidate, row) for row in candidate.variants if row.item] + [draft.parent_sku(candidate)])
	candidate.save(ignore_permissions=True)


@frappe.whitelist(methods=["POST"])
def draft_again(candidate):
	candidate = decidable(candidate)
	if not candidate.new_listing:
		frappe.throw(f"{candidate.name} joins listings already on Amazon; it has no draft.")
	if candidate.listing_status == "Drafting":
		frappe.throw("The listing is being drafted now.")
	draft.queue(candidate.name)
	return {"queued": True}


def discard_drafts(skus):
	for sku in skus:
		if sku and frappe.db.get_value("Amazon Product Listing", {"name": sku, "asin": ("is", "not set"), "listing_status": "incomplete"}):
			frappe.delete_doc("Amazon Product Listing", sku, ignore_permissions=True)
