import frappe
from frappe.tests import IntegrationTestCase

from sales_engine.patches import supplier_options
from sales_engine.sourcing import price
from sales_engine.tests.sourcing_fixtures import gated, no_commit, product, set_up_store, variant


class TestSupplierOptionsPatch(IntegrationTestCase):
	def setUp(self):
		frappe.db.savepoint("before_test")
		self.no_commit = no_commit()
		self.no_commit.start()
		set_up_store()

	def tearDown(self):
		self.no_commit.stop()
		frappe.db.rollback(save_point="before_test")
		frappe.clear_document_cache("Sales Engine Settings", "Sales Engine Settings")
		frappe.clear_document_cache("Supplier Catalogue API Settings", "Supplier Catalogue API Settings")
		frappe.clear_document_cache("Sourcing Gates", "Sourcing Gates")

	def options(self, item):
		value = frappe.db.get_value("Item", item, "supplier_options")
		return frappe.parse_json(value) if value else None

	def test_items_made_before_get_their_variant_options(self):
		candidate = gated(product("9201", [variant("92011", "Carrot [22*3cm]"), variant("92012", "Pea")]))
		for row in candidate.variants:
			row.update({"passed": 1, "nlc": 270.3, "sva": 519.2, "asp": 649})
			price.make_item(candidate, row)
		candidate.save(ignore_permissions=True)
		old, kept = (row.item for row in candidate.variants)
		# A row's own options may hold every spec; the product's variant options are what the variant is chosen by.
		frappe.db.set_value("Sourcing Candidate Variant", candidate.variants[0].name, "options", frappe.as_json({"Material": "Silicone", "Color": "Carrot [22*3cm]"}))
		frappe.db.set_value("Item", old, "supplier_options", None, update_modified=False)
		frappe.db.set_value("Item", kept, "supplier_options", frappe.as_json(["Model"]), update_modified=False)
		supplier_options.backfill()
		self.assertEqual(self.options(old), ["Color"])
		self.assertEqual(self.options(kept), ["Model"])
