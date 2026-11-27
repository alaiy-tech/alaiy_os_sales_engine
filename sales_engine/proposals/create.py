import frappe

from sales_engine.proposals import checks, gates_version


def create(kind, customer, created_by_kind, payload, why, status="Open", **links):
	proposal = frappe.get_doc({
		"doctype": "Sales Engine Proposal",
		"kind": kind,
		"status": status,
		"customer": customer,
		"created_by_kind": created_by_kind,
		"payload": frappe.as_json(payload),
		"why": why,
		**links,
	})
	proposal.decider_role = checks.decider_role(kind, payload)
	results = checks.run(proposal)
	refused = [c["reason"] for c in results if c.get("refuse") and c["result"] != "pass"]
	if refused:
		frappe.throw("; ".join(refused))
	proposal.checks_at_creation = frappe.as_json(results)
	proposal.gates_version_at_creation = gates_version()
	return proposal.insert(ignore_permissions=True)
