import frappe
from alaiy_os_commerce import catalogue_api

from sales_engine.proposals import checks, create
from sales_engine.sourcing.common import gap, required


def ng_payload(sku, quantity):
	row = checks.sourced_row(sku)
	if not row:
		frappe.throw(f"{sku} has no NayaGlobal variant")
	settings = catalogue_api.settings()
	required(settings, "shipping_mode")
	product_id = frappe.db.get_value("Sourcing Candidate", row.parent, "offer_id")
	unit = catalogue_api.cost_estimate(catalogue_api.Client.from_settings(), product_id, row.variant_id, 1, catalogue_api.destination(), settings.shipping_mode)["unit"]["total"]
	return {"product_id": product_id, "variant_id": row.variant_id, "quantity": quantity, "shipping_mode": settings.shipping_mode, "cost": unit * quantity}


def propose_ng_order(sales_order_item):
	item = frappe.get_doc("Sales Order Item", sales_order_item)
	quantity = int(item.qty)
	return create.create(
		"place_ng_order",
		frappe.db.get_value("Sales Order", item.parent, "customer"),
		"orders",
		ng_payload(item.item_code, quantity),
		f"Sales Order {item.parent} needs {quantity} × {item.item_code} from NayaGlobal",
		sales_order=item.parent,
		sales_order_item=item.name,
		sku=item.item_code,
	)


def propose_variants(candidate, variant_ids):
	candidate = frappe.get_doc("Sourcing Candidate", candidate)
	rows = {row.variant_id: row for row in candidate.variants}
	for variant_id in variant_ids:
		if variant_id in rows and gap(candidate, rows[variant_id]):
			frappe.throw(f"{variant_id} is a new-listing variant; it is drafted with the card's new listing, not added one by one")
	unlisted = {row.variant_id for row in candidate.variants if row.passed and not row.kept}
	if not variant_ids or any(variant_id not in unlisted for variant_id in variant_ids):
		frappe.throw(f"Name passing variants of {candidate.name} that are not kept yet: {', '.join(sorted(unlisted)) or 'none'}")
	return create.create(
		"add_variants",
		candidate.customer,
		"rules",
		{"variant_ids": list(variant_ids)},
		f"Add variants {', '.join(variant_ids)} of {candidate.name}",
		sourcing_candidate=candidate.name,
	)
