import frappe


def execute():
	for field, value in (("demand_search_results", 10), ("demand_min_same_kind", 1), ("demand_stats_days", 90), ("demand_term_min_words", 2), ("demand_term_max_words", 5)):
		frappe.db.set_single_value("Sourcing Gates", field, value)
	frappe.db.set_single_value("Sales Engine Settings", "demand_model", frappe.db.get_single_value("Sales Engine Settings", "match_model"))
	frappe.db.set_single_value("Sales Engine Settings", "demand_max_tokens", 1000)
