import frappe
from alaiy_os_commerce import channels
from alaiy_os_commerce.supplier_item import BULK_WAREHOUSE
from alaiy_os_connector_amazon_sp_api import connections
from alaiy_os_connector_amazon_sp_api.spapi import listings

from sales_engine import live
from sales_engine.sourcing.common import NotSet, required

PUSH = "Listing Stock Push"


def pool(items):
	supplier_stock = dict(frappe.get_all("Item", {"name": ("in", items)}, ["name", "supplier_stock"], as_list=True))
	warehouses = frappe.get_all("Warehouse", {"warehouse_name": BULK_WAREHOUSE, "is_group": 0}, pluck="name")
	bulk = {}
	for item, actual, reserved in frappe.get_all("Bin", {"item_code": ("in", items), "warehouse": ("in", warehouses)}, ["item_code", "actual_qty", "reserved_qty"], as_list=True):
		bulk[item] = bulk.get(item, 0) + actual - reserved
	return {item: supplier_stock[item] + max(0, bulk.get(item, 0)) for item in items}


def listed_quantity(pool, gates):
	return max(0, min(int(pool - gates.stock_buffer), gates.max_listed_qty))


def last_quantity(listing, sent):
	return frappe.db.get_value(PUSH, {"listing": listing, "sent": sent, "error": ("is", "not set")}, "quantity", order_by="creation desc")


def paused(sku):
	latest = frappe.get_all("Sales Engine Proposal", {"sku": sku, "status": "Applied"}, pluck="kind", order_by="modified desc, creation desc", limit=1)
	return latest == ["pause"]


def push_stock():
	gates = frappe.get_single("Sourcing Gates")
	required(gates, "stock_buffer", "max_listed_qty", "listed_qty")
	if not gates.max_listed_qty:
		raise NotSet("not set: max_listed_qty")
	items = frappe.get_all("Item", {"supplier": ("is", "set")}, pluck="name")
	customers = frappe.get_all("Retailer Channel", {"marketplace": "Amazon"}, pluck="customer", distinct=True)
	if not items or not customers:
		return {"sent": 0, "recorded": 0}
	pools = pool(items)
	unread = set(frappe.get_all("Item", {"name": ("in", items), "supplier_stock_read_at": ("is", "not set")}, pluck="name"))
	gate_open = live.allowed()
	result = {"sent": 0, "recorded": 0}
	for row in channels.supplier_rows(customers, {"items": items, "state": "live"}):
		if paused(row["sku"]):
			continue
		quantity = gates.listed_qty if row["item"] in unread else listed_quantity(pools[row["item"]], gates)
		# Amazon lowers a listing's quantity on each sale, so a sent quantity it no longer shows goes again.
		if quantity == last_quantity(row["name"], int(gate_open)) and (not gate_open or row["quantity"] == quantity):
			continue
		push = frappe.get_doc({"doctype": PUSH, "item": row["item"], "customer": row["customer"], "listing": row["name"], "pool": pools[row["item"]], "quantity": quantity, "sent": 0})
		if gate_open:
			connection = frappe.db.get_value("Retailer Channel", {"customer": row["customer"], "marketplace": "Amazon"}, "connection")
			try:
				with connections.using(connection):
					listings.update_listing(row["sku"], {"quantity": quantity})
				push.sent = 1
			except Exception as e:
				push.error = str(e) or type(e).__name__
		push.insert(ignore_permissions=True)
		result["sent" if push.sent else "recorded"] += 1
	return result
