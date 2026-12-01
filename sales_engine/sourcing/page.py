from urllib.parse import quote

import frappe
from alaiy_os import image_store
from alaiy_os_commerce.permissions import allowed_customers

from sales_engine.listing import draft
from sales_engine.sourcing.common import missing, retailer
from sales_engine.sourcing.price import buy_box_message
from sales_engine.sourcing.product import variant_values

ROLES = ["Operations", "Retailer", "Admin", "System Manager"]
STAFF = {"Operations", "Admin", "System Manager"}
SEES_NET = {"Admin", "System Manager"}
COST_FIELDS = ("nlc", "sv", "svc")


def sees_net():
	return bool(SEES_NET & set(frappe.get_roles()))


def without_cost(value):
	if isinstance(value, dict):
		return {key: without_cost(v) for key, v in value.items() if key not in COST_FIELDS}
	if isinstance(value, list):
		return [without_cost(v) for v in value]
	return value


def for_user(value):
	return value if sees_net() else without_cost(value)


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
	names = frappe.get_all("Sourcing Candidate", filters={"customer": customer, "status": "Shown"}, order_by="rank asc", pluck="name")
	return for_user([card(frappe.get_doc("Sourcing Candidate", name), chosen) for name in names])


def card(candidate, chosen):
	passing = [row for row in candidate.variants if row.passed]
	first = variant_values(candidate, passing[0].variant_id) if passing else None
	out = {"name": candidate.name, "offer_id": candidate.offer_id, "rank": candidate.rank, "agent_score": candidate.agent_score, "title": first.title if first else None, "new_listing": bool(candidate.new_listing)}
	if "ng_images" in chosen:
		out["ng_images"] = (first.images or []) if first else []
	if "ng_supplier_scores" in chosen:
		out["ng_supplier_scores"] = {"rating": first.supplier_rating if first else None}
	if "ng_monthly_sales" in chosen:
		out["ng_monthly_sales"] = first.monthly_sales if first else None
	if "checks" in chosen:
		out["checks"] = [{"step": c.step, "check": c.check, "variant_id": c.variant_id, "result": c.result, "reason": c.reason} for c in candidate.checks]
	out["variants"] = [variant(row, chosen) for row in passing]
	if candidate.new_listing:
		out.update(listing_status=candidate.listing_status or None, listing_error=candidate.listing_error, drafts=drafts(candidate, passing))
	return out


def drafts(candidate, rows):
	out = []
	for row in rows:
		sku = draft.child_sku(candidate, row) if row.item else None
		listing = frappe.db.get_value("Amazon Product Listing", sku, ["title", "review_notes", "not_listable"], as_dict=True) if sku else None
		if not listing:
			continue
		main = frappe.db.get_value("Amazon Listing Image", {"parenttype": "Amazon Product Listing", "parent": sku, "is_main": 1}, "image_url")
		out.append({
			"variant_id": row.variant_id,
			"sku": sku,
			"title": listing.title,
			"main_image": image_store.viewable_url(main) if main else None,
			"review_notes": [line for line in (listing.review_notes or "").splitlines() if line.strip()],
			"not_listable": listing.not_listable,
			"url": f"/channels/amazon/drafts/{quote(sku, safe='')}",
		})
	return out


def variant(row, chosen):
	out = {
		"variant_id": row.variant_id,
		"options": frappe.parse_json(row.options or "{}"),
		"new_listing": bool(row.new_listing),
		"page": "new family" if row.new_listing else "existing page",
		"evidence_asin": row.evidence_asin,
		"evidence_url": amazon_url(row.evidence_asin) if row.evidence_asin else None,
		"match_reason": row.match_reason,
	}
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
		out.update(nlc=row.nlc, sv=row.sv, svc=row.svc, sva=row.sva, asp=row.asp, buy_box_gap=row.buy_box_gap, buy_box_message=buy_box_message(row))
	return out
