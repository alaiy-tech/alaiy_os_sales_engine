from unittest.mock import patch

import frappe
from alaiy_os_connector_amazon_sp_api.spapi import listings
from frappe.tests import IntegrationTestCase

from sales_engine.listing import draft
from sales_engine.sourcing import approve, price
from sales_engine.tests.sourcing_fixtures import CUSTOMER, STORE, SUPPLIER, gated, no_commit, product, set_single, set_up_store, variant
from sales_engine.tests.test_sourcing_records import make_user

PROPOSAL = "Sales Engine Proposal"
APPLY_USER = "_test_proposal_apply@example.com"
LISTINGS = "alaiy_os_connector_amazon_sp_api.spapi.listings"

BALL = product("2001", [variant("21", "Red", stock=50), variant("22", "Green", stock=12)])
DETAIL = {"id": 2001, "variants": [{"id": 21, "stock": 50}, {"id": 22, "stock": 12}]}


def shown():
	candidate = gated(BALL)
	candidate.status = "Shown"
	for row, asin in zip(candidate.variants, ("B0RED", "B0GRN")):
		row.update({"passed": 1, "asin": asin, "product_type": "PET_TOY", "buy_box": 693, "nlc": 270.3, "sva": 519.2, "asp": 649})
		price.make_item(candidate, row)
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
			patch("alaiy_os_commerce.catalogue_api.detail", return_value=DETAIL),
			patch("alaiy_os_connector_amazon_sp_api.spapi.listings.create_listing", side_effect=AssertionError("published")),
			patch("alaiy_os_connector_amazon_sp_api.spapi.listings.update_listing", side_effect=AssertionError("published")),
			patch("alaiy_os_connector_amazon_sp_api.spapi.listings.create_asin", side_effect=AssertionError("published")),
			patch("alaiy_os_commerce.catalogue_api.Client.call", side_effect=AssertionError("sent")),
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
		frappe.clear_document_cache("Supplier Catalogue API Settings", "Supplier Catalogue API Settings")
		frappe.clear_document_cache("Sourcing Gates", "Sourcing Gates")

	def approve(self, **overrides):
		args = {"candidate": self.candidate.name, "keep": ["21", "22"], "prices": {}, "paired_ok": 1, "no_approval_needed": 1}
		args.update(overrides)
		return approve.approve(**args)

	def test_approval_offers_the_items_made_at_pricing(self):
		items = {row.variant_id: row.item for row in self.candidate.variants}
		items_before = frappe.db.count("Item")
		result = self.approve()
		self.assertEqual(frappe.db.count("Item"), items_before)
		self.assertEqual(result["items"], [items["21"], items["22"]])
		self.assertEqual(len(result["items"]), 2)
		candidate = frappe.get_doc("Sourcing Candidate", self.candidate.name)
		self.assertEqual(candidate.status, "Approved")
		rows = {row.variant_id: row for row in candidate.variants}
		red = frappe.parse_json(rows["21"].offer)
		self.assertEqual((red["asin"], red["price"], red["quantity"], red["sku"]), ("B0RED", 649, 30, result["items"][0]))
		self.assertEqual(frappe.parse_json(rows["22"].offer)["quantity"], 7)
		self.assertEqual(frappe.db.get_value("Item", {"supplier": SUPPLIER, "supplier_product_id": "21"}), result["items"][0])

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

	def drafted_gap(self):
		from sales_engine.tests.test_listing_draft import store_connection

		store_connection()
		candidate = frappe.get_doc("Sourcing Candidate", self.candidate.name)
		candidate.update({"new_listing": 1, "listing_status": "Drafted"})
		for row in candidate.variants:
			row.new_listing = 1
			listings.draft_listing(draft.child_sku(candidate, row), title=f"Ball {row.variant_id}", price=649, quantity=0, product=row.item, images=[{"url": "/files/m.png", "is_main": 1}], connection=STORE, ignore_permissions=True)
		candidate.save(ignore_permissions=True)
		return {row.variant_id: draft.child_sku(candidate, row) for row in candidate.variants}

	def test_a_new_listing_waits_for_its_draft(self):
		frappe.db.set_value("Sourcing Candidate", self.candidate.name, "new_listing", 1)
		frappe.db.set_value("Sourcing Candidate Variant", {"parent": self.candidate.name}, "new_listing", 1)
		for status, words in ((None, "not been drafted"), ("Drafting", "still being drafted"), ("Failed", "draft failed")):
			frappe.db.set_value("Sourcing Candidate", self.candidate.name, "listing_status", status)
			with self.assertRaisesRegex(frappe.ValidationError, words):
				self.approve()
		self.assertEqual(frappe.db.count(PROPOSAL, {"sourcing_candidate": self.candidate.name}), 0)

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
		self.assertEqual((draft.child_sku(self.candidate, rows["21"]), draft.child_sku(self.candidate, rows["22"]), rows["21"].offer), (skus["21"], skus["22"], None))
		self.assertEqual(frappe.db.get_value("Sourcing Candidate", self.candidate.name, "status"), "Approved")
		self.assertFalse(frappe.db.exists(PROPOSAL, {"kind": "list_product", "sourcing_candidate": self.candidate.name}))

	def test_a_mixed_approval_lists_matched_and_publishes_new(self):
		skus = self.drafted_gap()
		frappe.db.set_value("Sourcing Candidate Variant", {"parent": self.candidate.name, "variant_id": "21"}, "new_listing", 0)
		with patch(f"{LISTINGS}.preview_asin_creation", return_value={"ready": True, "blockers": []}):
			result = self.approve()
		kinds = {frappe.db.get_value(PROPOSAL, name, "variant_id"): frappe.db.get_value(PROPOSAL, name, "kind") for name in result["proposals"]}
		self.assertEqual(kinds, {"21": "list_product", "22": "publish_listing"})
		rows = {row.variant_id: row for row in frappe.get_doc("Sourcing Candidate", self.candidate.name).variants}
		self.assertTrue(rows["21"].offer)
		self.assertFalse(rows["22"].offer)
		self.assertEqual(frappe.db.get_value("Sourcing Candidate", self.candidate.name, "status"), "Approved")
		self.assertTrue(frappe.db.exists("Amazon Product Listing", skus["22"]))

	def test_a_mixed_approval_waits_for_the_draft(self):
		frappe.db.set_value("Sourcing Candidate", self.candidate.name, "new_listing", 1)
		frappe.db.set_value("Sourcing Candidate Variant", {"parent": self.candidate.name, "variant_id": "22"}, "new_listing", 1)
		self.assertRaisesRegex(frappe.ValidationError, "not been drafted", self.approve)

	def test_no_approval_while_the_new_listing_is_being_drafted(self):
		frappe.db.set_value("Sourcing Candidate", self.candidate.name, {"new_listing": 1, "listing_status": "Drafting"})
		frappe.db.set_value("Sourcing Candidate Variant", {"parent": self.candidate.name, "variant_id": "22"}, "new_listing", 1)
		self.assertRaisesRegex(frappe.ValidationError, "still being drafted", self.approve, keep=["21"])

	def test_approving_only_matched_variants_needs_no_draft(self):
		frappe.db.set_value("Sourcing Candidate", self.candidate.name, "new_listing", 1)
		frappe.db.set_value("Sourcing Candidate Variant", {"parent": self.candidate.name, "variant_id": "22"}, "new_listing", 1)
		result = self.approve(keep=["21"])
		self.assertEqual(frappe.db.get_value(PROPOSAL, result["proposals"][0], "kind"), "list_product")

	def test_a_kept_variant_without_a_draft_is_refused(self):
		skus = self.drafted_gap()
		frappe.delete_doc("Amazon Product Listing", skus["22"], ignore_permissions=True)
		with self.assertRaisesRegex(frappe.ValidationError, "Variant 22 has no listing draft"):
			self.approve()

	def test_rejecting_a_new_listing_deletes_its_drafts_and_keeps_its_items(self):
		skus = self.drafted_gap()
		approve.reject(self.candidate.name, "Not for this store")
		self.assertFalse(any(frappe.db.exists("Amazon Product Listing", sku) for sku in skus.values()))
		rows = frappe.get_doc("Sourcing Candidate", self.candidate.name).variants
		self.assertEqual({row.variant_id: draft.child_sku(self.candidate, row) for row in rows}, skus)
		self.assertTrue(all(frappe.db.exists("Item", row.item) for row in rows))

	def test_family_approval_is_refused(self):
		skus = self.drafted_gap()
		parent = draft.parent_sku(self.candidate)
		listings.draft_listing(parent, title="Ball", quantity=0, connection=STORE, ignore_permissions=True)
		frappe.db.set_value("Amazon Product Listing", parent, {"is_variation_parent": 1, "variation_theme": "COLOR"})
		for sku in skus.values():
			frappe.db.set_value("Amazon Product Listing", sku, {"parent_listing": parent, "variation_theme": "COLOR"})
		for keep in (["21", "22"], ["22"]):
			self.assertRaisesRegex(frappe.ValidationError, "^variation families are not supported by the connector yet$", self.approve, keep=keep)
		self.assertEqual(frappe.db.get_value("Sourcing Candidate", self.candidate.name, "status"), "Shown")
		self.assertEqual(frappe.db.count(PROPOSAL, {"sourcing_candidate": self.candidate.name}), 0)
		approve.reject(self.candidate.name, "Not for this store")
		self.assertFalse(any(frappe.db.exists("Amazon Product Listing", sku) for sku in [parent, *skus.values()]))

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
		self.assertRaises(frappe.PermissionError, approve.reject, self.candidate.name, "no")

	def test_approval_needs_both_ticks(self):
		self.assertRaises(frappe.ValidationError, self.approve, no_approval_needed=0)
		self.assertEqual(frappe.db.get_value("Sourcing Candidate", self.candidate.name, "status"), "Shown")

	def test_price_change_below_sva_is_refused(self):
		self.assertRaisesRegex(frappe.ValidationError, "^₹399 is below the retailer's price ₹519.20$", self.approve, prices={"21": 399})
		self.assertEqual(frappe.db.get_value("Sourcing Candidate", self.candidate.name, "status"), "Shown")
		self.approve(prices={"21": 519.2})
		rows = {row.variant_id: row for row in frappe.get_doc("Sourcing Candidate", self.candidate.name).variants}
		self.assertEqual((rows["21"].asp, frappe.parse_json(rows["21"].offer)["price"]), (519.2, 519.2))

	def test_an_unpriced_variant_is_refused(self):
		for field in ("sva", "asp"):
			frappe.db.set_value("Sourcing Candidate Variant", {"parent": self.candidate.name, "variant_id": "22"}, field, 0)
			self.assertRaisesRegex(frappe.ValidationError, "^Variant 22 is not priced.$", self.approve)
			self.assertRaisesRegex(frappe.ValidationError, "^Variant 22 is not priced.$", self.approve, prices={"22": 600})
			frappe.db.set_value("Sourcing Candidate Variant", {"parent": self.candidate.name, "variant_id": "22"}, {"sva": 519.2, "asp": 649})
		self.assertEqual(frappe.db.get_value("Sourcing Candidate", self.candidate.name, "status"), "Shown")

	def test_a_variant_without_an_item_is_refused(self):
		frappe.db.set_value("Sourcing Candidate Variant", {"parent": self.candidate.name, "variant_id": "22"}, "item", None)
		self.assertRaisesRegex(frappe.ValidationError, "Variant 22 has no Item", self.approve)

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
		for price_ in (0, -5):
			self.assertRaisesRegex(frappe.ValidationError, "^A price must be above ₹0.$", self.approve, prices={"21": price_})
		self.assertRaises(frappe.ValidationError, self.approve, keep=["21"], prices={"99": 600})

	def test_a_changed_price_at_the_cap_is_refused(self):
		self.assertRaisesRegex(frappe.ValidationError, "^₹1,000 is above the ₹1,000 cap$", self.approve, prices={"21": 1000})

	def test_a_changed_price_above_the_buy_box_is_not_refused(self):
		self.approve(prices={"21": 950})
		self.assertEqual(frappe.db.get_value("Sourcing Candidate", self.candidate.name, "status"), "Approved")
		row = next(r for r in frappe.get_doc("Sourcing Candidate", self.candidate.name).variants if r.variant_id == "21")
		self.assertEqual((row.asp, row.buy_box_gap), (950, 257))
		self.assertEqual(price.buy_box_message(row), "ASP ₹950 is ₹257 above the Buy Box ₹693")

	def test_without_a_stock_reading_the_offer_lists_zero(self):
		from sales_engine.tests.sourcing_fixtures import set_single

		set_single("Sourcing Gates", {"require_stock": 0})
		no_stock = {"id": "2001", "variants": [{"id": "21", "stock": None}, {"id": "22", "stock": None}]}
		with patch("alaiy_os_commerce.catalogue_api.detail", return_value=no_stock):
			self.approve(keep=["21"])
		row = next(r for r in frappe.get_doc("Sourcing Candidate", self.candidate.name).variants if r.variant_id == "21")
		self.assertEqual((frappe.parse_json(row.offer)["quantity"], row.listed_qty), (0, 0))

