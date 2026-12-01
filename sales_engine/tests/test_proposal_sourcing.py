from unittest.mock import patch

import frappe
from alaiy_os_commerce.patches.v0 import nayaglobal_price_lists
from alaiy_os_commerce.tests.utils import pin_exchange_rate
from frappe.tests import IntegrationTestCase

from sales_engine.proposals import apply, create, decide, sources
from sales_engine.tests.sourcing_fixtures import CUSTOMER, no_commit, set_single, set_up_store
from sales_engine.tests.test_sourcing_approve import APPLY_USER, DETAIL, PROPOSAL, shown

LISTINGS = "alaiy_os_connector_amazon_sp_api.spapi.listings"


class TestProposalSourcing(IntegrationTestCase):
	def setUp(self):
		frappe.db.savepoint("before_test")
		self.no_commit = no_commit()
		self.no_commit.start()
		set_up_store()
		if not frappe.db.exists("User", APPLY_USER):
			frappe.get_doc({"doctype": "User", "email": APPLY_USER, "first_name": "Apply", "send_welcome_email": 0}).insert(ignore_permissions=True)
		set_single("Sales Engine Settings", {"apply_user": APPLY_USER, "live_writes": 0})
		self.candidate = shown()
		self.patches = {
			"detail": patch("alaiy_os_commerce.catalogue_api.detail", return_value=DETAIL),
			"create_listing": patch(f"{LISTINGS}.create_listing", side_effect=AssertionError("sent")),
			"update_listing": patch(f"{LISTINGS}.update_listing", side_effect=AssertionError("sent")),
			"create_asin": patch(f"{LISTINGS}.create_asin", side_effect=AssertionError("sent")),
			"preview": patch(f"{LISTINGS}.preview_asin_creation", return_value={"ready": True, "blockers": []}),
			"request": patch("alaiy_os_commerce.catalogue_api.Client.call", side_effect=AssertionError("sent")),
			"enqueue": patch("frappe.enqueue"),
		}
		self.mocks = {name: p.start() for name, p in self.patches.items()}

	def tearDown(self):
		for p in self.patches.values():
			p.stop()
		frappe.set_user("Administrator")
		self.no_commit.stop()
		frappe.db.rollback(save_point="before_test")
		frappe.clear_document_cache("Sales Engine Settings", "Sales Engine Settings")
		frappe.clear_document_cache("Supplier Catalogue API Settings", "Supplier Catalogue API Settings")
		frappe.clear_document_cache("Sourcing Gates", "Sourcing Gates")

	def usd_prices(self, *amounts):
		nayaglobal_price_lists.execute()
		pin_exchange_rate("USD", "INR", 80)
		pin_exchange_rate("INR", "CNY", 0.1)
		data = frappe.parse_json(self.candidate.product_data)
		for row, amount in zip(data["variants"], amounts or (1.00, 2.00), strict=True):
			row.update({"price": {"amount": amount, "currency": "usd"}, "weight_kg": 0.08, "dimensions": {"length": 5, "width": 5, "height": 5}})
		frappe.db.set_value("Sourcing Candidate", self.candidate.name, "product_data", frappe.as_json(data))

	def add_variants(self, variant_ids):
		proposal = sources.propose_variants(self.candidate.name, variant_ids)
		decide.decide(proposal.name, "approve")
		return proposal

	def test_add_variants_makes_list_product_for_passing_variants_only(self):
		self.usd_prices()
		candidate = frappe.get_doc("Sourcing Candidate", self.candidate.name)
		candidate.append("checks", {"step": "price", "check": "Price", "result": "fail", "reason": "stale", "variant_id": "21"})
		candidate.save(ignore_permissions=True)
		proposal = sources.propose_variants(self.candidate.name, ["21", "22"])
		self.assertEqual((proposal.kind, proposal.status, proposal.created_by_kind, proposal.sourcing_candidate), ("add_variants", "Open", "rules", self.candidate.name))
		self.assertEqual(frappe.parse_json(proposal.payload), {"variant_ids": ["21", "22"]})

		decide.decide(proposal.name, "approve")
		apply.run(proposal.name)

		proposal.reload()
		self.assertEqual((proposal.status, proposal.error), ("Applied", None))
		outcome = frappe.parse_json(proposal.result)["variants"]
		self.assertEqual((outcome["21"]["result"], outcome["22"]["result"]), ("pass", "fail"))
		self.assertNotIn("proposal", outcome["22"])
		listed = frappe.get_all(PROPOSAL, {"kind": "list_product", "sourcing_candidate": self.candidate.name}, ["name", "sku", "status", "created_by_kind", "customer", "payload"])
		self.assertEqual(len(listed), 1)
		rows = {row.variant_id: row for row in frappe.get_doc("Sourcing Candidate", self.candidate.name).variants}
		self.assertEqual((listed[0].sku, listed[0].status, listed[0].created_by_kind, listed[0].customer), (rows["21"].item, "Open", "apply", CUSTOMER))
		offer = frappe.parse_json(listed[0].payload)
		self.assertEqual((offer["asin"], offer["price"], offer["quantity"]), ("B0RED", 902, 30))
		self.assertEqual(outcome["21"]["proposal"], listed[0].name)
		self.assertEqual(proposal.follow_up, listed[0].name)
		self.assertEqual((rows["21"].kept, rows["22"].kept), (1, 0))
		self.mocks["create_listing"].assert_not_called()
		reasons = [c.reason for c in frappe.get_doc("Sourcing Candidate", self.candidate.name).checks if c.step == "price" and c.variant_id == "21"]
		self.assertEqual(reasons, ["ASP ₹902 is ₹209 above the Buy Box ₹693"])

	def test_a_partway_failure_leaves_nothing_behind_and_approving_again_makes_one(self):
		self.usd_prices(1.00, 1.00)
		self.mocks["detail"].return_value = {"id": "2001", "variants": [{"id": "21", "stock": 50}, {"id": "22", "stock": None}]}
		items_before = frappe.db.count("Item")
		proposal = self.add_variants(["21", "22"])
		apply.run(proposal.name)
		proposal.reload()
		self.assertEqual(proposal.status, "Failed")
		self.assertIn("no stock for variant 22", proposal.error)
		self.assertEqual(frappe.db.count("Item"), items_before)
		self.assertEqual(frappe.db.count(PROPOSAL, {"kind": "list_product", "sourcing_candidate": self.candidate.name}), 0)
		self.assertFalse(any(row.kept for row in frappe.get_doc("Sourcing Candidate", self.candidate.name).variants))

		self.mocks["detail"].return_value = DETAIL
		decide.decide(proposal.name, "approve")
		apply.run(proposal.name)
		self.assertEqual(frappe.db.get_value(PROPOSAL, proposal.name, "status"), "Applied")
		self.assertEqual(frappe.db.count(PROPOSAL, {"kind": "list_product", "sourcing_candidate": self.candidate.name}), 2)

	def test_add_variants_gives_a_passing_variant_without_an_item_its_item(self):
		self.usd_prices(1.00, 1.00)
		item = next(row.item for row in self.candidate.variants if row.variant_id == "22")
		frappe.db.set_value("Sourcing Candidate Variant", {"parent": self.candidate.name, "variant_id": "22"}, "item", None)
		proposal = self.add_variants(["22"])
		apply.run(proposal.name)
		row = next(row for row in frappe.get_doc("Sourcing Candidate", self.candidate.name).variants if row.variant_id == "22")
		self.assertEqual((row.item, row.kept), (item, 1))
		self.assertEqual(frappe.db.get_value(PROPOSAL, {"kind": "list_product", "sourcing_candidate": self.candidate.name}, "sku"), item)

	def test_add_variants_skips_a_variant_kept_since_it_was_proposed(self):
		self.usd_prices()
		proposal = self.add_variants(["21"])
		frappe.db.set_value("Sourcing Candidate Variant", {"parent": self.candidate.name, "variant_id": "21"}, "kept", 1)
		apply.run(proposal.name)
		outcome = frappe.parse_json(frappe.db.get_value(PROPOSAL, proposal.name, "result"))["variants"]
		self.assertEqual(outcome["21"]["result"], "skipped")
		self.assertEqual(frappe.db.count(PROPOSAL, {"kind": "list_product", "sourcing_candidate": self.candidate.name}), 0)
		self.assertRaises(frappe.ValidationError, sources.propose_variants, self.candidate.name, ["21"])

	def test_add_variants_refuses_only_new_listing_variants(self):
		frappe.db.set_value("Sourcing Candidate Variant", {"parent": self.candidate.name, "variant_id": "21"}, "new_listing", 1)
		self.assertRaisesRegex(frappe.ValidationError, "21 is a new-listing variant", sources.propose_variants, self.candidate.name, ["21"])
		self.assertEqual(sources.propose_variants(self.candidate.name, ["22"]).kind, "add_variants")
		name = create.create("add_variants", CUSTOMER, "rules", {"variant_ids": ["21"]}, "test", status="Approved", decided_by="Administrator", sourcing_candidate=self.candidate.name).name
		apply.run(name)
		self.assertEqual(frappe.db.get_value(PROPOSAL, name, "status"), "Failed")
		self.assertIn("new-listing variant", frappe.db.get_value(PROPOSAL, name, "error"))

	def test_a_variant_that_never_passed_is_not_added(self):
		self.usd_prices(1.00, 1.00)
		frappe.db.set_value("Sourcing Candidate Variant", {"parent": self.candidate.name, "variant_id": "22"}, {"item": None, "passed": 0})
		self.assertRaisesRegex(frappe.ValidationError, "Name passing variants of .*: 21$", sources.propose_variants, self.candidate.name, ["22"])
		name = create.create("add_variants", CUSTOMER, "rules", {"variant_ids": ["22"]}, "test", status="Approved", decided_by="Administrator", sourcing_candidate=self.candidate.name).name
		apply.run(name)
		self.assertEqual(frappe.db.get_value(PROPOSAL, name, "status"), "Failed")
		self.assertIn("Variant 22 has not passed the sourcing checks; it cannot be added.", frappe.db.get_value(PROPOSAL, name, "error"))
		self.assertFalse(frappe.db.get_value("Sourcing Candidate Variant", {"parent": self.candidate.name, "variant_id": "22"}, "item"))

	def test_propose_variants_refuses_an_unknown_variant(self):
		self.assertRaises(frappe.ValidationError, sources.propose_variants, self.candidate.name, ["99"])
