import frappe


def execute():
	for name, product_data in frappe.get_all("Sourcing Candidate", filters={"product_data": ["is", "set"]}, fields=["name", "product_data"], as_list=True):
		frappe.db.set_value("Sourcing Candidate", name, "variant_count", len(frappe.parse_json(product_data)["variants"]), update_modified=False)
	frappe.db.sql(
		"""update `tabSourcing Candidate` candidate set passing_variants =
		(select count(*) from `tabSourcing Candidate Variant` variant where variant.parent = candidate.name and variant.passed = 1)"""
	)
