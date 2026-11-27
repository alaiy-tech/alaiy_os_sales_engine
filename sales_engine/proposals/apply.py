import frappe
from alaiy_os_commerce.utils import as_administrator
from alaiy_os_connector_amazon_sp_api import connections
from alaiy_os_connector_amazon_sp_api.spapi import listings

from sales_engine.proposals import checks, gates_version
from sales_engine.proposals.decide import may_decide
from sales_engine.sourcing import nayaglobal
from sales_engine.sourcing.common import required

PROPOSAL = "Sales Engine Proposal"
LISTINGS = "alaiy_os_connector_amazon_sp_api.spapi.listings"
AS_ADMINISTRATOR = (f"{LISTINGS}.create_asin",)
OFFER_FIELDS = ("asin", "product_type", "price", "quantity", "condition", "fulfillment_channel")


def update_listing(sku, changes):
	return {"function": f"{LISTINGS}.update_listing", "args": {"sku": sku, "changes": changes}}


def resume_quantity(sku):
	row = checks.sourced_row(sku)
	if row:
		gates = frappe.get_single("Sourcing Gates")
		required(gates, "stock_buffer", "max_listed_qty")
		product_id = frappe.db.get_value("Sourcing Candidate", row.parent, "offer_id")
		stock = {v["id"]: v.get("stock") for v in nayaglobal.product_detail(product_id)["variants"]}.get(row.variant_id)
		if stock is not None:
			return max(0, min(stock - gates.stock_buffer, gates.max_listed_qty))
	pauses = frappe.get_all(PROPOSAL, {"kind": "pause", "sku": sku, "status": "Applied"}, pluck="payload", order_by="modified desc, creation desc", limit=1)
	quantity = frappe.parse_json(pauses[0]).get("quantity_before") if pauses else None
	if quantity is None:
		frappe.throw("no quantity to resume with")
	return quantity


def build_call(proposal):
	payload = frappe.parse_json(proposal.payload or "{}")
	kind, sku = proposal.kind, proposal.sku

	if kind == "list_product" and not payload.get("new_asin"):
		return {"function": f"{LISTINGS}.create_listing", "args": {"sku": sku, **{field: payload[field] for field in OFFER_FIELDS}}}
	if kind == "price_change":
		return update_listing(sku, {"price": payload["price"]})
	if kind == "pause":
		payload["quantity_before"] = frappe.db.get_value("Amazon Product Listing", sku, "quantity")
		proposal.payload = frappe.as_json(payload)
		return update_listing(sku, {"quantity": 0})
	if kind == "resume":
		return update_listing(sku, {"quantity": resume_quantity(sku)})
	if kind == "publish_listing":
		if frappe.db.get_value("Amazon Product Listing", sku, "asin"):
			return update_listing(sku, payload["fields"])
		with as_administrator():
			preview = listings.preview_asin_creation(sku)
		if not preview["ready"]:
			frappe.throw("; ".join(preview["blockers"]))
		return {"function": f"{LISTINGS}.create_asin", "args": {"sku": sku}, "body": preview["attributes"]}
	frappe.throw(f"Applying a {kind} proposal is not built yet")


def send(call):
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
	if not may_decide(proposal.decider_role, proposal.customer, proposal.decided_by):
		proposal.status, proposal.error = "Failed", f"{proposal.decided_by} may no longer decide this {proposal.decider_role} proposal"
		return
	failed = [c["reason"] for c in results if c["result"] != "pass"]
	if failed:
		proposal.status, proposal.error = "Failed", "; ".join(failed)
		return

	call = build_call(proposal)
	if settings.live_writes:
		call["returned"] = send(call)
	proposal.result = frappe.as_json(call)
	proposal.dry_run = 0 if settings.live_writes else 1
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
		except Exception:
			frappe.log_error(f"Apply {PROPOSAL} {doc.name}")
			doc.status, doc.error = "Failed", frappe.get_traceback().strip().splitlines()[-1]
		doc.save(ignore_permissions=True)
		frappe.db.commit()
	finally:
		frappe.set_user(previous)
