from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase

from sales_engine.proposals import create, decide
from sales_engine.tests.sourcing_fixtures import CUSTOMER, no_commit, set_single, set_up_store, shown
from sales_engine.tests.test_proposal_checks import PROPOSAL
from sales_engine.tests.test_sourcing_records import make_user


class TestProposalDecide(IntegrationTestCase):
	def setUp(self):
		frappe.db.savepoint("before_test")
		self.no_commit = no_commit()
		self.no_commit.start()
		set_up_store()
		set_single("Sourcing Gates", {"ng_order_operations_limit": 1000})
		candidate = shown()
		red = candidate.variants[0]
		self.sku = red.item
		frappe.db.set_value("Sourcing Candidate Variant", red.name, {"item": self.sku, "kept": 1})
		self.patches = [
			patch("alaiy_os_connector_amazon_sp_api.spapi.listings.create_listing", side_effect=AssertionError("sent")),
			patch("alaiy_os_connector_amazon_sp_api.spapi.listings.update_listing", side_effect=AssertionError("sent")),
			patch("alaiy_os_connector_amazon_sp_api.spapi.listings.create_asin", side_effect=AssertionError("sent")),
			patch("alaiy_os_commerce.catalogue_api.Client.call", side_effect=AssertionError("sent")),
		]
		for p in self.patches:
			p.start()
		self.retailer = make_user("Retailer")
		self.other = "_test_proposal_other@example.com"
		if not frappe.db.exists("User", self.other):
			frappe.get_doc({"doctype": "User", "email": self.other, "first_name": "Other", "send_welcome_email": 0, "roles": [{"role": "Retailer"}]}).insert(ignore_permissions=True)
		if not frappe.db.exists("User Permission", {"user": self.retailer, "allow": "Customer", "for_value": CUSTOMER}):
			frappe.get_doc({"doctype": "User Permission", "user": self.retailer, "allow": "Customer", "for_value": CUSTOMER}).insert(ignore_permissions=True)
		frappe.clear_cache(user=self.retailer)
		self.enqueue = patch("sales_engine.proposals.decide.frappe.enqueue")
		self.enqueued = self.enqueue.start()

	def tearDown(self):
		for p in self.patches:
			p.stop()
		self.enqueue.stop()
		frappe.set_user("Administrator")
		self.no_commit.stop()
		frappe.db.rollback(save_point="before_test")
		frappe.clear_document_cache("Sales Engine Settings", "Sales Engine Settings")
		frappe.clear_document_cache("Supplier Catalogue API Settings", "Supplier Catalogue API Settings")
		frappe.clear_document_cache("Sourcing Gates", "Sourcing Gates")

	def make(self, kind="pause", payload=None, **kw):
		return create.create(kind, CUSTOMER, "chat", payload or {}, "because", sku=self.sku, **kw)

	def test_retailer_of_the_customer_approves_and_one_job_is_queued(self):
		proposal = self.make()
		frappe.set_user(self.retailer)
		self.assertEqual(decide.decide(proposal.name, "approve"), {"name": proposal.name, "status": "Approved"})
		doc = frappe.get_doc(PROPOSAL, proposal.name)
		self.assertEqual((doc.status, doc.decided_by), ("Approved", self.retailer))
		self.enqueued.assert_called_once()
		self.assertEqual(self.enqueued.call_args.kwargs["job_id"], f"proposal-apply-{proposal.name}")

	def test_retailer_of_another_customer_is_refused(self):
		proposal = self.make()
		frappe.set_user(self.other)
		self.assertRaises(frappe.PermissionError, decide.decide, proposal.name, "approve")
		self.enqueued.assert_not_called()

	def test_operations_cannot_decide_an_admin_kind(self):
		proposal = self.make("price_change", {"price": 599})
		frappe.set_user(self.retailer)
		self.assertRaises(frappe.PermissionError, decide.decide, proposal.name, "approve")

	def test_the_customers_retailer_admin_decides_an_admin_kind_and_no_other_customers(self):
		team_admin = "_test_proposal_team_admin@example.com"
		if not frappe.db.exists("User", team_admin):
			frappe.get_doc({"doctype": "User", "email": team_admin, "first_name": "Team Admin", "send_welcome_email": 0, "roles": [{"role": "Retailer"}, {"role": "Retailer Admin"}]}).insert(ignore_permissions=True)
		self.assertFalse(decide.may_decide("Admin", CUSTOMER, team_admin))
		frappe.get_doc({"doctype": "User Permission", "user": team_admin, "allow": "Customer", "for_value": CUSTOMER}).insert(ignore_permissions=True)
		frappe.clear_cache(user=team_admin)
		self.assertTrue(decide.may_decide("Admin", CUSTOMER, team_admin))
		self.assertFalse(decide.may_decide("Admin", CUSTOMER, self.retailer))

	def test_approve_twice_is_refused(self):
		proposal = self.make()
		decide.decide(proposal.name, "approve")
		self.assertRaises(frappe.ValidationError, decide.decide, proposal.name, "approve")
		self.assertEqual(self.enqueued.call_count, 1)

	def test_failed_can_be_approved_again(self):
		proposal = self.make()
		frappe.db.set_value(PROPOSAL, proposal.name, "status", "Failed")
		decide.decide(proposal.name, "approve")
		self.assertEqual(frappe.db.get_value(PROPOSAL, proposal.name, "status"), "Approved")
		self.enqueued.assert_called_once()
		self.assertRaisesRegex(frappe.ValidationError, "Only an Open or Failed proposal can be rejected", decide.decide, proposal.name, "reject", "no")

	def test_a_failed_proposal_can_be_rejected(self):
		proposal = self.make()
		frappe.db.set_value(PROPOSAL, proposal.name, "status", "Failed")
		decide.decide(proposal.name, "reject", "Not worth retrying")
		doc = frappe.get_doc(PROPOSAL, proposal.name)
		self.assertEqual((doc.status, doc.reject_reason), ("Rejected", "Not worth retrying"))
		self.enqueued.assert_not_called()

	def test_approve_refuses_when_the_deciding_role_changed(self):
		proposal = self.make()
		frappe.db.set_value(PROPOSAL, proposal.name, "decider_role", "Admin")
		self.assertRaisesRegex(frappe.ValidationError, "the deciding role changed since approval: now Operations", decide.decide, proposal.name, "approve")
		self.assertEqual(frappe.db.get_value(PROPOSAL, proposal.name, "status"), "Open")
		self.enqueued.assert_not_called()

	def test_changed_price_only_on_list_product_and_price_change(self):
		pause = self.make()
		self.assertRaisesRegex(frappe.ValidationError, "no price", decide.decide, pause.name, "approve", None, 500)
		change = self.make("price_change", {"price": 659})
		self.assertRaisesRegex(frappe.ValidationError, "below the retailer's price", decide.decide, change.name, "approve", None, 449)
		doc = frappe.get_doc(PROPOSAL, change.name)
		self.assertEqual(doc.status, "Open")
		self.assertEqual(frappe.parse_json(doc.payload)["price"], 659)
		self.enqueued.assert_not_called()

	def test_changed_price_is_saved_into_the_payload(self):
		change = self.make("price_change", {"price": 649})
		decide.decide(change.name, "approve", price=659)
		self.assertEqual(frappe.parse_json(frappe.db.get_value(PROPOSAL, change.name, "payload"))["price"], 659)

	def test_reject_needs_a_reason(self):
		proposal = self.make()
		self.assertRaises(frappe.ValidationError, decide.decide, proposal.name, "reject", "  ")
		decide.decide(proposal.name, "reject", "Too close to what I sell")
		doc = frappe.get_doc(PROPOSAL, proposal.name)
		self.assertEqual((doc.status, doc.reject_reason), ("Rejected", "Too close to what I sell"))
		self.enqueued.assert_not_called()

	def test_a_price_must_be_a_positive_number(self):
		change = self.make("price_change", {"price": 649})
		for bad in ("abc", -5, 0, "nan"):
			self.assertRaises(frappe.ValidationError, decide.decide, change.name, "approve", None, bad)
		self.assertEqual(frappe.db.get_value(PROPOSAL, change.name, "status"), "Open")
		self.enqueued.assert_not_called()

	def test_list_product_can_be_approved_at_a_changed_price(self):
		offer = self.make("list_product", {"sku": self.sku, "price": 649})
		decide.decide(offer.name, "approve", price=659)
		doc = frappe.get_doc(PROPOSAL, offer.name)
		self.assertEqual((doc.status, frappe.parse_json(doc.payload)["price"]), ("Approved", 659))
		self.enqueued.assert_called_once()
