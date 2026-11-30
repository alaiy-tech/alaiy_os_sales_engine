from unittest.mock import patch

import frappe
from alaiy_os_commerce.curation import make_item_as_system
from alaiy_os_connector_amazon_sp_api.spapi import listings
from frappe.tests import IntegrationTestCase

from sales_engine.sourcing import approve
from sales_engine.tests.sourcing_fixtures import CUSTOMER, STORE, SUPPLIER, designed, gated, no_commit, product, set_single, set_up_store, variant
from sales_engine.tests.test_sourcing_records import make_user

PROPOSAL = "Sales Engine Proposal"
APPLY_USER = "_test_proposal_apply@example.com"
LISTINGS = "alaiy_os_connector_amazon_sp_api.spapi.listings"

BALL = product("2001", [variant("21", "Red", stock=50), variant("22", "Green", stock=12)])
DETAIL = {"id": "2001", "variants": [{"id": "21", "stock": 50}, {"id": "22", "stock": 12}]}


def shown():
	candidate = gated(BALL)
	candidate.status = "Shown"
	for row, asin in zip(candidate.variants, ("B0RED", "B0GRN")):
		row.update({"passed": 1, "asin": asin, "product_type": "PET_TOY", "buy_box": 693, "launch_price": 649, "landed_cost": 270.3, "gst_rate": 18})
	return designed(candidate, [("D1", "Red ball", "Matched", ["21"]), ("D2", "Green ball", "Matched", ["22"])])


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
		args = {"candidate": self.candidate.name, "design": "D1", "keep": ["21"], "prices": {}, "paired_ok": 1, "no_approval_needed": 1}
		args.update(overrides)
		return approve.approve(**args)

	def approve_both(self):
		first = self.approve()
		second = self.approve(design="D2", keep=["22"])
		return {"items": first["items"] + second["items"], "proposals": first["proposals"] + second["proposals"]}

	def test_approval_makes_items_and_saves_the_offer(self):
		result = self.approve_both()
		self.assertEqual(len(result["items"]), 2)
		candidate = frappe.get_doc("Sourcing Candidate", self.candidate.name)
		self.assertEqual(candidate.status, "Approved")
		rows = {row.variant_id: row for row in candidate.variants}
		red = frappe.parse_json(rows["21"].offer)
		self.assertEqual((red["asin"], red["price"], red["quantity"], red["sku"]), ("B0RED", 649, 30, result["items"][0]))
		self.assertEqual(frappe.parse_json(rows["22"].offer)["quantity"], 7)
		self.assertEqual(frappe.db.get_value("Supplier Product", f"{SUPPLIER}-21", "item"), result["items"][0])

	def test_approval_saves_listed_qty_and_item(self):
		result = self.approve_both()
		rows = {row.variant_id: row for row in frappe.get_doc("Sourcing Candidate", self.candidate.name).variants}
		self.assertEqual((rows["21"].listed_qty, rows["22"].listed_qty), (30, 7))
		self.assertEqual((rows["21"].item, rows["22"].item), tuple(result["items"]))

	def test_approval_creates_approved_list_product_per_variant_and_queues_them(self):
		result = self.approve_both()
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

	def drafted_gap(self):
		from sales_engine.tests.test_listing_draft import store_connection

		store_connection()
		candidate = designed(frappe.get_doc("Sourcing Candidate", self.candidate.name), [("D1", "Ball", "Gap", ["21", "22"])])
		candidate.update({"listing_status": "Drafted"})
		for row in candidate.variants:
			row.item = make_item_as_system(row.supplier_product)
			listings.draft_listing(row.item, title=f"Ball {row.variant_id}", price=649, quantity=0, product=row.item, images=[{"url": "/files/m.png", "is_main": 1}], connection=STORE, ignore_permissions=True)
		candidate.save(ignore_permissions=True)
		return {row.variant_id: row.item for row in candidate.variants}

	def test_a_new_listing_waits_for_its_draft(self):
		designed(frappe.get_doc("Sourcing Candidate", self.candidate.name), [("D1", "Ball", "Gap", ["21", "22"])])
		for status, words in ((None, "not been drafted"), ("Drafting", "still being drafted"), ("Failed", "draft failed")):
			frappe.db.set_value("Sourcing Candidate", self.candidate.name, "listing_status", status)
			with self.assertRaisesRegex(frappe.ValidationError, words):
				self.approve()
		self.assertEqual(frappe.db.count(PROPOSAL, {"sourcing_candidate": self.candidate.name}), 0)
		self.assertFalse(frappe.db.get_value("Sourcing Candidate Design", {"parent": self.candidate.name, "design": "D1"}, "decision"))

	def test_approving_a_drafted_new_listing_approves_publishing_the_kept_drafts(self):
		skus = self.drafted_gap()
		with patch(f"{LISTINGS}.preview_asin_creation", return_value={"ready": True, "blockers": []}):
			result = self.approve(keep=["21"])
		self.assertEqual(result["items"], [skus["21"]])
		proposal = frappe.get_doc(PROPOSAL, result["proposals"][0])
		self.assertEqual(len(result["proposals"]), 1)
		self.assertEqual((proposal.kind, proposal.status, proposal.created_by_kind, proposal.decided_by), ("publish_listing", "Approved", "sourcing", "Administrator"))
		self.assertEqual((proposal.sku, proposal.variant_id, proposal.sourcing_candidate), (skus["21"], "21", self.candidate.name))
		applies = [c.kwargs["job_id"] for c in self.enqueued.call_args_list if c.args[0] == "sales_engine.proposals.apply.run"]
		self.assertEqual(applies, [f"proposal-apply-{proposal.name}"])
		self.assertEqual(frappe.db.get_value("Amazon Product Listing", skus["21"], ["price", "quantity"]), (649, 30))
		self.assertFalse(frappe.db.exists("Amazon Product Listing", skus["22"]))
		rows = {row.variant_id: row for row in frappe.get_doc("Sourcing Candidate", self.candidate.name).variants}
		self.assertEqual((rows["21"].item, rows["22"].item, rows["21"].offer), (skus["21"], None, None))
		self.assertEqual(frappe.db.get_value("Sourcing Candidate", self.candidate.name, "status"), "Approved")
		self.assertFalse(frappe.db.exists(PROPOSAL, {"kind": "list_product", "sourcing_candidate": self.candidate.name}))

	def test_a_kept_variant_without_a_draft_is_refused(self):
		skus = self.drafted_gap()
		frappe.delete_doc("Amazon Product Listing", skus["22"], ignore_permissions=True)
		with self.assertRaisesRegex(frappe.ValidationError, "Variant 22 has no listing draft"):
			self.approve(keep=["21", "22"])

	def test_rejecting_a_new_listing_deletes_its_drafts(self):
		skus = self.drafted_gap()
		approve.reject(self.candidate.name, "D1", "Not for this store")
		self.assertFalse(any(frappe.db.exists("Amazon Product Listing", sku) for sku in skus.values()))
		self.assertFalse(any(row.item for row in frappe.get_doc("Sourcing Candidate", self.candidate.name).variants))

	def test_draft_again_queues_the_draft(self):
		self.assertRaisesRegex(frappe.ValidationError, "no draft", approve.draft_again, self.candidate.name)
		frappe.db.set_value("Sourcing Candidate", self.candidate.name, {"new_listing": 1, "listing_status": "Failed"})
		self.assertEqual(approve.draft_again(self.candidate.name), {"queued": True})
		self.assertEqual(self.enqueued.call_args.args[0], "sales_engine.listing.draft.run")
		self.assertEqual(frappe.db.get_value("Sourcing Candidate", self.candidate.name, "listing_status"), "Drafting")
		self.assertRaisesRegex(frappe.ValidationError, "being drafted now", approve.draft_again, self.candidate.name)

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
		self.assertRaises(frappe.PermissionError, approve.reject, self.candidate.name, "D1", "no")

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
		self.assertRaises(frappe.ValidationError, approve.reject, self.candidate.name, "D1", "  ")
		approve.reject(self.candidate.name, "D1", "Too close to what I sell")
		candidate = frappe.get_doc("Sourcing Candidate", self.candidate.name)
		self.assertEqual((candidate.status, candidate.designs[0].reject_reason), ("Shown", "Too close to what I sell"))

	def test_card_stays_shown_until_every_design_is_decided(self):
		self.approve()
		self.assertEqual(frappe.db.get_value("Sourcing Candidate", self.candidate.name, ["status", "decided_by"]), ("Shown", None))
		approve.reject(self.candidate.name, "D2", "Too plain")
		candidate = frappe.get_doc("Sourcing Candidate", self.candidate.name)
		self.assertEqual((candidate.status, candidate.decided_by), ("Approved", "Administrator"))
		self.assertEqual([(d.decision, d.reject_reason) for d in candidate.designs], [("Approved", None), ("Rejected", "Too plain")])

	def test_rejecting_every_design_rejects_the_card(self):
		approve.reject(self.candidate.name, "D1", "No")
		approve.reject(self.candidate.name, "D2", "Also no")
		self.assertEqual(frappe.db.get_value("Sourcing Candidate", self.candidate.name, ["status", "reject_reason"]), ("Rejected", "No; Also no"))

	def test_a_design_is_decided_once_and_keep_stays_inside_it(self):
		self.assertRaisesRegex(frappe.ValidationError, "Keep at least one", self.approve, keep=["22"])
		self.approve()
		self.assertRaisesRegex(frappe.ValidationError, "already", self.approve)
		self.assertRaisesRegex(frappe.ValidationError, "no design D9", self.approve, design="D9")

	def test_a_stopped_design_cannot_be_decided(self):
		candidate = designed(frappe.get_doc("Sourcing Candidate", self.candidate.name), [("D1", "Red ball", "Matched", ["21"]), ("D2", "Green ball", "Stopped", ["22"])])
		self.assertRaisesRegex(frappe.ValidationError, "nothing to decide", approve.reject, candidate.name, "D2", "No")

	def test_card_closes_when_designs_with_passing_variants_are_decided(self):
		candidate = designed(frappe.get_doc("Sourcing Candidate", self.candidate.name), [("D1", "Red ball", "Matched", ["21"]), ("D2", "Green ball", "Matched", ["22"]), ("D3", "Empty", "Matched", [])])
		self.approve()
		approve.reject(candidate.name, "D2", "No")
		self.assertEqual(frappe.db.get_value("Sourcing Candidate", candidate.name, "status"), "Approved")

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

