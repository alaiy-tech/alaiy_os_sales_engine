import frappe


def gates_version():
	return frappe.db.get_value("Version", {"ref_doctype": "Sourcing Gates"}, "name", order_by="creation desc, name desc") or "none"
