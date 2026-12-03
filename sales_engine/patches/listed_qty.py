import frappe


def execute():
	frappe.db.set_single_value("Sourcing Gates", "listed_qty", 10)
