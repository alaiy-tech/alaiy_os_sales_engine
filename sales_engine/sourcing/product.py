import frappe
from alaiy_os_commerce import catalogue_api
from alaiy_os_commerce.supplier_item import make_supplier_item
from alaiy_os_commerce.utils import as_administrator

from sales_engine.sourcing import pull
from sales_engine.sourcing.common import required


def all_values(candidate):
	return [frappe._dict(row) for row in pull.supplier_rows(frappe.parse_json(candidate.product_data))]


def variant_values(candidate, variant_id):
	return {str(values.supplier_product_id): values for values in all_values(candidate)}[variant_id]


def make_item(candidate, row):
	settings = catalogue_api.settings()
	required(settings, "supplier")
	with as_administrator():
		return make_supplier_item(settings.supplier, variant_values(candidate, row.variant_id))
