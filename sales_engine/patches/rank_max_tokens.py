import frappe


def execute():
	frappe.db.set_single_value("Sales Engine Settings", "rank_max_tokens", 16000)
