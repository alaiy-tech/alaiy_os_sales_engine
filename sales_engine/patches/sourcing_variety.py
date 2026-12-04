import frappe


def execute():
	if frappe.db.get_single_value("Sales Engine Settings", "recheck_after_days") in (None, 0):
		frappe.db.set_single_value("Sales Engine Settings", "recheck_after_days", 7)
