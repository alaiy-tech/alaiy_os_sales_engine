from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase

from sales_engine.proposals import apply
from sales_engine.sourcing import approve
from sales_engine.tests.sourcing_fixtures import CUSTOMER, SUPPLIER, gated, no_commit, product, set_single, set_up_store, variant
from sales_engine.tests.test_sourcing_records import make_user

PROPOSAL = "Sales Engine Proposal"
APPLY_USER = "_test_proposal_apply@example.com"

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
			patch("alaiy_os_connector_amazon_sp_api.spapi.listings.update_listing", side_effect=AssertionError("published")),
			patch("alaiy_os_connector_amazon_sp_api.spapi.listings.create_asin", side_effect=AssertionError("published")),
			patch("sales_engine.sourcing.nayaglobal.requests.request", side_effect=AssertionError("sent")),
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

	def test_approval_saves_listed_qty_and_item(self):
		result = self.approve()
		rows = {row.variant_id: row for row in frappe.get_doc("Sourcing Candidate", self.candidate.name).variants}
		self.assertEqual((rows["21"].listed_qty, rows["22"].listed_qty), (30, 7))
		self.assertEqual((rows["21"].item, rows["22"].item), tuple(result["items"]))

	def test_approval_creates_approved_list_product_per_variant_and_queues_them(self):
		result = self.approve()
		self.assertEqual(len(result["proposals"]), 2)
		rows = {row.variant_id: row for row in frappe.get_doc("Sourcing Candidate", self.candidate.name).variants}
		for name, variant_id in zip(result["proposals"], ("21", "22")):
			proposal = frappe.get_doc(PROPOSAL, name)
			self.assertEqual((proposal.kind, proposal.status, proposal.created_by_kind), ("list_product", "Approved", "sourcing"))
			self.assertEqual((proposal.decided_by, proposal.sku, proposal.customer), ("Administrator", rows[variant_id].item, CUSTOMER))
			self.assertTrue(proposal.decided_on)
			self.assertEqual(frappe.parse_json(proposal.payload), frappe.parse_json(rows[variant_id].offer))
		self.assertEqual(self.enqueued.call_count, 2)
		self.assertEqual([c.kwargs["job_id"] for c in self.enqueued.call_args_list], [f"proposal-apply-{name}" for name in result["proposals"]])
		self.assertEqual({c.args[0] for c in self.enqueued.call_args_list}, {"sales_engine.proposals.apply.run"})

	def test_approving_a_new_listing_creates_one_proposal_and_its_apply_drafts(self):
		frappe.db.set_value("Sourcing Candidate", self.candidate.name, "new_listing", 1)
		result = self.approve()
		self.assertEqual(len(result["proposals"]), 1)
		proposal = frappe.get_doc(PROPOSAL, result["proposals"][0])
		self.assertEqual((proposal.kind, proposal.status, proposal.decided_by), ("list_product", "Approved", "Administrator"))
		self.assertFalse(proposal.sku)
		self.assertEqual(frappe.parse_json(proposal.payload), {"new_asin": 1})
		self.assertEqual(frappe.db.get_value("Sourcing Candidate", self.candidate.name, "listing_status"), "Drafting")
		self.assertEqual([c.kwargs["job_id"] for c in self.enqueued.call_args_list], [f"proposal-apply-{proposal.name}"])

		if not frappe.db.exists("User", APPLY_USER):
			frappe.get_doc({"doctype": "User", "email": APPLY_USER, "first_name": "Apply", "send_welcome_email": 0}).insert(ignore_permissions=True)
		set_single("Sales Engine Settings", {"apply_user": APPLY_USER, "live_writes": 0})
		log = {sku: {"model": "claude-listing-test", "photos_kept": ["/files/a.png"], "photos_dropped": [], "error": None} for sku in result["items"]}
		with (
			patch("sales_engine.listing.draft.draft", return_value=(result["items"], log)),
			patch("alaiy_os_connector_amazon_sp_api.spapi.listings.preview_asin_creation", return_value={"ready": True, "blockers": []}),
		):
			apply.run(proposal.name)

		proposal.reload()
		self.assertEqual((proposal.status, proposal.error, proposal.dry_run), ("Applied", None, 0))
		runs = frappe.parse_json(proposal.result)["runs"]
		self.assertEqual(len(runs), 1)
		self.assertEqual((runs[0]["skus"], runs[0]["error"]), (log, None))
		publish = frappe.get_all(PROPOSAL, {"kind": "publish_listing", "sourcing_candidate": self.candidate.name}, ["name", "sku", "status", "created_by_kind", "customer"], order_by="creation asc")
		self.assertEqual([(p.sku, p.status, p.created_by_kind, p.customer) for p in publish], [(sku, "Open", "apply", CUSTOMER) for sku in result["items"]])
		self.assertEqual(proposal.follow_up, publish[0].name)
		self.assertEqual(frappe.db.get_value("Sourcing Candidate", self.candidate.name, "listing_status"), "Drafted")

	def test_a_retailer_of_the_store_may_approve(self):
		retailer = make_user("Retailer")
		if not frappe.db.exists("User Permission", {"user": retailer, "allow": "Customer", "for_value": CUSTOMER}):
			frappe.get_doc({"doctype": "User Permission", "user": retailer, "allow": "Customer", "for_value": CUSTOMER}).insert(ignore_permissions=True)
		frappe.clear_cache(user=retailer)
		self.addCleanup(frappe.clear_cache, user=retailer)
		frappe.set_user(retailer)
		result = self.approve(keep=["21"])
		self.assertEqual(frappe.db.get_value(PROPOSAL, result["proposals"][0], "decided_by"), retailer)

	def test_operations_without_the_store_cannot_approve_or_reject(self):
		frappe.set_user(make_user("Operations"))
		self.assertRaises(frappe.PermissionError, self.approve)
		self.assertRaises(frappe.PermissionError, approve.reject, self.candidate.name, "no")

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
