import frappe


def execute():
	for doctype in ("Sales Product", "Sales Daily Result", "Sales Engine Settings"):
		if frappe.db.exists("DocType", doctype):
			frappe.db.set_value("DocType", doctype, "module", "Sales Engine", update_modified=False)
