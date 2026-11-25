import frappe
from frappe.utils import cint, now_datetime

from sales_engine.sourcing import nayaglobal, price
from sales_engine.sourcing.common import required
from sales_engine.sourcing.gates import chargeable_kg

DECIDERS = ["Operations", "System Manager"]


def shown_candidate(name):
	candidate = frappe.get_doc("Sourcing Candidate", name)
	if candidate.status != "Shown":
		frappe.throw(f"Sourcing Candidate {name} is {candidate.status}, not waiting for a decision.")
	return candidate


@frappe.whitelist(methods=["POST"])
def approve(candidate, keep, prices, paired_ok, no_approval_needed):
	frappe.only_for(DECIDERS)
	keep = frappe.parse_json(keep) if isinstance(keep, str) else keep
	prices = frappe.parse_json(prices) if isinstance(prices, str) else (prices or {})
	candidate = shown_candidate(candidate)
	if not (cint(paired_ok) and cint(no_approval_needed)):
		frappe.throw("Tick both boxes: the Amazon pairing is right, and the product needs no Amazon approval.")
	rows = {row.variant_id: row for row in candidate.variants if row.passed}
	if not keep or any(variant_id not in rows for variant_id in keep):
		frappe.throw("Keep at least one of the product's passing variants.")
	gates = frappe.get_single("Sourcing Gates")
	required(gates, "stock_buffer", "max_listed_qty", "fulfillment_channel")

	for variant_id, new_price in prices.items():
		if variant_id not in rows:
			frappe.throw(f"Variant {variant_id} is not one of the product's passing variants.")
		reprice(rows[variant_id], float(new_price), gates)

	stock = {variant["id"]: variant.get("stock") for variant in nayaglobal.product_detail(candidate.offer_id)["variants"]}
	items = []
	for variant_id in keep:
		row = rows[variant_id]
		if stock.get(variant_id) is None and gates.require_stock:
			frappe.throw(f"NayaGlobal gives no stock for variant {variant_id}; approve again once it does.")
		item = frappe.get_doc("Supplier Product", row.supplier_product).make_item()
		frappe.db.set_value("Item", item, "valuation_rate", row.landed_cost)
		row.stock = stock[variant_id] or 0
		row.stock_read_at = now_datetime()
		quantity = gates.max_listed_qty if stock[variant_id] is None else max(0, min(row.stock - gates.stock_buffer, gates.max_listed_qty))
		row.kept = 1
		row.item = item
		row.listed_qty = quantity
		if candidate.new_listing:
			items.append(item)
			continue
		row.offer = frappe.as_json({
			"sku": item,
			"asin": row.asin,
			"product_type": row.product_type,
			"price": row.launch_price,
			"quantity": quantity,
			"condition": "new_new",
			"fulfillment_channel": gates.fulfillment_channel,
		})
		items.append(item)

	candidate.status = "Approved"
	candidate.decided_by = frappe.session.user
	candidate.decided_on = now_datetime()
	if candidate.new_listing:
		candidate.listing_status = "Drafting"
	candidate.save(ignore_permissions=True)
	if candidate.new_listing:
		frappe.enqueue("sales_engine.listing.draft.run", queue="long", candidate=candidate.name, enqueue_after_commit=True)
	return {"items": items}


def reprice(row, new_price, gates):
	if new_price <= 0:
		frappe.throw("A price must be above ₹0.")
	if new_price > gates.price_cap:
		frappe.throw(f"₹{new_price:g} is above the price cap ₹{gates.price_cap:g}.")
	competitor = row.buy_box or row.lowest_new
	if competitor and new_price > competitor:
		frappe.throw(f"₹{new_price:g} is above the Amazon price ₹{competitor:g} for {row.asin}.")
	kg = chargeable_kg(frappe.get_doc("Supplier Product", row.supplier_product), gates)

	def at(value):
		fee = price.amazon_fee(row.asin or row.similar_asin, value, kg, gates)
		if fee is None:
			frappe.throw(f"No Amazon fee estimate for {row.asin} at ₹{value:g}; try again later.")
		return fee, price.margins(value, fee, row.landed_cost, row.gst_rate, gates)

	fee, m = at(new_price)
	if not price.passes(m, gates):
		frappe.throw(f"₹{new_price:g} for {row.asin} fails the margin gates (gross {m['gross_pct']}%).")
	if new_price > price.FEE_BAND_TOP and m["net"] < at(price.BELOW_FEE_BAND)[1]["net"]:
		frappe.throw(f"₹{new_price:g} earns less than ₹{price.BELOW_FEE_BAND}: above ₹{price.FEE_BAND_TOP} the referral fee takes more than the price adds.")
	row.update({
		"launch_price": new_price,
		"amazon_fees": round(fee, 2),
		"gross_margin": m["gross"],
		"gross_margin_pct": m["gross_pct"],
		"net_margin": m["net"],
		"net_margin_pct": m["net_pct"],
	})


@frappe.whitelist(methods=["POST"])
def reject(candidate, reason):
	frappe.only_for(DECIDERS)
	candidate = shown_candidate(candidate)
	if not (reason or "").strip():
		frappe.throw("Give a reason to reject.")
	candidate.status = "Rejected"
	candidate.reject_reason = reason.strip()
	candidate.decided_by = frappe.session.user
	candidate.decided_on = now_datetime()
	candidate.save(ignore_permissions=True)
