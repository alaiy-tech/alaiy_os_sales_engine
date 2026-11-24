import frappe
from alaiy_os_commerce.api.supplier_products import upsert_supplier_products
from alaiy_os_commerce.curation import get_categories
from frappe.utils import add_days, now_datetime

from sales_engine.sourcing import nayaglobal
from sales_engine.sourcing.common import NotSet, count, note_error, required, retailer


def run(run):
	settings = frappe.get_single("Sales Engine Settings")
	gates = frappe.get_single("Sourcing Gates")
	required(settings, "products_per_category", "supplier_connection")
	required(gates, "max_moq", "min_supplier_rating", "min_ng_price", "max_ng_price", "reshow_days")
	customer = retailer()
	categories = set(nayaglobal.categories())
	stores = set(nayaglobal.stores())

	for category in get_categories(customer):
		by = "store_id" if category in stores else "category_id"
		if category not in categories | stores:
			count(run, "pull", "unknown category")
			note_error(run, f"pull: {category} is neither a NayaGlobal category nor a NayaGlobal store")
			continue
		added = 0
		page = 1
		while added < settings.products_per_category:
			products, has_more = nayaglobal.list_products(category, page, by)
			for summary in products:
				if added == settings.products_per_category:
					break
				if not wanted(customer, summary["id"], gates.reshow_days):
					count(run, "pull", "already a candidate")
					continue
				frappe.db.savepoint("sourcing_candidate")
				try:
					add(customer, category, nayaglobal.product_detail(summary["id"]), settings.supplier_connection, run)
				except NotSet:
					raise
				except Exception:
					frappe.db.rollback(save_point="sourcing_candidate")
					note_error(run, f"pull: product {summary['id']}: {frappe.get_traceback()}")
					count(run, "pull", "error")
					continue
				added += 1
				count(run, "pull", "added")
				frappe.db.commit()
			if not has_more or not products:
				break
			page += 1


def wanted(customer, offer_id, reshow_days):
	earlier = frappe.get_all(
		"Sourcing Candidate",
		filters={"customer": customer, "offer_id": offer_id},
		fields=["status", "retry", "modified"],
	)
	cutoff = add_days(now_datetime(), -reshow_days)
	return all(
		(row.status == "Rejected" or (row.status == "Stopped" and not row.retry)) and row.modified < cutoff
		for row in earlier
	)


def supplier_rows(product):
	rows = []
	for variant in product["variants"]:
		dimensions = variant.get("dimensions") or {}
		images = [url for url in [variant.get("image"), *product.get("images", [])] if url]
		rows.append({
			"supplier_product_id": variant["id"],
			"supplier_offer_id": product["id"],
			"title": product["title"],
			"brand": product.get("brand"),
			"category": (product.get("category") or {}).get("top"),
			"cost_price": (variant.get("price") or {}).get("amount"),
			"currency": (variant.get("price") or {}).get("currency"),
			"moq": product.get("moq"),
			"weight": variant.get("weight_kg"),
			"length": dimensions.get("length"),
			"width": dimensions.get("width"),
			"height": dimensions.get("height"),
			"specs": {**(product.get("attributes") or {}), **(variant.get("options") or {})},
			"images": images or None,
			"description": product.get("description"),
			"bullet_points": "\n".join(product.get("bullet_points") or []) or None,
			"monthly_sales": product.get("monthly_sales"),
			"supplier_rating": (product.get("supplier") or {}).get("rating"),
			"fulfilment": "Drop Ship" if product.get("dropship") else None,
		})
	return rows


def write_supplier_products(supplier, product):
	result = upsert_supplier_products(supplier, supplier_rows(product))
	if result["errors"]:
		frappe.throw(f"product {product['id']} not written: {result['errors']}")


def variant_stock(variant):
	return {
		"stock": variant.get("stock") or 0,
		"stock_read_at": now_datetime(),
		"missing": frappe.as_json(["stock"] if variant.get("stock") is None else []),
	}


def refresh(candidate):
	product = nayaglobal.product_detail(candidate.offer_id)
	write_supplier_products(frappe.get_single("Sales Engine Settings").supplier_connection, product)
	variants = {str(variant["id"]): variant for variant in product["variants"]}
	for row in candidate.variants:
		if row.variant_id in variants:
			row.update(variant_stock(variants[row.variant_id]))


def add(customer, category, product, supplier, run):
	write_supplier_products(supplier, product)

	frappe.get_doc({
		"doctype": "Sourcing Candidate",
		"customer": customer,
		"offer_id": product["id"],
		"category": category,
		"status": "Pulled",
		"last_run": run.name,
		"variants": [
			{
				"supplier_product": f"{supplier}-{variant['id']}",
				"variant_id": variant["id"],
				"options": frappe.as_json(variant.get("options") or {}),
				**variant_stock(variant),
			}
			for variant in product["variants"]
		],
	}).insert(ignore_permissions=True)
