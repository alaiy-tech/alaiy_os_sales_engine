import frappe
from alaiy_os_commerce.permissions import RETAILER_ADMIN, allowed_customers

from sales_engine.proposals import checks

PRICED_KINDS = ("list_product", "price_change")


def may_decide(decider_role, customer, user):
	roles = frappe.get_roles(user)
	if "System Manager" in roles:
		return True
	if decider_role == "Admin":
		return "Admin" in roles or (RETAILER_ADMIN in roles and customer in allowed_customers(user))
	return "Retailer" in roles and customer in allowed_customers(user)


def queue_apply(name):
	frappe.enqueue("sales_engine.proposals.apply.run", queue="long", proposal=name, job_id=f"proposal-apply-{name}", deduplicate=True, enqueue_after_commit=True)


@frappe.whitelist(methods=["POST"])
def decide(proposal, action, reason=None, price=None):
	doc = frappe.get_doc("Sales Engine Proposal", proposal)
	if not may_decide(doc.decider_role, doc.customer, frappe.session.user):
		frappe.throw("You may not decide this proposal", frappe.PermissionError)
	if action not in ("approve", "reject"):
		frappe.throw("action must be approve or reject")

	if action == "reject":
		if doc.status not in ("Open", "Failed"):
			frappe.throw(f"Only an Open or Failed proposal can be rejected, this one is {doc.status}")
		if not (reason or "").strip():
			frappe.throw("Say why you are rejecting it")
		doc.status = "Rejected"
		doc.reject_reason = reason.strip()
	else:
		if doc.status not in ("Open", "Failed"):
			frappe.throw(f"Only an Open or Failed proposal can be approved, this one is {doc.status}")
		changed = checks.role_changed(doc)
		if changed:
			frappe.throw(changed)
		if price not in (None, ""):
			if doc.kind not in PRICED_KINDS:
				frappe.throw(f"A {doc.kind} proposal has no price to change")
			try:
				new_price = float(price)
			except (TypeError, ValueError):
				frappe.throw(f"{price} is not a price")
			if not new_price > 0:
				frappe.throw("A price must be above ₹0")
			payload = frappe.parse_json(doc.payload)
			payload["price"] = new_price
			doc.payload = frappe.as_json(payload)
		refused = [c["reason"] for c in checks.run(doc) if c["result"] != "pass"]
		if refused:
			frappe.throw("; ".join(refused))
		doc.status = "Approved"

	doc.decided_by = frappe.session.user
	doc.decided_on = frappe.utils.now_datetime()
	doc.save(ignore_permissions=True)
	if doc.status == "Approved":
		queue_apply(doc.name)
	return {"name": doc.name, "status": doc.status}
