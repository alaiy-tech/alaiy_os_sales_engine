import frappe
from alaiy_os_commerce.utils import as_administrator
from alaiy_os_connector_amazon_sp_api.spapi import listings, pricing

from sales_engine.sourcing import price
from sales_engine.sourcing.common import required
from sales_engine.sourcing.gates import chargeable_kg
from sales_engine.sourcing.product import variant_values

NO_COST = "not enough data (landed cost or weight)"
NO_MAIN = "This draft has no main photo. Draft again, or ask for the variant's photo to be fixed."
LISTING_FIELDS = ("title", "description", "bullet_points", "keywords", "images")


def check(name, passed, reason):
	return {"check": name, "result": "pass" if passed else "fail", "reason": reason}


def decider_role(kind, payload):
	if kind in ("price_change", "restock_po", "place_ng_order"):
		return "Admin"
	return "Operations"


def role_changed(proposal):
	now = decider_role(proposal.kind, frappe.parse_json(proposal.payload or "{}"))
	if now != proposal.decider_role:
		return f"the deciding role changed since approval: now {now}"


def sourced_row(sku):
	name = frappe.db.get_value("Sourcing Candidate Variant", {"item": sku, "parenttype": "Sourcing Candidate"}, "name", order_by="creation desc") if sku else None
	return frappe.get_doc("Sourcing Candidate Variant", name) if name else None


def fresh_buy_box(asin):
	if not asin:
		return None, "no ASIN"
	settings = frappe.get_single("Sales Engine Settings")
	required(settings, "store_connection")
	summary = pricing.competitive_summary([asin], connection=settings.store_connection).get(asin)
	if summary and summary.get("is_ours"):
		return None, "we hold the Buy Box"
	if not summary or not summary.get("buy_box_price"):
		return None, "no Buy Box"
	return summary["buy_box_price"], f"Buy Box ₹{summary['buy_box_price']:g}"


def price_checks(row, new_price, gates):
	if new_price <= 0:
		return [check("Price cap", False, "a price must be above ₹0")], {}
	if new_price > gates.price_cap:
		results = [check("Price cap", False, f"₹{new_price:g} is above the price cap ₹{gates.price_cap:g}")]
	else:
		results = [check("Price cap", True, f"₹{new_price:g} is within the price cap ₹{gates.price_cap:g}")]

	competitor, reason = fresh_buy_box(row.asin)
	if competitor and new_price > competitor:
		results.append(check("Amazon price", False, f"₹{new_price:g} is above the Amazon price ₹{competitor:g} for {row.asin}"))
	elif competitor:
		results.append(check("Amazon price", True, f"₹{new_price:g} is not above the Amazon price ₹{competitor:g}"))
	else:
		results.append(check("Amazon price", True, reason))

	asin = row.asin or row.similar_asin
	kg = chargeable_kg(variant_values(frappe.get_doc("Sourcing Candidate", row.parent), row.variant_id), gates)
	fee = price.amazon_fee(asin, new_price, kg, gates)
	if fee is None:
		results.append({"check": "Margin", "result": "not enough data", "reason": f"no Amazon fee estimate for {asin} at ₹{new_price:g}; try again later"})
		return results, {}
	m = price.margins(new_price, fee, row.landed_cost, row.gst_rate, gates)
	if m["gross_pct"] >= gates.gross_gate_pct:
		results.append(check("Gross margin", True, f"gross margin {m['gross_pct']}%"))
	else:
		results.append(check("Gross margin", False, f"gross margin {m['gross_pct']}% at ₹{new_price:g} is below the {gates.gross_gate_pct:g}% gate"))
	net_passes = m["net_pct"] >= gates.net_gate_pct
	results.append(check("Net margin", net_passes, "net margin gate passes" if net_passes else "net margin gate fails"))

	if new_price > price.FEE_BAND_TOP:
		below_fee = price.amazon_fee(asin, price.BELOW_FEE_BAND, kg, gates)
		if below_fee is None:
			results.append({"check": "Fee band", "result": "not enough data", "reason": f"no Amazon fee estimate for {asin} at ₹{price.BELOW_FEE_BAND}; try again later"})
		elif m["net"] < price.margins(price.BELOW_FEE_BAND, below_fee, row.landed_cost, row.gst_rate, gates)["net"]:
			results.append(check("Fee band", False, f"₹{new_price:g} earns less than ₹{price.BELOW_FEE_BAND}: above ₹{price.FEE_BAND_TOP} the referral fee takes more than the price adds"))
		else:
			results.append(check("Fee band", True, f"₹{new_price:g} earns more than ₹{price.BELOW_FEE_BAND}"))
	else:
		results.append(check("Fee band", True, f"₹{new_price:g} is not above ₹{price.FEE_BAND_TOP}"))

	return results, {
		"launch_price": new_price,
		"amazon_fees": round(fee, 2),
		"gross_margin": m["gross"],
		"gross_margin_pct": m["gross_pct"],
		"net_margin": m["net"],
		"net_margin_pct": m["net_pct"],
	}


def run(proposal):
	payload = frappe.parse_json(proposal.payload or "{}")
	kind = proposal.kind

	if kind == "list_product":
		gates, _ = price.price_gates()
		row = sourced_row(proposal.sku)
		if not row:
			return [{"check": "Sourced SKU", "result": "fail", "reason": "not a sourced SKU", "refuse": True}]
		return price_checks(row, payload["price"], gates)[0]

	if kind == "price_change":
		gates, _ = price.price_gates()
		row = sourced_row(proposal.sku)
		if not (row and row.landed_cost and chargeable_kg(variant_values(frappe.get_doc("Sourcing Candidate", row.parent), row.variant_id), gates)):
			return [{"check": "Cost", "result": "not enough data", "reason": NO_COST, "refuse": True}]
		return [{"check": "Cost", "result": "pass", "reason": "landed cost and weight are set", "refuse": True}, *price_checks(row, payload["price"], gates)[0]]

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
		if not frappe.db.exists("Amazon Listing Image", {"parenttype": "Amazon Product Listing", "parent": proposal.sku, "is_main": 1}):
			results.append(check("Main photo", False, NO_MAIN))
		with as_administrator():
			preview = listings.preview_asin_creation(proposal.sku)
		if preview["ready"]:
			return [*results, check("ASIN creation", True, "ready to create the ASIN")]
		return [*results, check("ASIN creation", False, "; ".join(preview["blockers"]))]

	return []
