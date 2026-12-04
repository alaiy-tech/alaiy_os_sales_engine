from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase

from sales_engine.listing import to_list
from sales_engine.tests.sourcing_fixtures import CUSTOMER, no_commit, set_up_store
from sales_engine.tests.test_listing_draft import shown_gap, store_connection

DETAIL = {"id": 3001, "variants": [{"id": 31, "stock": 50}, {"id": 32, "stock": 12}]}


class TestToList(IntegrationTestCase):
	def setUp(self):
		frappe.db.savepoint("before_test")
		self.no_commit = no_commit()
		self.no_commit.start()
		set_up_store()
		store_connection()
		self.candidate = shown_gap()
		self.items = {row.variant_id: row.item for row in self.candidate.variants}
		self.detail = patch("alaiy_os_commerce.catalogue_api.detail", return_value=DETAIL)
		self.enqueue = patch("sales_engine.listing.draft.frappe.enqueue")
		self.detail.start()
		self.enqueued = self.enqueue.start()

	def tearDown(self):
		self.detail.stop()
		self.enqueue.stop()
		self.no_commit.stop()
		frappe.db.rollback(save_point="before_test")
		frappe.clear_document_cache("Sales Engine Settings", "Sales Engine Settings")
		frappe.clear_document_cache("Sourcing Gates", "Sourcing Gates")

	def shortlist(self, item):
		frappe.get_doc({"doctype": "Item Shortlist", "customer": CUSTOMER, "item": item, "status": "Not Listed"}).db_insert()

	def state(self):
		return frappe.get_doc("Sourcing Candidate", self.candidate.name)

	def test_to_list_drafts_the_variant_asked_for(self):
		to_list.request(CUSTOMER, self.items["31"])
		candidate = self.state()
		self.assertEqual((candidate.listing_items, candidate.listing_status), (self.items["31"], "Drafting"))
		self.assertEqual(self.enqueued.call_args.kwargs["candidate"], self.candidate.name)

	def test_the_products_other_shortlisted_variants_are_drafted_with_it(self):
		self.shortlist(self.items["32"])
		to_list.request(CUSTOMER, self.items["31"])
		self.assertEqual(self.state().listing_items.split(), [self.items["31"], self.items["32"]])

	def test_listed_stock_is_the_supplier_stock_less_the_buffer(self):
		gates = frappe.get_single("Sourcing Gates")
		self.shortlist(self.items["32"])
		to_list.request(CUSTOMER, self.items["31"])
		rows = {row.variant_id: row for row in self.state().variants}
		for variant_id, stock in (("31", 50), ("32", 12)):
			self.assertEqual(rows[variant_id].stock, stock)
			self.assertEqual(rows[variant_id].listed_qty, max(0, min(stock - gates.stock_buffer, gates.max_listed_qty)))

	def test_a_chosen_brand_is_kept_and_an_unknown_one_refused(self):
		self.assertRaisesRegex(frappe.ValidationError, "Naya, BlueSailor", to_list.request, CUSTOMER, self.items["31"], "Petco")
		to_list.request(CUSTOMER, self.items["31"], "BlueSailor")
		self.assertEqual(self.state().listing_brand, "BlueSailor")

	def test_asking_again_while_drafting_is_refused(self):
		to_list.request(CUSTOMER, self.items["31"])
		self.assertRaisesRegex(frappe.ValidationError, "being drafted now", to_list.request, CUSTOMER, self.items["31"])

	def test_an_item_the_sales_engine_did_not_find_is_refused(self):
		self.assertRaisesRegex(frappe.ValidationError, "not a product the Sales Engine found", to_list.request, CUSTOMER, "_Test Item")
		self.candidate.db_set("status", "Rejected")
		self.assertRaisesRegex(frappe.ValidationError, "not a product the Sales Engine found", to_list.request, CUSTOMER, self.items["31"])

	def test_only_the_sales_engines_own_retailer_may_list(self):
		other = "_Test To List Other Retailer"
		if not frappe.db.exists("Customer", other):
			frappe.get_doc({"doctype": "Customer", "customer_name": other, "customer_type": "Company"}).insert(ignore_permissions=True)
		frappe.db.set_value("Sourcing Candidate", self.candidate.name, "customer", other)
		self.assertRaisesRegex(frappe.ValidationError, "runs for _Test Sourcing Retailer", to_list.request, other, self.items["31"])

	def test_state_reads_the_draft_for_the_product_page(self):
		self.assertIsNone(to_list.state(CUSTOMER, "_Test Item"))
		self.assertEqual(
			to_list.state(CUSTOMER, self.items["31"]),
			{"candidate": self.candidate.name, "new_listing": True, "asin": None, "status": None, "error": None, "brand": None, "draft": None, "brands": ["Naya", "BlueSailor"]},
		)
		self.candidate.db_set({"listing_status": "Needs brand", "listing_error": "fits none"})
		self.assertEqual(to_list.state(CUSTOMER, self.items["31"])["status"], "Needs brand")
		frappe.get_doc({"doctype": "Amazon Product Listing", "name": "3001-FAM", "sku": "3001-FAM", "is_variation_parent": 1}).db_insert()
		frappe.get_doc({"doctype": "Amazon Product Listing", "name": self.items["31"], "sku": self.items["31"], "parent_listing": "3001-FAM", "product": self.items["31"]}).db_insert()
		self.assertEqual(to_list.state(CUSTOMER, self.items["31"])["draft"], "3001-FAM")

	def test_a_variant_on_an_existing_amazon_listing_is_refused_not_swapped_for_its_siblings(self):
		self.shortlist(self.items["32"])
		frappe.db.set_value("Sourcing Candidate Variant", {"parent": self.candidate.name, "variant_id": "31"}, {"new_listing": 0, "asin": "B0RED"})
		self.assertRaisesRegex(frappe.ValidationError, "already on Amazon as B0RED", to_list.request, CUSTOMER, self.items["31"])
		self.enqueued.assert_not_called()
		# The product page offers that ASIN instead of writing a new product.
		state = to_list.state(CUSTOMER, self.items["31"])
		self.assertEqual((state["new_listing"], state["asin"]), (False, "B0RED"))

	def test_to_list_records_the_request_as_queued(self):
		from sales_engine.listing import progress

		to_list.request(CUSTOMER, self.items["31"])
		stored = frappe.parse_json(frappe.db.get_value("Sourcing Candidate", self.candidate.name, "listing_progress"))
		self.assertEqual((stored["state"], stored["steps"]), ("queued", []))
		self.assertEqual(progress.read(self.candidate.name)["state"], "queued")

	def test_without_supplier_stock_the_listed_quantity_setting_is_listed(self):
		self.detail.stop()
		self.detail = patch("alaiy_os_commerce.catalogue_api.detail", return_value={"id": 3001, "variants": [{"id": 31, "stock": None}, {"id": 32, "stock": None}]})
		self.detail.start()
		frappe.db.set_single_value("Sourcing Gates", {"require_stock": 0, "listed_qty": 12})
		frappe.clear_document_cache("Sourcing Gates", "Sourcing Gates")
		to_list.request(CUSTOMER, self.items["31"])
		row = next(row for row in self.state().variants if row.variant_id == "31")
		self.assertEqual((row.stock, row.listed_qty), (0, 12))
