import frappe


def execute():
	frappe.db.set_single_value("Sales Engine Settings", "web_search_for_ranking", 1)
