import frappe

from sales_engine.sourcing import pull


def all_values(candidate):
	return [frappe._dict(row) for row in pull.supplier_rows(frappe.parse_json(candidate.product_data))]


def variant_values(candidate, variant_id):
	return {str(values.supplier_product_id): values for values in all_values(candidate)}[variant_id]
