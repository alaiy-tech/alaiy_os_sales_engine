import frappe
from alaiy_os_commerce.curation import make_item_as_system
from frappe.utils import cint, now_datetime

from sales_engine.listing import draft
from sales_engine.proposals import checks, create, decide
from sales_engine.sourcing import nayaglobal
from sales_engine.sourcing.common import design, gap, required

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


def decided_design(candidate, design_id):
	found = design(candidate, design_id)
	if not found:
		frappe.throw(f"{candidate.name} has no design {design_id}.")
	if found.decision:
		frappe.throw(f"Design {design_id} is already {found.decision.lower()}.")
	if found.outcome not in ("Matched", "Gap"):
		frappe.throw(f"Design {design_id} is {found.outcome}; there is nothing to decide.")
	return found


def close(candidate):
	open_designs = [d for d in candidate.designs if d.outcome in ("Matched", "Gap") and any(row.passed for row in candidate.variants if row.design == d.design)]
	if any(not d.decision for d in open_designs):
		return
	approved = any(d.decision == "Approved" for d in candidate.designs)
	candidate.status = "Approved" if approved else "Rejected"
	if not approved:
		candidate.reject_reason = "; ".join(d.reject_reason for d in candidate.designs if d.decision == "Rejected")
	candidate.decided_by = frappe.session.user
	candidate.decided_on = now_datetime()


@frappe.whitelist(methods=["POST"])
def approve(candidate, design, keep, prices, paired_ok, no_approval_needed):
	keep = frappe.parse_json(keep) if isinstance(keep, str) else keep
	prices = frappe.parse_json(prices) if isinstance(prices, str) else (prices or {})
	candidate = decidable(candidate)
	chosen = decided_design(candidate, design)
	new = chosen.outcome == "Gap"
	if new and candidate.listing_status != "Drafted":
		frappe.throw(NOT_DRAFTED.get(candidate.listing_status, NOT_DRAFTED[None]))
	if not (cint(paired_ok) and cint(no_approval_needed)):
		frappe.throw("Tick both boxes: the Amazon pairing is right, and the product needs no Amazon approval.")
	rows = {row.variant_id: row for row in candidate.variants if row.passed and row.design == chosen.design}
	if not keep or any(variant_id not in rows for variant_id in keep):
		frappe.throw(f"Keep at least one of design {chosen.design}'s passing variants.")
	undrafted = [v for v in keep if new and not (rows[v].item and frappe.db.exists("Amazon Product Listing", rows[v].item))]
	if undrafted:
		frappe.throw(f"Variant {', '.join(undrafted)} has no listing draft; draft the listing again, then approve.")
	gates = frappe.get_single("Sourcing Gates")
	required(gates, "stock_buffer", "max_listed_qty", "fulfillment_channel")

	for variant_id, new_price in prices.items():
		if variant_id not in rows:
			frappe.throw(f"Variant {variant_id} is not one of design {chosen.design}'s passing variants.")
		reprice(rows[variant_id], float(new_price), gates)

	stock = {variant["id"]: variant.get("stock") for variant in nayaglobal.product_detail(candidate.offer_id)["variants"]}
	offers = {variant_id: kept_offer(candidate, rows[variant_id], gates, stock.get(variant_id)) for variant_id in keep}

	chosen.decision = "Approved"
	if new:
		discard_drafts(row for row in rows.values() if not row.kept)
		for offer in offers.values():
			frappe.db.set_value("Amazon Product Listing", offer["sku"], {"price": offer["price"], "quantity": offer["quantity"]})
	close(candidate)
	candidate.save(ignore_permissions=True)

	decision = {"status": "Approved", "decided_by": frappe.session.user, "decided_on": now_datetime(), "sourcing_candidate": candidate.name}
	if new:
		proposals = [
			create.create("publish_listing", candidate.customer, "sourcing", {}, f"Draft approved on the sourcing card for {candidate.name}", sku=offer["sku"], variant_id=variant_id, **decision)
			for variant_id, offer in offers.items()
		]
	else:
		proposals = [
			create.create("list_product", candidate.customer, "sourcing", offer, f"Approved on the sourcing card for {candidate.name}", sku=offer["sku"], variant_id=variant_id, **decision)
			for variant_id, offer in offers.items()
		]
	for proposal in proposals:
		decide.queue_apply(proposal.name)
	return {"items": [offer["sku"] for offer in offers.values()], "proposals": [proposal.name for proposal in proposals]}


def kept_offer(candidate, row, gates, stock):
	if stock is None and gates.require_stock:
		frappe.throw(f"NayaGlobal gives no stock for variant {row.variant_id}; approve again once it does.")
	item = row.item or make_item_as_system(row.supplier_product)
	frappe.db.set_value("Item", item, "valuation_rate", row.landed_cost)
	row.stock = stock or 0
	row.stock_read_at = now_datetime()
	row.kept = 1
	row.item = item
	row.listed_qty = gates.max_listed_qty if stock is None else max(0, min(row.stock - gates.stock_buffer, gates.max_listed_qty))
	offer = {
		"sku": item,
		"asin": row.asin,
		"product_type": row.product_type,
		"price": row.launch_price,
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


@frappe.whitelist(methods=["POST"])
def reject(candidate, design, reason):
	candidate = decidable(candidate)
	chosen = decided_design(candidate, design)
	if not (reason or "").strip():
		frappe.throw("Give a reason to reject.")
	chosen.decision = "Rejected"
	chosen.reject_reason = reason.strip()
	if chosen.outcome == "Gap":
		discard_drafts(row for row in candidate.variants if row.design == chosen.design)
	close(candidate)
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


def discard_drafts(rows):
	for row in rows:
		if row.item and frappe.db.get_value("Amazon Product Listing", {"name": row.item, "asin": ("is", "not set"), "listing_status": "incomplete"}):
			frappe.delete_doc("Amazon Product Listing", row.item, ignore_permissions=True)
		row.item = None
