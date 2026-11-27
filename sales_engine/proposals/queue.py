from urllib.parse import quote

import frappe
from alaiy_os_commerce.permissions import allowed_customers

from sales_engine.proposals.decide import PRICED_KINDS, may_decide
from sales_engine.sourcing.page import for_user, sees_net

PROPOSAL = "Sales Engine Proposal"
FIELDS = ["name", "kind", "status", "decider_role", "customer", "sku", "sourcing_candidate", "payload", "why", "checks_at_creation", "dry_run", "result", "error", "reject_reason"]


def money(value):
	if value is None:
		return "—"
	return "₹" + frappe.utils.fmt_money(value, precision=0 if float(value).is_integer() else 2, format="#,##,###.##")


def words(proposal):
	payload = frappe.parse_json(proposal.payload or "{}")
	kind, sku = proposal.kind, proposal.sku
	listing = (frappe.db.get_value("Amazon Product Listing", sku, ["asin", "price", "quantity"], as_dict=True) if sku else None) or frappe._dict()
	if kind == "price_change":
		before = payload["price_before"] if "price_before" in payload else listing.price
		return f"Price {money(before)} → {money(payload.get('price'))}"
	if kind == "list_product" and payload.get("new_asin"):
		return f"Draft a new Amazon listing for {proposal.sourcing_candidate}"
	if kind == "list_product":
		return f"List {sku} on {payload.get('asin')} at {money(payload.get('price'))}, quantity {payload.get('quantity')}"
	if kind == "pause":
		before = payload["quantity_before"] if "quantity_before" in payload else listing.quantity
		return f"Pause {listing.asin or sku} (quantity {'—' if before is None else before} → 0)"
	if kind == "resume":
		return f"Resume {listing.asin or sku}"
	if kind == "publish_listing":
		asin = payload["had_asin"] if "had_asin" in payload else listing.asin
		if asin:
			return f"Update {asin}: {', '.join(payload.get('fields') or {}) or 'no fields'}"
		return f"Create a new ASIN for {sku}"
	if kind == "place_ng_order":
		return f"NayaGlobal order: {payload.get('quantity')} × variant {payload.get('variant_id')}"
	if kind == "restock_po":
		return f"NayaGlobal restock: {payload.get('quantity')} × variant {payload.get('variant_id')}"
	if kind == "add_variants":
		return f"Add variants {', '.join(payload.get('variant_ids') or [])} of {proposal.sourcing_candidate}"
	return kind


def title(proposal):
	if proposal.sku:
		return frappe.db.get_value("Item", proposal.sku, "item_name")
	if proposal.sourcing_candidate:
		supplier_product = frappe.db.get_value("Sourcing Candidate Variant", {"parent": proposal.sourcing_candidate, "parenttype": "Sourcing Candidate", "supplier_product": ("is", "set")}, "supplier_product", order_by="idx asc")
		return frappe.db.get_value("Supplier Product", supplier_product, "title") if supplier_product else None


@frappe.whitelist()
def changes():
	user = frappe.session.user
	rows = [p for p in frappe.get_all(PROPOSAL, {"status": "Open"}, FIELDS, order_by="creation desc") if may_decide(p.decider_role, p.customer, user)]
	return for_user([{
		"name": p.name,
		"kind": p.kind,
		"sku": p.sku,
		"title": title(p),
		"words": words(p),
		"why": p.why,
		"checks": frappe.parse_json(p.checks_at_creation or "[]"),
		"price_editable": p.kind in PRICED_KINDS and not frappe.parse_json(p.payload or "{}").get("new_asin"),
		"draft_url": f"/channels/amazon/drafts/{quote(p.sku, safe='')}" if p.kind == "publish_listing" and p.sku else None,
	} for p in rows])


@frappe.whitelist()
def recent():
	user = frappe.session.user
	filters = {"status": ("in", ["Applied", "Failed", "Rejected"])}
	if not sees_net():
		if "Retailer" not in frappe.get_roles():
			return []
		filters["customer"] = ("in", allowed_customers(user) or [""])
	rows = frappe.get_all(PROPOSAL, filters, FIELDS, order_by="modified desc", limit=50)
	return for_user([{
		"name": p.name,
		"kind": p.kind,
		"sku": p.sku,
		"status": p.status,
		"dry_run": p.dry_run,
		"result": frappe.parse_json(p.result) if p.result else None,
		"error": p.error,
		"reject_reason": p.reject_reason,
		"words": words(p),
		"can_reapprove": p.status == "Failed" and may_decide(p.decider_role, p.customer, user),
	} for p in rows])
