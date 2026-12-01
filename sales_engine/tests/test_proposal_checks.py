from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase

from sales_engine.proposals import checks, create, gates_version
from sales_engine.sourcing import approve
from sales_engine.tests.sourcing_fixtures import CUSTOMER, STORE, no_commit, set_single, set_up_store
from sales_engine.tests.test_sourcing_approve import shown

PROPOSAL = "Sales Engine Proposal"


class TestProposalChecks(IntegrationTestCase):
	def setUp(self):
		frappe.db.savepoint("before_test")
		self.no_commit = no_commit()
		self.no_commit.start()
		set_up_store()
		set_single("Sourcing Gates", {"ng_order_operations_limit": 1000})
		self.candidate = shown()
		self.red, self.green = self.candidate.variants
		self.sourced = self.red.item
		frappe.db.set_value("Sourcing Candidate Variant", self.red.name, "kept", 1)
		self.unsourced = self.green.item
		frappe.db.set_value("Sourcing Candidate Variant", self.green.name, "item", None)
		self.patches = [
			patch("alaiy_os_connector_amazon_sp_api.spapi.listings.create_listing", side_effect=AssertionError("sent")),
			patch("alaiy_os_connector_amazon_sp_api.spapi.listings.update_listing", side_effect=AssertionError("sent")),
			patch("alaiy_os_connector_amazon_sp_api.spapi.listings.create_asin", side_effect=AssertionError("sent")),
			patch("alaiy_os_commerce.catalogue_api.Client.call", side_effect=AssertionError("sent")),
		]
		self.mocks = [p.start() for p in self.patches]

	def tearDown(self):
		for p in self.patches:
			p.stop()
		frappe.set_user("Administrator")
		self.no_commit.stop()
		frappe.db.rollback(save_point="before_test")
		frappe.clear_document_cache("Sales Engine Settings", "Sales Engine Settings")
		frappe.clear_document_cache("Supplier Catalogue API Settings", "Supplier Catalogue API Settings")
		frappe.clear_document_cache("Sourcing Gates", "Sourcing Gates")

	def gates(self):
		return frappe.get_single("Sourcing Gates")

	def by_name(self, results):
		return {c["check"]: c for c in results}

	def test_a_price_below_sva_fails(self):
		results, values = checks.price_checks(self.red, 449, self.gates())
		self.assertEqual(results, [
			{"check": "Retailer's price", "result": "fail", "reason": "₹449 is below the retailer's price ₹519.20"},
			{"check": "Price cap", "result": "pass", "reason": "₹449 is under the ₹1,000 cap"},
		])
		self.assertEqual(values, {"asp": 449})

	def test_a_price_at_sva_passes_and_at_the_cap_fails(self):
		results, _ = checks.price_checks(self.red, 519.2, self.gates())
		self.assertEqual([c["result"] for c in results], ["pass", "pass"])
		results, _ = checks.price_checks(self.red, 1000, self.gates())
		self.assertEqual(self.by_name(results)["Price cap"], {"check": "Price cap", "result": "fail", "reason": "₹1,000 is above the ₹1,000 cap"})

	def test_an_unpriced_row_or_a_price_of_zero_fails(self):
		self.assertEqual(checks.price_checks(self.red, 0, self.gates()), ([{"check": "Price", "result": "fail", "reason": "A price must be above ₹0."}], {}))
		self.red.sva = 0
		self.assertEqual(checks.price_checks(self.red, 649, self.gates()), ([{"check": "Priced", "result": "fail", "reason": "Variant 21 is not priced."}], {}))
		proposal = create.create("list_product", CUSTOMER, "sourcing", {"sku": self.sourced, "price": 0}, "sourced", status="Approved", sku=self.sourced)
		self.assertEqual(frappe.parse_json(proposal.checks_at_creation)[0]["reason"], "A price must be above ₹0.")

	def test_the_buy_box_is_not_a_check(self):
		results, _ = checks.price_checks(self.red, 950, self.gates())
		self.assertEqual([c["check"] for c in results], ["Retailer's price", "Price cap"])
		self.assertEqual([c["result"] for c in results], ["pass", "pass"])

	def test_price_change_without_cost_is_refused_at_creation(self):
		with self.assertRaisesRegex(frappe.ValidationError, r"not enough data \(the retailer's price\)"):
			create.create("price_change", CUSTOMER, "chat", {"price": 599}, "cheaper", sku=self.unsourced)
		frappe.db.set_value("Sourcing Candidate Variant", self.red.name, "sva", 0)
		with self.assertRaisesRegex(frappe.ValidationError, r"not enough data \(the retailer's price\)"):
			create.create("price_change", CUSTOMER, "chat", {"price": 599}, "cheaper", sku=self.sourced)
		self.assertFalse(frappe.db.exists(PROPOSAL, {"kind": "price_change"}))

	def test_restock_without_a_nayaglobal_variant_is_refused(self):
		for kind in ("restock_po", "place_ng_order"):
			with self.assertRaisesRegex(frappe.ValidationError, "no NayaGlobal variant"):
				create.create(kind, CUSTOMER, "chat", {"quantity": 10, "cost": 500}, "low stock", sku=self.unsourced)
		self.assertFalse(frappe.db.exists(PROPOSAL, {"sku": self.unsourced}))
		restock = create.create("restock_po", CUSTOMER, "chat", {"quantity": 10}, "low stock", sku=self.sourced)
		self.assertEqual(frappe.parse_json(restock.checks_at_creation)[0]["result"], "pass")

	def test_a_failing_price_gate_is_recorded_not_refused_at_creation(self):
		proposal = create.create("price_change", CUSTOMER, "chat", {"price": 449}, "cheaper", sku=self.sourced)
		self.assertEqual((proposal.status, proposal.decider_role), ("Open", "Admin"))
		self.assertEqual(proposal.gates_version_at_creation, gates_version())
		recorded = self.by_name(frappe.parse_json(proposal.checks_at_creation))
		self.assertEqual(recorded["Retailer's price"]["result"], "fail")
		self.assertEqual(recorded["Cost"]["result"], "pass")

	def test_list_product_checks_at_the_offer_price(self):
		proposal = create.create("list_product", CUSTOMER, "sourcing", {"sku": self.sourced, "price": 649}, "sourced", status="Approved", sku=self.sourced)
		recorded = frappe.parse_json(proposal.checks_at_creation)
		self.assertTrue(recorded and all(c["result"] == "pass" for c in recorded), recorded)
		self.assertEqual(proposal.status, "Approved")

	def test_publish_listing_without_an_asin_needs_a_ready_preview(self):
		preview = {"ready": False, "blockers": ["No GTIN exemption"], "attributes": {}}
		with patch("alaiy_os_connector_amazon_sp_api.spapi.listings.preview_asin_creation", return_value=preview) as previewed:
			proposal = create.create("publish_listing", CUSTOMER, "apply", {"fields": {}}, "drafted", sku=self.sourced)
		previewed.assert_called_once_with(self.sourced)
		self.assertEqual(frappe.parse_json(proposal.checks_at_creation), [
			{"check": "Main photo", "result": "fail", "reason": checks.NO_MAIN},
			{"check": "ASIN creation", "result": "fail", "reason": "No GTIN exemption"},
		])

		frappe.get_doc({"doctype": "Amazon Product Listing", "name": self.sourced, "sku": self.sourced, "connection": STORE}).db_insert()
		frappe.get_doc({"doctype": "Amazon Listing Image", "name": "_T-MAIN", "parent": self.sourced, "parenttype": "Amazon Product Listing", "parentfield": "images", "image_url": "/files/main.png", "is_main": 1}).db_insert()
		with patch("alaiy_os_connector_amazon_sp_api.spapi.listings.preview_asin_creation", return_value=dict(preview, ready=True, blockers=[])):
			self.assertEqual(checks.run(proposal), [{"check": "ASIN creation", "result": "pass", "reason": "ready to create the ASIN"}])

	def test_publish_listing_changes_only_content_fields(self):
		frappe.get_doc({"doctype": "Amazon Product Listing", "name": self.sourced, "sku": self.sourced, "connection": STORE, "asin": "B0RED"}).db_insert()
		with self.assertRaisesRegex(frappe.ValidationError, "a listing edit may change only title, description, bullet_points, keywords, images; not price, quantity$"):
			create.create("publish_listing", CUSTOMER, "chat", {"fields": {"title": "Cat ball", "quantity": 0, "price": 1}}, "edit", sku=self.sourced)
		proposal = create.create("publish_listing", CUSTOMER, "chat", {"fields": {"title": "Cat ball"}}, "edit", sku=self.sourced)
		self.assertEqual(frappe.parse_json(proposal.checks_at_creation), [])

	def test_pause_has_no_checks(self):
		proposal = create.create("pause", CUSTOMER, "chat", {}, "out of stock", sku=self.unsourced)
		self.assertEqual(frappe.parse_json(proposal.checks_at_creation), [])

	def test_decider_role(self):
		self.assertEqual(checks.decider_role("price_change", {"price": 599}), "Admin")
		self.assertEqual(checks.decider_role("restock_po", {}), "Admin")
		self.assertEqual(checks.decider_role("pause", {}), "Operations")
		self.assertEqual(checks.decider_role("place_ng_order", {"cost": 900}), "Admin")
		self.assertEqual(checks.decider_role("place_ng_order", {"cost": 1200}), "Admin")
		set_single("Sourcing Gates", {"ng_order_operations_limit": None})
		self.assertEqual(checks.decider_role("place_ng_order", {"cost": 900}), "Admin")

	def test_existing_reprice_still_refuses(self):
		self.assertRaisesRegex(frappe.ValidationError, "below the retailer's price", approve.reprice, self.red, 449, self.gates())
		self.assertEqual(self.red.asp, 649)
		approve.reprice(self.red, 659, self.gates())
		self.assertEqual(self.red.asp, 659)

	def test_list_product_without_a_sourced_row_is_refused(self):
		with self.assertRaisesRegex(frappe.ValidationError, "not a sourced SKU"):
			create.create("list_product", CUSTOMER, "sourcing", {"sku": "NOPE", "price": 649}, "sourced", sku="NOPE")


		self.mocks[1].assert_not_called()
