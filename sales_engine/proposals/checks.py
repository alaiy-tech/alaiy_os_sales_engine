import frappe
from alaiy_os_commerce.utils import as_administrator
from alaiy_os_connector_amazon_sp_api.spapi import listings

from sales_engine.sourcing.common import required
from sales_engine.sourcing.price import rupees

NO_PRICE = "not enough data (the retailer's price)"
NO_MAIN = "This draft has no main photo. Draft again, or ask for the variant's photo to be fixed."
LISTING_FIELDS = ("title", "description", "bullet_points", "keywords", "images")


def check(name, passed, reason):
	return {"check": name, "result": "pass" if passed else "fail", "reason": reason}


def decider_role(kind, payload):
	if kind in ("price_change", "restock_po", "place_ng_order"):
		return "Admin"
	if kind == "publish_listing" and not payload.get("fields"):
		return "Admin"
	return "Operations"


def role_changed(proposal):
	now = decider_role(proposal.kind, frappe.parse_json(proposal.payload or "{}"))
	if now != proposal.decider_role:
		return f"the deciding role changed since approval: now {now}"


def sourced_row(sku):
	name = frappe.db.get_value("Sourcing Candidate Variant", {"item": sku, "parenttype": "Sourcing Candidate"}, "name", order_by="creation desc") if sku else None
	return frappe.get_doc("Sourcing Candidate Variant", name) if name else None


def price_checks(row, new_price, gates):
	if not (row.sva and row.asp):
		return [check("Priced", False, f"Variant {row.variant_id} is not priced.")], {}
	if new_price <= 0:
		return [check("Price", False, "A price must be above ₹0.")], {}
	price, sva, cap = rupees(new_price), rupees(row.sva), rupees(gates.price_cap)
	at_sva, under_cap = new_price >= row.sva, new_price < gates.price_cap
	return [
		check("Retailer's price", at_sva, f"{price} is {'at or above' if at_sva else 'below'} the retailer's price {sva}"),
		check("Price cap", under_cap, f"{price} is {'under' if under_cap else 'above'} the {cap} cap"),
	], {"asp": new_price}


def run(proposal):
	payload = frappe.parse_json(proposal.payload or "{}")
	kind = proposal.kind

	if kind == "list_product":
		gates = frappe.get_single("Sourcing Gates")
		required(gates, "price_cap")
		row = sourced_row(proposal.sku)
		if not row:
			return [{"check": "Sourced SKU", "result": "fail", "reason": "not a sourced SKU", "refuse": True}]
		return price_checks(row, payload["price"], gates)[0]

	if kind == "price_change":
		gates = frappe.get_single("Sourcing Gates")
		required(gates, "price_cap")
		row = sourced_row(proposal.sku)
		if not (row and row.sva):
			return [{"check": "Cost", "result": "not enough data", "reason": NO_PRICE, "refuse": True}]
		return [{"check": "Cost", "result": "pass", "reason": f"the retailer's price is {rupees(row.sva)}", "refuse": True}, *price_checks(row, payload["price"], gates)[0]]

	if kind in ("place_ng_order", "restock_po"):
		row = sourced_row(proposal.sku)
		if row:
			results = [{"check": "NayaGlobal variant", "result": "pass", "reason": f"NayaGlobal variant {row.variant_id}", "refuse": True}]
		else:
			results = [{"check": "NayaGlobal variant", "result": "fail", "reason": f"{proposal.sku} has no NayaGlobal variant", "refuse": True}]
		if kind == "place_ng_order" and not proposal.sales_order_item:
			results.append({"check": "Order line", "result": "fail", "reason": "no order line", "refuse": True})
		return results

	if kind == "publish_listing":
		other = [field for field in payload.get("fields") or {} if field not in LISTING_FIELDS]
		if other:
			return [{"check": "Listing fields", "result": "fail", "reason": f"a listing edit may change only {', '.join(LISTING_FIELDS)}; not {', '.join(other)}", "refuse": True}]
		if frappe.db.get_value("Amazon Product Listing", proposal.sku, "asin"):
			return []
		results = []
		children = frappe.get_all("Amazon Product Listing", {"parent_listing": proposal.sku}, pluck="name", order_by="name asc")
		for sku in [proposal.sku, *children]:
			which = f"{sku}: " if children and sku != proposal.sku else ""
			if not frappe.db.exists("Amazon Listing Image", {"parenttype": "Amazon Product Listing", "parent": sku, "is_main": 1}):
				results.append(check("Main photo", False, which + NO_MAIN))
			with as_administrator():
				preview = listings.preview_asin_creation(sku)
			if preview["ready"]:
				results.append(check("ASIN creation", True, which + "ready to create the ASIN"))
			else:
				results.append(check("ASIN creation", False, which + "; ".join(preview["blockers"])))
		return results

	return []
