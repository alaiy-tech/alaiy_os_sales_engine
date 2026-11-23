import frappe
from alaiy_os_commerce.curation import get_categories
from alaiy_os_connector_nayaglobal.agent import catalogue
from frappe.utils import add_days, flt, getdate, today

DEMAND_OFF = "off: the NayaGlobal connector has no keyword search yet"
FILTERS_NOT_APPLIED = {
	"max_moq": "the category browse has no MOQ; the Stock check reads it",
	"min_supplier_rating": "the category browse has no supplier rating",
}


def run():
	summary = {"demand_path": DEMAND_OFF, "filters_not_applied": FILTERS_NOT_APPLIED, "categories": {}, "added": 0, "errors": []}
	settings = frappe.get_doc("Sales Engine Settings")
	limits = frappe.get_doc("Sales Engine Limits")
	customer = None
	categories = []

	missing = [f for f in ("amazon_connection", "candidates_per_day") if settings.get(f) in (None, "")]
	missing += [f for f in ("min_ng_price", "max_ng_price", "repropose_days") if limits.get(f) in (None, "")]
	if missing:
		summary["stopped"] = f"not set: {', '.join(missing)}"
	else:
		customer = frappe.db.get_value("Retailer Channel", {"marketplace": "Amazon", "connection": settings.amazon_connection}, "customer")
		if not customer:
			summary["stopped"] = f"no retailer owns Amazon connection {settings.amazon_connection}"
		else:
			categories = get_categories(customer)
			if not categories:
				summary["stopped"] = f"{customer} chose no categories"

	for index, category in enumerate(categories):
		share = settings.candidates_per_day // len(categories) + (index < settings.candidates_per_day % len(categories))
		fill_category(category, share, customer, limits, summary)

	frappe.get_doc({
		"doctype": "Sales Engine Run",
		"kind": "find",
		"operator": frappe.session.user,
		"summary": frappe.as_json(summary),
	}).insert(ignore_permissions=True)
	return summary


def fill_category(category, share, customer, limits, summary):
	counts = {"share": share, "added": 0, "existing": 0, "filtered": 0}
	summary["categories"][category] = counts

	row = frappe.db.get_value(
		"Sales Engine Category Map",
		{"customer": customer, "category": category},
		["confirmed", "ng_category_id", "ng_category_level"],
		as_dict=True,
	)
	if not row or not row.confirmed:
		counts["skipped"] = "not confirmed"
		return
	for field in ("ng_category_id", "ng_category_level"):
		if not row.get(field):
			counts["skipped"] = f"not set: {field}"
			return

	room = share - frappe.db.count("Sales Product", {"customer": customer, "category": category, "candidate_on": today()})
	page = 1
	while room > 0:
		answer = catalogue.products(row.ng_category_id, level=row.ng_category_level, page_no=page, page_size=catalogue.MAX_PAGE_SIZE)
		if "error" in answer:
			counts["error"] = answer["error"]
			summary["errors"].append(f"{category}: {answer['error']}")
			return
		for product in answer["products"]:
			if room == 0:
				break
			outcome = add_candidate(product, category, customer, limits)
			counts[outcome] += 1
			if outcome == "added":
				room -= 1
				summary["added"] += 1
		if not answer["has_more"] or not answer["products"]:
			break
		page += 1


def add_candidate(product, category, customer, limits):
	price = flt(product.get("product_cost"))
	if not price or str(product.get("currency")).upper() != "INR" or not limits.min_ng_price <= price <= limits.max_ng_price:
		return "filtered"

	variant = product.get("sku_id") or product["product_id"]
	existing = frappe.db.get_value(
		"Sales Product",
		{"ng_product_id": product["product_id"], "ng_variant_id": variant},
		["name", "status", "rejected_on"],
		as_dict=True,
	)
	if existing:
		can_return = existing.status == "Rejected" and existing.rejected_on and getdate(existing.rejected_on) < getdate(add_days(today(), -limits.repropose_days))
		if not can_return:
			return "existing"

	doc = frappe.get_doc("Sales Product", existing.name) if existing else frappe.new_doc("Sales Product")
	doc.update({
		"status": "Candidate",
		"customer": customer,
		"category": category,
		"source_path": "Supply-led",
		"candidate_on": today(),
		"rejected_on": None,
		"matched_on": None,
		"matches": [],
		"ng_product_id": product["product_id"],
		"ng_variant_id": variant,
		"ng_title": product.get("title"),
		"ng_image": product.get("image_url"),
		"ng_price": price,
		"ng_month_sold": product.get("month_sold"),
	})
	doc.save(ignore_permissions=True)
	return "added"
