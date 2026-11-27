from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase

from sales_engine.sourcing import approve
from sales_engine.tests.sourcing_fixtures import SUPPLIER, gated, no_commit, product, set_up_store, variant
from sales_engine.tests.test_sourcing_records import make_user

BALL = product("2001", [variant("21", "Red", stock=50), variant("22", "Green", stock=12)])
DETAIL = {"id": "2001", "variants": [{"id": "21", "stock": 50}, {"id": "22", "stock": 12}]}


def shown():
	candidate = gated(BALL)
	candidate.status = "Shown"
	for row, asin in zip(candidate.variants, ("B0RED", "B0GRN")):
		row.update({"passed": 1, "asin": asin, "product_type": "PET_TOY", "buy_box": 693, "launch_price": 649, "landed_cost": 270.3, "gst_rate": 18})
	candidate.save(ignore_permissions=True)
	return candidate


class TestSourcingApprove(IntegrationTestCase):
	def setUp(self):
		frappe.db.savepoint("before_test")
		self.no_commit = no_commit()
		self.no_commit.start()
		set_up_store()
		self.candidate = shown()
		self.patches = [
			patch("sales_engine.sourcing.approve.nayaglobal.product_detail", return_value=DETAIL),
			patch("sales_engine.sourcing.price.amazon_fee", return_value=88.0),
			patch("alaiy_os_connector_amazon_sp_api.spapi.pricing.competitive_summary", return_value={}),
			patch("alaiy_os_connector_amazon_sp_api.spapi.listings.create_listing", side_effect=AssertionError("published")),
		]
		for p in self.patches:
			p.start()
		self.enqueue = patch("sales_engine.sourcing.approve.frappe.enqueue")
		self.enqueued = self.enqueue.start()

	def tearDown(self):
		for p in self.patches:
			p.stop()
		self.enqueue.stop()
		frappe.set_user("Administrator")
		self.no_commit.stop()
		frappe.db.rollback(save_point="before_test")
		frappe.clear_document_cache("Sales Engine Settings", "Sales Engine Settings")
		frappe.clear_document_cache("Sourcing Gates", "Sourcing Gates")

	def approve(self, **overrides):
		args = {"candidate": self.candidate.name, "keep": ["21", "22"], "prices": {}, "paired_ok": 1, "no_approval_needed": 1}
		args.update(overrides)
		return approve.approve(**args)

	def test_approval_makes_items_and_saves_the_offer(self):
		result = self.approve()
		self.assertEqual(len(result["items"]), 2)
		candidate = frappe.get_doc("Sourcing Candidate", self.candidate.name)
		self.assertEqual(candidate.status, "Approved")
		rows = {row.variant_id: row for row in candidate.variants}
		red = frappe.parse_json(rows["21"].offer)
		self.assertEqual((red["asin"], red["price"], red["quantity"], red["sku"]), ("B0RED", 649, 30, result["items"][0]))
		self.assertEqual(frappe.parse_json(rows["22"].offer)["quantity"], 7)
		self.assertEqual(frappe.db.get_value("Supplier Product", f"{SUPPLIER}-21", "item"), result["items"][0])
		self.enqueued.assert_not_called()

	def test_approval_saves_listed_qty_and_item(self):
		result = self.approve()
		rows = {row.variant_id: row for row in frappe.get_doc("Sourcing Candidate", self.candidate.name).variants}
		self.assertEqual((rows["21"].listed_qty, rows["22"].listed_qty), (30, 7))
		self.assertEqual((rows["21"].item, rows["22"].item), tuple(result["items"]))

	def test_approving_a_new_listing_queues_the_draft(self):
		frappe.db.set_value("Sourcing Candidate", self.candidate.name, "new_listing", 1)
		self.approve(keep=["21"])
		self.enqueued.assert_called_once()
		args, kwargs = self.enqueued.call_args
		self.assertEqual(args[0], "sales_engine.listing.draft.run")
		self.assertEqual((kwargs["candidate"], kwargs["queue"], kwargs["enqueue_after_commit"]), (self.candidate.name, "long", True))
		self.assertEqual((kwargs["job_id"], kwargs["deduplicate"]), (f"listing-draft-{self.candidate.name}", True))
		self.assertEqual(frappe.db.get_value("Sourcing Candidate", self.candidate.name, "listing_status"), "Drafting")

	def test_approval_needs_both_ticks(self):
		self.assertRaises(frappe.ValidationError, self.approve, no_approval_needed=0)
		self.assertEqual(frappe.db.get_value("Sourcing Candidate", self.candidate.name, "status"), "Shown")

	def test_a_changed_price_that_fails_a_gate_is_refused(self):
		items_before = frappe.db.count("Item")
		self.assertRaises(frappe.ValidationError, self.approve, prices={"21": 399})
		self.assertEqual(frappe.db.count("Item"), items_before)
		self.assertEqual(frappe.db.get_value("Sourcing Candidate", self.candidate.name, "status"), "Shown")

	def test_approving_twice_is_refused(self):
		self.approve()
		items_after = frappe.db.count("Item")
		self.assertRaises(frappe.ValidationError, self.approve)
		self.assertEqual(frappe.db.count("Item"), items_after)

	def test_reject_needs_a_reason(self):
		self.assertRaises(frappe.ValidationError, approve.reject, self.candidate.name, "  ")
		approve.reject(self.candidate.name, "Too close to what I sell")
		candidate = frappe.get_doc("Sourcing Candidate", self.candidate.name)
		self.assertEqual((candidate.status, candidate.reject_reason), ("Rejected", "Too close to what I sell"))

	def test_store_agent_cannot_approve(self):
		frappe.set_user(make_user("Store Agent"))
		self.assertRaises(frappe.PermissionError, self.approve)

	def test_a_changed_price_must_be_positive_and_on_a_passing_variant(self):
		self.assertRaises(frappe.ValidationError, self.approve, prices={"21": 0})
		self.assertRaises(frappe.ValidationError, self.approve, keep=["21"], prices={"99": 600})

	def test_a_changed_price_above_the_cap_is_refused(self):
		frappe.db.set_value("Sourcing Candidate Variant", {"parent": self.candidate.name, "variant_id": "21"}, "buy_box", 2000)
		self.assertRaises(frappe.ValidationError, self.approve, prices={"21": 1500})

	def test_a_changed_price_in_the_fee_band_dead_zone_is_refused(self):
		from sales_engine.tests.sourcing_fixtures import set_single

		set_single("Sourcing Gates", {"price_cap": 2000})
		frappe.db.set_value("Sourcing Candidate Variant", {"parent": self.candidate.name, "variant_id": "21"}, "buy_box", 1500)
		with patch("sales_engine.sourcing.price.amazon_fee", side_effect=lambda asin, at, kg, gates: 88.0 if at <= 1000 else 88.0 + 0.125 * at):
			self.assertRaises(frappe.ValidationError, self.approve, prices={"21": 1099})

	def test_without_required_stock_the_offer_uses_the_maximum_quantity(self):
		from sales_engine.tests.sourcing_fixtures import set_single

		set_single("Sourcing Gates", {"require_stock": 0})
		no_stock = {"id": "2001", "variants": [{"id": "21", "stock": None}, {"id": "22", "stock": None}]}
		with patch("sales_engine.sourcing.approve.nayaglobal.product_detail", return_value=no_stock):
			self.approve(keep=["21"])
		row = next(r for r in frappe.get_doc("Sourcing Candidate", self.candidate.name).variants if r.variant_id == "21")
		self.assertEqual(frappe.parse_json(row.offer)["quantity"], 30)

	def test_approving_a_new_listing_makes_items_without_an_offer(self):
		frappe.db.set_value("Sourcing Candidate", self.candidate.name, "new_listing", 1)
		result = self.approve(keep=["21"])
		self.assertEqual(len(result["items"]), 1)
		row = next(r for r in frappe.get_doc("Sourcing Candidate", self.candidate.name).variants if r.variant_id == "21")
		self.assertFalse(row.offer)
		self.assertEqual(frappe.db.get_value("Sourcing Candidate", self.candidate.name, "status"), "Approved")
