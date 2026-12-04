import frappe
from alaiy_os_commerce import catalogue_api

from sales_engine.listing import draft
from sales_engine.sourcing import approve
from sales_engine.sourcing.common import required, retailer

LISTED = ("Priced", "Shown", "Approved")


def candidate_of(customer, item):
	for name in frappe.get_all("Sourcing Candidate Variant", {"item": item, "parenttype": "Sourcing Candidate"}, pluck="parent"):
		if frappe.db.get_value("Sourcing Candidate", name, ["customer", "status"]) in [(customer, status) for status in LISTED]:
			return frappe.get_doc("Sourcing Candidate", name)
	frappe.throw(f"{item} is not a product the Sales Engine found for you.")


def state(customer, item):
	try:
		candidate = candidate_of(customer, item)
	except frappe.ValidationError:
		frappe.clear_messages()
		return None
	row = frappe.db.get_value("Amazon Product Listing", item, ["name", "parent_listing"], as_dict=True)
	variant = next((v for v in candidate.variants if v.item == item), None)
	return {
		"candidate": candidate.name,
		# A variant already on Amazon is listed as an offer on its ASIN, not written as a new product.
		"new_listing": bool(variant and variant.new_listing),
		"asin": (variant.asin or None) if variant and not variant.new_listing else None,
		"status": candidate.listing_status or None,
		"error": candidate.listing_error or None,
		"brand": candidate.listing_brand or None,
		"draft": (row.parent_listing or row.name) if row else None,
		"brands": [row.brand for row in frappe.get_single("Sales Engine Settings").listing_brands],
	}


def request(customer, item, brand=None):
	if customer != retailer():
		frappe.throw(f"The Sales Engine runs for {retailer()}; it can't list for {customer}.")
	candidate = candidate_of(customer, item)
	if candidate.listing_status == "Waiting for Claude":
		frappe.throw("This listing is already waiting for Claude.")
	brands = [row.brand for row in frappe.get_single("Sales Engine Settings").listing_brands]
	if brand and brand not in brands:
		frappe.throw(f"{brand} is not one of your brands: {', '.join(brands)}.")
	shortlisted = set(frappe.get_all("Item Shortlist", {"customer": customer}, pluck="item")) | {item}
	asked = next(row for row in candidate.variants if row.item == item)
	if not asked.passed:
		frappe.throw(f"{item} did not pass the Sales Engine's checks.")
	if not asked.new_listing:
		frappe.throw(f"{item} is already on Amazon as {asked.asin}; list it by picking that Amazon product.")
	rows = [row for row in candidate.variants if row.passed and row.new_listing and row.item in shortlisted]
	gates = frappe.get_single("Sourcing Gates")
	required(gates, "stock_buffer", "max_listed_qty", "listed_qty", "fulfillment_channel")
	stock = {str(variant["id"]): variant.get("stock") for variant in catalogue_api.detail(candidate.offer_id)["variants"]}
	for row in rows:
		approve.kept_offer(candidate, row, gates, stock.get(row.variant_id))
	candidate.listing_items = "\n".join(row.item for row in rows)
	if brand:
		candidate.listing_brand = brand
	candidate.save(ignore_permissions=True)
	draft.queue(candidate.name)
	return {"candidate": candidate.name, "items": [row.item for row in rows]}
