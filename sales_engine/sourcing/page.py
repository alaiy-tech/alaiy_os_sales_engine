from urllib.parse import quote

import frappe
from alaiy_os import image_store
from alaiy_os_commerce.permissions import allowed_customers

from sales_engine.sourcing import match
from sales_engine.sourcing.common import missing, retailer

ROLES = ["Operations", "Retailer", "Admin", "System Manager"]
STAFF = {"Operations", "Admin", "System Manager"}
SEES_NET = {"Admin", "System Manager"}


def sees_net():
	return bool(SEES_NET & set(frappe.get_roles()))


def without_net(value):
	if isinstance(value, dict):
		return {key: without_net(v) for key, v in value.items() if not key.startswith("net_")}
	if isinstance(value, list):
		return [without_net(v) for v in value]
	return value


def for_user(value):
	return value if sees_net() else without_net(value)


def amazon_url(asin):
	return f"https://www.amazon.in/dp/{asin}"


def keepa_url(asin):
	return f"https://keepa.com/#!product/10-{asin}"


@frappe.whitelist()
def cards():
	frappe.only_for(ROLES)
	customer = retailer()
	if not STAFF & set(frappe.get_roles()) and customer not in allowed_customers(frappe.session.user):
		frappe.throw("You may not see this store's products", frappe.PermissionError)
	chosen = {row.field for row in frappe.get_single("Sales Engine Settings").card_fields}
	gates = frappe.get_single("Sourcing Gates")
	rates = {row.category: row for row in gates.gst_rates}
	names = frappe.get_all("Sourcing Candidate", filters={"customer": customer, "status": "Shown"}, order_by="rank asc", pluck="name")
	return for_user([card(frappe.get_doc("Sourcing Candidate", name), chosen, gates.net_gate_pct, rates) for name in names])


def card(candidate, chosen, net_gate, rates):
	passing = [row for row in candidate.variants if row.passed]
	first = frappe.get_doc("Supplier Product", passing[0].supplier_product) if passing and passing[0].supplier_product else None
	out = {"name": candidate.name, "offer_id": candidate.offer_id, "rank": candidate.rank, "score": candidate.score, "title": first.title if first else None, "new_listing": bool(candidate.new_listing)}
	rate = rates.get(candidate.category)
	out.update(hs_code=rate.hs_code if rate else None, gst_rate=rate.rate if rate else None)
	if "ng_images" in chosen:
		out["ng_images"] = [row.image_url for row in first.images] if first else []
	if "ng_supplier_scores" in chosen:
		out["ng_supplier_scores"] = {"rating": first.supplier_rating if first else None}
	if "ng_monthly_sales" in chosen:
		out["ng_monthly_sales"] = first.monthly_sales if first else None
	out["designs"] = [design(d, [row for row in passing if row.design == d.design]) for d in candidate.designs]
	if "checks" in chosen:
		out["checks"] = [{"step": c.step, "check": c.check, "variant_id": c.variant_id, "result": c.result, "reason": c.reason} for c in candidate.checks]
	out["variants"] = [variant(row, chosen, net_gate) for row in passing]
	if candidate.new_listing:
		out.update(listing_status=candidate.listing_status or None, listing_error=candidate.listing_error, drafts=drafts(passing))
	return out


def design(row, members):
	photo = (match.images(members[0].supplier_product) or [None])[0] if members and members[0].supplier_product else None
	return {
		"design": row.design,
		"label": row.label,
		"image_url": photo,
		"phrases": frappe.parse_json(row.phrases or "[]"),
		"outcome": row.outcome,
		"reason": row.outcome_reason,
		"parent_asin": row.parent_asin,
		"family_url": amazon_url(row.parent_asin) if row.parent_asin else None,
		"evidence_asin": row.evidence_asin,
		"evidence_url": amazon_url(row.evidence_asin) if row.evidence_asin else None,
		"decision": row.decision or None,
		"reject_reason": row.reject_reason,
		"variant_ids": [member.variant_id for member in members],
	}


def drafts(rows):
	out = []
	for row in rows:
		listing = frappe.db.get_value("Amazon Product Listing", row.item, ["title", "review_notes", "not_listable"], as_dict=True) if row.item else None
		if not listing:
			continue
		main = frappe.db.get_value("Amazon Listing Image", {"parenttype": "Amazon Product Listing", "parent": row.item, "is_main": 1}, "image_url")
		out.append({
			"variant_id": row.variant_id,
			"sku": row.item,
			"title": listing.title,
			"main_image": image_store.viewable_url(main) if main else None,
			"review_notes": [line for line in (listing.review_notes or "").splitlines() if line.strip()],
			"not_listable": listing.not_listable,
			"url": f"/channels/amazon/drafts/{quote(row.item, safe='')}",
		})
	return out


def variant(row, chosen, net_gate):
	out = {"variant_id": row.variant_id, "design": row.design, "options": frappe.parse_json(row.options or "{}")}
	if "variant_stock" in chosen:
		out.update(stock=None if "stock" in missing(row) else row.stock, stock_read_at=row.stock_read_at)
	if "variant_amazon" in chosen:
		out.update(
			asin=row.asin,
			asin_attributes=frappe.parse_json(row.asin_attributes or "{}"),
			asin_image=row.asin_image,
			buy_box=row.buy_box,
			lowest_new=row.lowest_new,
			offers=row.offers,
			pair_reason=row.pair_reason,
			amazon_url=amazon_url(row.asin) if row.asin else None,
			keepa_url=keepa_url(row.asin or row.similar_asin) if (row.asin or row.similar_asin) else None,
			similar_asin=row.similar_asin,
			similar_url=amazon_url(row.similar_asin) if row.similar_asin else None,
		)
	if "variant_demand" in chosen:
		out.update(bsr=row.bsr, monthly_sold=row.monthly_sold, rating=row.rating, reviews=row.reviews, lane=row.lane)
	if "variant_money" in chosen:
		out.update(
			launch_price=row.launch_price,
			cost_lines=frappe.parse_json(row.cost_lines or "{}"),
			landed_cost=row.landed_cost,
			amazon_fees=row.amazon_fees,
			gross_margin=row.gross_margin,
			gross_margin_pct=row.gross_margin_pct,
			passes_net_gate="pass" if row.net_margin_pct is not None and net_gate is not None and row.net_margin_pct >= net_gate else "fail",
			net_margin=row.net_margin,
			net_margin_pct=row.net_margin_pct,
		)
	return out
