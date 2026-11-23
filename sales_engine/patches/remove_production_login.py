import frappe


def execute():
	doctype = "Sales Engine Settings"
	frappe.db.delete("Singles", {"doctype": doctype, "field": ("in", ("production_url", "production_api_key"))})
	frappe.db.delete("__Auth", {"doctype": doctype, "name": doctype, "fieldname": "production_api_key"})
