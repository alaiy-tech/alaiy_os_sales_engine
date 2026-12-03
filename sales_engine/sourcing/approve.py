import frappe
from frappe.utils import now_datetime

from sales_engine.sourcing.common import gap


def kept_offer(candidate, row, gates, stock):
	if stock is None and gates.require_stock:
		frappe.throw(f"NayaGlobal gives no stock for variant {row.variant_id}; try again once it does.")
	if not row.item:
		frappe.throw(f"Variant {row.variant_id} has no Item; it was priced before Items were made at pricing.")
	if not (row.sva and row.asp):
		frappe.throw(f"Variant {row.variant_id} is not priced.")
	row.stock = stock or 0
	row.stock_read_at = now_datetime()
	row.kept = 1
	row.listed_qty = gates.listed_qty if stock is None else max(0, min(row.stock - gates.stock_buffer, gates.max_listed_qty))
	offer = {
		"sku": row.item,
		"asin": row.asin,
		"product_type": row.product_type,
		"price": row.asp,
		"quantity": row.listed_qty,
		"condition": "new_new",
		"fulfillment_channel": gates.fulfillment_channel,
	}
	if not gap(candidate, row):
		row.offer = frappe.as_json(offer)
	return offer


def discard_drafts(skus):
	for sku in skus:
		if sku and frappe.db.get_value("Amazon Product Listing", {"name": sku, "asin": ("is", "not set"), "listing_status": "incomplete"}):
			frappe.delete_doc("Amazon Product Listing", sku, ignore_permissions=True)
