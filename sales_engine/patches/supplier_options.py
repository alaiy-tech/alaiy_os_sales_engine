import frappe
from frappe.utils.fixtures import sync_fixtures


def execute():
	# The Item field is a commerce fixture, and fixtures sync after patches.
	sync_fixtures("alaiy_os_commerce")
	backfill()


def backfill():
	rows = frappe.db.sql(
		"""select variant.item, variant.variant_id, candidate.product_data
		from `tabSourcing Candidate Variant` variant
		join `tabSourcing Candidate` candidate on candidate.name = variant.parent
		join `tabItem` item on item.name = variant.item
		where ifnull(item.supplier_options, '') = '' and ifnull(candidate.product_data, '') != ''
		order by variant.creation""",
		as_dict=True,
	)
	for row in rows:
		variants = {str(variant["id"]): variant for variant in frappe.parse_json(row.product_data)["variants"]}
		names = list((variants.get(row.variant_id) or {}).get("options") or {})
		if names and not frappe.db.get_value("Item", row.item, "supplier_options"):
			frappe.db.set_value("Item", row.item, "supplier_options", frappe.as_json(names), update_modified=False)
