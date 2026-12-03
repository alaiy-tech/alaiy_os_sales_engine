import frappe
from alaiy_os_commerce import catalogue_api
from alaiy_os_commerce.utils import as_administrator
from alaiy_os_connector_amazon_sp_api import connections
from alaiy_os_connector_amazon_sp_api.spapi import listings

from sales_engine import live
from sales_engine.proposals import checks, create, gates_version
from sales_engine.proposals.decide import may_decide
from sales_engine.sourcing import approve, price
from sales_engine.sourcing.common import gap, required

PROPOSAL = "Sales Engine Proposal"
LISTINGS = "alaiy_os_connector_amazon_sp_api.spapi.listings"
AS_ADMINISTRATOR = (f"{LISTINGS}.create_asin", f"{LISTINGS}.create_family")
OFFER_FIELDS = ("asin", "product_type", "price", "quantity", "condition", "fulfillment_channel")
NG_ORDER = "POST /v1/orders"
LIVE_NOT_ALLOWED = "live writes are not allowed on this site (site config sales_engine_allow_live_writes)"
OUTCOME = ("status", "result", "error", "dry_run", "checks_at_apply", "gates_version_at_apply", "payload", "follow_up")


def order_body(product_id, variant_id, quantity, shipping_mode):
	return {
		"destination": catalogue_api.destination(),
		"product_id": product_id,
		"variant_id": variant_id,
		"quantity": quantity,
		"shipping_mode": shipping_mode,
	}


def update_listing(sku, changes):
	return {"function": f"{LISTINGS}.update_listing", "args": {"sku": sku, "changes": changes}}


def resume_quantity(sku):
	row = checks.sourced_row(sku)
	if row:
		gates = frappe.get_single("Sourcing Gates")
		required(gates, "stock_buffer", "max_listed_qty")
		product_id = frappe.db.get_value("Sourcing Candidate", row.parent, "offer_id")
		stock = {str(v["id"]): v.get("stock") for v in catalogue_api.detail(product_id)["variants"]}.get(row.variant_id)
		if stock is not None:
			return max(0, min(stock - gates.stock_buffer, gates.max_listed_qty))
	pauses = frappe.get_all(PROPOSAL, {"kind": "pause", "sku": sku, "status": "Applied"}, pluck="payload", order_by="modified desc, creation desc", limit=1)
	quantity = frappe.parse_json(pauses[0]).get("quantity_before") if pauses else None
	if quantity is None:
		frappe.throw("no quantity to resume with")
	return quantity


def listed(row):
	return row.kept or (row.item and frappe.db.exists(PROPOSAL, {"kind": "list_product", "sku": row.item, "status": ("!=", "Rejected")}))


def add_variants(proposal, variant_ids):
	candidate = frappe.get_doc("Sourcing Candidate", proposal.sourcing_candidate)
	rows = {row.variant_id: row for row in candidate.variants}
	for variant_id in variant_ids:
		if variant_id in rows and gap(candidate, rows[variant_id]):
			frappe.throw(f"{variant_id} is a new-listing variant; it is drafted with the card's new listing, not added one by one")
		if variant_id in rows and not rows[variant_id].passed:
			frappe.throw(f"Variant {variant_id} has not passed the sourcing checks; it cannot be added.")
	gates = frappe.get_single("Sourcing Gates")
	required(gates, "price_cap", "stock_buffer", "max_listed_qty", "fulfillment_channel")
	rows = {row.variant_id: row for row in candidate.variants}
	outcome = {variant_id: {"result": "skipped", "reason": "already kept or listed"} for variant_id in variant_ids if listed(rows[variant_id])}
	to_price = [variant_id for variant_id in variant_ids if variant_id not in outcome]
	candidate.checks = [c for c in candidate.checks if not (c.step == "price" and c.variant_id in to_price)]
	stock = {str(variant["id"]): variant.get("stock") for variant in catalogue_api.detail(candidate.offer_id)["variants"]}
	offers = {}
	for variant_id in to_price:
		result, reason = price.price_variant(candidate, rows[variant_id], gates)
		outcome[variant_id] = {"result": result, "reason": reason}
		if result == "pass":
			if not rows[variant_id].item:
				price.make_item(candidate, rows[variant_id])
			offers[variant_id] = approve.kept_offer(candidate, rows[variant_id], gates, stock.get(variant_id))
	candidate.save(ignore_permissions=True)
	for variant_id, offer in offers.items():
		outcome[variant_id]["proposal"] = create.create(
			"list_product", candidate.customer, "apply", offer, f"Variant {variant_id} of {candidate.name} passes at the current gates",
			sku=offer["sku"], variant_id=variant_id, sourcing_candidate=candidate.name,
		).name
	proposal.result = frappe.as_json({"variants": outcome})
	proposal.follow_up = next((v["proposal"] for v in outcome.values() if v.get("proposal")), None)


def build_call(proposal):
	payload = frappe.parse_json(proposal.payload or "{}")
	kind, sku = proposal.kind, proposal.sku

	if kind == "list_product":
		return {"function": f"{LISTINGS}.create_listing", "args": {"sku": sku, **{field: payload[field] for field in OFFER_FIELDS}}}
	if kind == "price_change":
		payload["price_before"] = frappe.db.get_value("Amazon Product Listing", sku, "price")
		proposal.payload = frappe.as_json(payload)
		return update_listing(sku, {"price": payload["price"]})
	if kind == "pause":
		payload["quantity_before"] = frappe.db.get_value("Amazon Product Listing", sku, "quantity")
		proposal.payload = frappe.as_json(payload)
		return update_listing(sku, {"quantity": 0})
	if kind == "resume":
		return update_listing(sku, {"quantity": resume_quantity(sku)})
	if kind == "publish_listing":
		payload["had_asin"] = frappe.db.get_value("Amazon Product Listing", sku, "asin") or None
		proposal.payload = frappe.as_json(payload)
		if payload["had_asin"]:
			return update_listing(sku, payload["fields"])
		with as_administrator():
			preview = listings.preview_asin_creation(sku)
		if not preview["ready"]:
			frappe.throw("; ".join(preview["blockers"]))
		creating = "create_family" if frappe.db.get_value("Amazon Product Listing", sku, "is_variation_parent") else "create_asin"
		return {"function": f"{LISTINGS}.{creating}", "args": {"sku": sku}, "body": preview["attributes"]}
	if kind in ("place_ng_order", "restock_po"):
		key = f"{frappe.local.site}:{proposal.sales_order_item if kind == 'place_ng_order' else proposal.name}"
		body = order_body(payload["product_id"], payload["variant_id"], payload["quantity"], payload["shipping_mode"])
		return {"function": NG_ORDER, "headers": {"Idempotency-Key": key}, "body": body}
	frappe.throw(f"Applying a {kind} proposal is not built yet")


def send(call):
	if call["function"] == NG_ORDER:
		body = call["body"]
		client = catalogue_api.Client.from_settings()
		return catalogue_api.place_order(client, body["product_id"], body["variant_id"], body["quantity"], body["destination"], body["shipping_mode"], call["headers"]["Idempotency-Key"])["order"]
	settings = frappe.get_single("Sales Engine Settings")
	required(settings, "store_connection")
	function = frappe.get_attr(call["function"])
	with connections.using(settings.store_connection):
		if call["function"] in AS_ADMINISTRATOR:
			with as_administrator():
				return function(**call["args"])
		return function(**call["args"])


def apply(proposal, settings):
	results = checks.run(proposal)
	proposal.checks_at_apply = frappe.as_json(results)
	proposal.gates_version_at_apply = gates_version()
	changed = checks.role_changed(proposal)
	if changed:
		proposal.status, proposal.error = "Failed", changed
		return
	if not may_decide(proposal.decider_role, proposal.customer, proposal.decided_by):
		proposal.status, proposal.error = "Failed", f"{proposal.decided_by} may no longer decide this {proposal.decider_role} proposal"
		return
	failed = [c["reason"] for c in results if c["result"] != "pass"]
	if proposal.kind == "place_ng_order":
		ng_order_id = frappe.db.get_value("Sales Order Item", proposal.sales_order_item, "ng_order_id")
		if ng_order_id:
			failed.append(f"order item {proposal.sales_order_item} already has NayaGlobal order {ng_order_id}")
	if failed:
		proposal.status, proposal.error = "Failed", "; ".join(failed)
		return

	payload = frappe.parse_json(proposal.payload or "{}")
	if proposal.kind == "add_variants":
		frappe.db.savepoint("add_variants")
		try:
			add_variants(proposal, payload["variant_ids"])
		except Exception:
			frappe.db.rollback(save_point="add_variants")
			raise
		proposal.dry_run, proposal.status, proposal.error = 0, "Applied", None
		return

	if settings.live_writes and not live.allowed():
		proposal.status, proposal.error = "Failed", LIVE_NOT_ALLOWED
		return
	call = build_call(proposal)
	if settings.live_writes:
		call["returned"] = send(call)
	proposal.result = frappe.as_json(call)
	proposal.dry_run = 0 if settings.live_writes else 1
	if settings.live_writes and proposal.kind == "place_ng_order":
		frappe.db.set_value("Sales Order Item", proposal.sales_order_item, "ng_order_id", call["returned"]["id"])
	proposal.status, proposal.error = "Applied", None


def run(proposal):
	doc = frappe.get_doc(PROPOSAL, proposal)
	if doc.status != "Approved":
		return
	previous = frappe.session.user
	try:
		try:
			settings = frappe.get_single("Sales Engine Settings")
			required(settings, "apply_user")
			frappe.set_user(settings.apply_user)
			apply(doc, settings)
		except Exception as e:
			frappe.log_error(f"Apply {PROPOSAL} {doc.name}", frappe.get_traceback())
			doc.status, doc.error = "Failed", str(e) or type(e).__name__
		frappe.db.set_value(PROPOSAL, doc.name, {field: doc.get(field) for field in OUTCOME})
		frappe.db.commit()
	finally:
		frappe.set_user(previous)
