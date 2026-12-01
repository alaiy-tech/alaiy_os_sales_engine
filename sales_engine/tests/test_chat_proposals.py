import asyncio
from unittest.mock import patch

import frappe
import requests
from frappe.tests import IntegrationTestCase

from sales_engine import api, merchant, pipeline
from sales_engine.merchant.amazon_backend import AmazonMerchantBackend
from sales_engine.sourcing.common import NotSet
from sales_engine.tests.sourcing_fixtures import CUSTOMER, STORE, no_commit, set_single, set_up_store
from sales_engine.tests.test_proposal_checks import PROPOSAL
from sales_engine.tests.test_sourcing_approve import shown
from sales_engine.tests.test_sourcing_records import make_user
from sales_engine.vendor.merchant_agent import (
	ChangeKind,
	ChangeNotApplicable,
	ChangeStatus,
	GuardrailViolation,
	InventoryActionItem,
	MerchantSessionState,
	PriceUpdateItem,
	PromotionDraft,
)

LISTINGS = "alaiy_os_connector_amazon_sp_api.spapi.listings"
PAUSED = "_T-CHAT-PAUSE"
RESUMED = "_T-CHAT-RESUME"
FAMILY = "_T-CHAT-FAMILY"
STRANGER = "_test_chat_stranger@example.com"


def row(sku, price=609.0, stock=30, status="active", family=None):
	return {"listing_id": sku, "title": sku, "status": status, "price": price, "currency": "INR", "stock": stock, "family": family}


class TestChatProposals(IntegrationTestCase):
	def setUp(self):
		frappe.db.savepoint("before_test")
		self.no_commit = no_commit()
		self.no_commit.start()
		set_up_store()
		set_single("Sourcing Gates", {"ng_order_operations_limit": 1000})
		if not frappe.db.exists("Amazon Connection", STORE):
			frappe.get_doc({"doctype": "Amazon Connection", "name": STORE, "connection_id": STORE, "primary_marketplace": "A21TJRUUN4KGV"}).db_insert()
		frappe.db.set_value("Amazon Connection", STORE, "primary_marketplace", "A21TJRUUN4KGV")
		candidate = shown()
		red, green = candidate.variants
		self.red, self.green = red.item, green.item
		frappe.db.set_value("Sourcing Candidate Variant", red.name, {"item": self.red, "kept": 1})
		frappe.db.set_value("Sourcing Candidate Variant", green.name, {"item": self.green, "kept": 1})
		self.rows = {sku: row(sku) for sku in (self.red, self.green, PAUSED, RESUMED)}
		self.rows[RESUMED]["status"] = "paused"
		self.admin = make_user("Admin")
		self.retailer = make_user("Retailer")
		if not frappe.db.exists("User Permission", {"user": self.retailer, "allow": "Customer", "for_value": CUSTOMER}):
			frappe.get_doc({"doctype": "User Permission", "user": self.retailer, "allow": "Customer", "for_value": CUSTOMER}).insert(ignore_permissions=True)
		frappe.clear_cache(user=self.retailer)
		self.patches = [
			patch.object(AmazonMerchantBackend, "_listings", lambda backend: self.rows),
			patch("alaiy_os_commerce.catalogue_api.cost_estimate", return_value={"unit": {"total": 230.0}}),
			patch(f"{LISTINGS}.create_listing", side_effect=AssertionError("sent")),
			patch(f"{LISTINGS}.update_listing", side_effect=AssertionError("sent")),
			patch(f"{LISTINGS}.create_asin", side_effect=AssertionError("sent")),
			patch("alaiy_os_commerce.catalogue_api.Client.call", side_effect=AssertionError("sent")),
			patch("frappe.enqueue"),
		]
		for p in self.patches:
			p.start()

	def tearDown(self):
		for p in self.patches:
			p.stop()
		frappe.set_user("Administrator")
		self.no_commit.stop()
		frappe.db.rollback(save_point="before_test")
		frappe.clear_cache(user=self.retailer)
		frappe.clear_document_cache("Sales Engine Settings", "Sales Engine Settings")
		frappe.clear_document_cache("Supplier Catalogue API Settings", "Supplier Catalogue API Settings")
		frappe.clear_document_cache("Sourcing Gates", "Sourcing Gates")

	def backend(self):
		return AmazonMerchantBackend(merchant.build_config().model_copy(update={"max_price_delta_pct": 20.0, "max_restock_quantity": 500, "max_items_per_change": 25}))

	def proposals(self, change_id):
		return frappe.get_all(PROPOSAL, {"change_id": change_id}, ["name", "kind", "sku", "status", "decider_role", "created_by_kind", "chat_session", "why", "payload", "customer", "decided_by", "reject_reason"], order_by="creation asc")

	def stage_inventory(self, items, session_id="chat-one"):
		return asyncio.run(self.backend().stage_inventory_action(merchant.session_context(session_id), [InventoryActionItem(**i) for i in items], "Stock is low"))

	def test_stage_price_update_creates_open_admin_proposals_sharing_a_change_id(self):
		session = merchant.session_context("chat-one")
		change = asyncio.run(self.backend().stage_price_update(session, [PriceUpdateItem(listing_id=self.red, new_price=649), PriceUpdateItem(listing_id=self.green, new_price=639)], "Buy Box moved up"))
		self.assertTrue(change.change_id.startswith("chg-"))
		self.assertEqual((change.kind, change.status, change.created_by), (ChangeKind.PRICE_UPDATE, ChangeStatus.STAGED, "Administrator"))
		self.assertEqual([(i.target, i.field, i.before, i.after) for i in change.items], [(self.red, "price", 609.0, 649), (self.green, "price", 609.0, 639)])
		self.assertEqual(change.summary, "Price ₹609 → ₹649; Price ₹609 → ₹639")
		rows = self.proposals(change.change_id)
		self.assertEqual([r.sku for r in rows], [self.red, self.green])
		for r, price in zip(rows, (649, 639)):
			self.assertEqual((r.kind, r.status, r.decider_role, r.created_by_kind, r.chat_session, r.why, r.customer), ("price_change", "Open", "Admin", "chat", "chat-one", "Buy Box moved up", CUSTOMER))
			self.assertEqual(frappe.parse_json(r.payload), {"price": price, "price_before": 609.0})

	def test_pause_activate_restock_map_to_kinds(self):
		change = self.stage_inventory([
			{"listing_id": PAUSED, "action": "pause"},
			{"listing_id": RESUMED, "action": "activate"},
			{"listing_id": self.red, "action": "restock", "quantity": 10},
		])
		self.assertEqual(change.kind, ChangeKind.INVENTORY_ACTION)
		rows = self.proposals(change.change_id)
		self.assertEqual([(r.sku, r.kind) for r in rows], [(PAUSED, "pause"), (RESUMED, "resume"), (self.red, "restock_po")])
		self.assertEqual([frappe.parse_json(r.payload) for r in rows[:2]], [{}, {}])
		self.assertEqual(frappe.parse_json(rows[2].payload), {"product_id": "2001", "variant_id": "21", "quantity": 10, "shipping_mode": "CIF (Air)", "cost": 2300.0})

	def test_a_refused_item_leaves_no_proposals(self):
		self.assertRaisesRegex(ChangeNotApplicable, "no NayaGlobal variant", self.stage_inventory, [
			{"listing_id": PAUSED, "action": "pause"},
			{"listing_id": RESUMED, "action": "restock", "quantity": 10},
		])
		self.assertFalse(frappe.db.exists(PROPOSAL, {"sku": PAUSED}))

	def test_a_timeout_on_a_later_item_leaves_no_proposals(self):
		with patch("alaiy_os_commerce.catalogue_api.cost_estimate", side_effect=[{"unit": {"total": 230.0}}, requests.Timeout("slow")]):
			self.assertRaises(requests.Timeout, self.stage_inventory, [
				{"listing_id": self.red, "action": "restock", "quantity": 10},
				{"listing_id": self.green, "action": "restock", "quantity": 10},
			])
		self.assertFalse(frappe.db.exists(PROPOSAL, {"chat_session": "chat-one"}))

	def test_an_unset_store_connection_is_named(self):
		with patch("sales_engine.merchant.amazon_backend.retailer", side_effect=NotSet("not set: store_connection")):
			self.assertRaisesRegex(ChangeNotApplicable, "not set: store_connection", self.stage_inventory, [{"listing_id": PAUSED, "action": "pause"}])

	def test_a_family_expands_to_its_variants(self):
		self.rows[PAUSED]["family"] = FAMILY
		self.rows[RESUMED]["family"] = FAMILY
		change = self.stage_inventory([{"listing_id": FAMILY, "action": "pause"}])
		self.assertEqual([(r.sku, r.kind) for r in self.proposals(change.change_id)], [(PAUSED, "pause"), (RESUMED, "pause")])

	def test_guardrail_still_refuses_a_large_price_move(self):
		session = merchant.session_context("chat-one")
		with self.assertRaises(GuardrailViolation) as refused:
			asyncio.run(self.backend().stage_price_update(session, [PriceUpdateItem(listing_id=self.red, new_price=649), PriceUpdateItem(listing_id=self.green, new_price=900)]))
		self.assertIn("exceeds the 20% per-change limit", str(refused.exception))
		self.assertFalse(frappe.db.exists(PROPOSAL, {"chat_session": "chat-one"}))

	def listing(self, sku, asin):
		frappe.get_doc({"doctype": "Amazon Product Listing", "name": sku, "sku": sku, "connection": STORE, "asin": asin}).db_insert()

	def test_unit_cost_of_a_sourced_item_is_its_nayaglobal_india_price(self):
		frappe.db.delete("Item Price", {"item_code": ("in", [self.red, self.green]), "price_list": "NayaGlobal India"})
		frappe.db.set_value("Item", self.red, {"supplier_cost": 2.5, "supplier_cost_currency": "USD", "valuation_rate": 407.8})
		frappe.get_doc({"doctype": "Item Price", "item_code": self.red, "price_list": "NayaGlobal India", "price_list_rate": 721.68}).insert(ignore_permissions=True)
		frappe.get_doc({"doctype": "Amazon Product Listing", "name": "_T-CHAT-COST", "sku": "_T-CHAT-COST", "connection": STORE, "product": self.red}).db_insert()
		frappe.get_doc({"doctype": "Amazon Product Listing", "name": "_T-CHAT-UNPRICED", "sku": "_T-CHAT-UNPRICED", "connection": STORE, "product": self.green}).db_insert()
		frappe.get_doc({"doctype": "Amazon Product Listing", "name": "_T-CHAT-ELSEWHERE", "sku": "_T-CHAT-ELSEWHERE", "connection": "_T-OTHER-STORE", "product": self.red}).db_insert()
		costs = self.backend()._unit_costs(["_T-CHAT-COST", "_T-CHAT-UNPRICED", "_T-CHAT-ELSEWHERE", PAUSED])
		self.assertEqual(costs, {"_T-CHAT-COST": 721.68, "_T-CHAT-UNPRICED": None, "_T-CHAT-ELSEWHERE": None, PAUSED: None})

		rows = self.patches[0].temp_original(self.backend())
		self.assertEqual(rows["_T-CHAT-COST"]["unit_cost"], 721.68)
		self.assertEqual((rows["_T-CHAT-UNPRICED"]["unit_cost"], rows["_T-CHAT-UNPRICED"]["attributes"]["unit_cost"]), (None, "no NayaGlobal India price"))

	def test_unit_cost_of_a_sellers_own_item_is_its_valuation_rate(self):
		own = frappe.get_doc({"doctype": "Item", "item_code": "_T-CHAT-OWN-ITEM", "item_name": "Own", "item_group": "All Item Groups", "stock_uom": "Nos", "valuation_rate": 150}).insert(ignore_permissions=True)
		frappe.get_doc({"doctype": "Amazon Product Listing", "name": "_T-CHAT-OWN", "sku": "_T-CHAT-OWN", "connection": STORE, "product": own.name}).db_insert()
		self.assertEqual(self.backend()._unit_costs(["_T-CHAT-OWN"]), {"_T-CHAT-OWN": 150})

	def test_a_listing_edit_may_change_only_content_fields(self):
		self.listing(PAUSED, "B0PAUSE")
		session = merchant.session_context("chat-one")
		for field in ("quantity", "condition", "item_name"):
			self.assertRaisesRegex(ChangeNotApplicable, f"not {field}$", asyncio.run, self.backend().stage_listing_update(session, PAUSED, {"title": "Rolling cat ball", field: "x"}))
		self.assertFalse(frappe.db.exists(PROPOSAL, {"chat_session": "chat-one"}))
		fields = {"title": "Rolling cat ball", "description": "Rolls.", "bullet_points": "Rolls", "keywords": "cat ball", "images": "/files/a.png"}
		change = asyncio.run(self.backend().stage_listing_update(session, PAUSED, fields))
		self.assertEqual([(r.kind, frappe.parse_json(r.payload)) for r in self.proposals(change.change_id)], [("publish_listing", {"fields": fields})])

	def test_a_draft_with_no_asin_is_edited_on_its_draft_page(self):
		self.listing(PAUSED, None)
		session = merchant.session_context("chat-one")
		with self.assertRaises(ChangeNotApplicable) as refused:
			asyncio.run(self.backend().stage_listing_update(session, PAUSED, {"title": "Rolling cat ball"}))
		self.assertEqual(str(refused.exception), "This listing is a draft with no ASIN; edit it on its draft page.")
		self.assertFalse(frappe.db.exists(PROPOSAL, {"chat_session": "chat-one"}))

	def test_guardrail_refuses_protected_and_blocked_listing_fields(self):
		self.listing(PAUSED, "B0PAUSE")
		session = merchant.session_context("chat-one")
		for fields, refusal in (({"price": 500}, "cannot be changed through a listing update"), ({"tax_category": "GST 5"}, "is protected")):
			self.assertRaisesRegex(GuardrailViolation, refusal, asyncio.run, self.backend().stage_listing_update(session, PAUSED, fields))
		self.assertFalse(frappe.db.exists(PROPOSAL, {"chat_session": "chat-one"}))

	def test_guardrail_refuses_a_restock_above_the_limit(self):
		self.assertRaisesRegex(GuardrailViolation, "exceeds the 500-unit per-change limit", self.stage_inventory, [{"listing_id": self.red, "action": "restock", "quantity": 501}])
		self.assertFalse(frappe.db.exists(PROPOSAL, {"chat_session": "chat-one"}))

	def test_promotion_is_refused(self):
		promotion = PromotionDraft(name="Diwali", listing_ids=[self.red], discount_pct=10, starts="2026-12-01", ends="2026-12-07")
		self.assertRaises(ChangeNotApplicable, asyncio.run, self.backend().stage_promotion(merchant.session_context("chat-one"), promotion))

	def test_operations_approving_a_mixed_change_approves_only_its_part(self):
		change = self.stage_inventory([
			{"listing_id": PAUSED, "action": "pause"},
			{"listing_id": self.red, "action": "restock", "quantity": 10},
		])
		frappe.set_user(self.retailer)
		approved = asyncio.run(self.backend().apply_change(merchant.session_context("chat-one"), change.change_id))
		self.assertEqual(approved.status, ChangeStatus.STAGED)
		self.assertIn(f"waiting for Admin: {self.red}", approved.guardrail_notes)
		rows = {r.kind: r for r in self.proposals(change.change_id)}
		self.assertEqual((rows["pause"].status, rows["pause"].decided_by), ("Approved", self.retailer))
		self.assertEqual(rows["restock_po"].status, "Open")

		frappe.set_user(self.admin)
		approved = asyncio.run(self.backend().apply_change(merchant.session_context("chat-one"), change.change_id))
		self.assertEqual(approved.status, ChangeStatus.APPROVED)
		frappe.db.set_value(PROPOSAL, rows["pause"].name, "status", "Applied")
		frappe.db.set_value(PROPOSAL, rows["restock_po"].name, "status", "Failed")
		self.assertEqual(asyncio.run(self.backend().all_changes())[0].status, ChangeStatus.FAILED)

	def test_operations_alone_cannot_approve_an_admin_change(self):
		change = self.stage_inventory([{"listing_id": self.red, "action": "restock", "quantity": 10}])
		frappe.set_user(self.retailer)
		self.assertRaisesRegex(ChangeNotApplicable, f"waiting for Admin: {self.red}", asyncio.run, self.backend().apply_change(merchant.session_context("chat-one"), change.change_id))

	def test_discard_rejects_with_the_chat_reason(self):
		change = self.stage_inventory([{"listing_id": PAUSED, "action": "pause"}, {"listing_id": RESUMED, "action": "activate"}])
		discarded = asyncio.run(self.backend().discard_change(merchant.session_context("chat-one"), change.change_id))
		self.assertEqual(discarded.status, ChangeStatus.DISCARDED)
		self.assertEqual({(r.status, r.reject_reason) for r in self.proposals(change.change_id)}, {("Rejected", "Discarded in chat")})
		self.assertEqual(asyncio.run(self.backend().get_pending_changes(merchant.session_context("chat-one"))), [])

	def test_a_partial_discard_says_what_waits(self):
		change = self.stage_inventory([{"listing_id": PAUSED, "action": "pause"}, {"listing_id": self.red, "action": "restock", "quantity": 10}])
		frappe.set_user(self.retailer)
		state = MerchantSessionState()
		executor = merchant.build_executor(merchant.session_context("chat-one"), state)
		asyncio.run(executor.execute("get_pending_changes", {}))
		outcome = asyncio.run(executor.execute("discard_change", {"change_id": change.change_id}))
		self.assertEqual(outcome.result_text, f"Discarded {change.change_id}. Not discarded: {self.red} waits for Admin.")
		rows = {r.kind: r for r in self.proposals(change.change_id)}
		self.assertEqual((rows["pause"].status, rows["pause"].reject_reason, rows["restock_po"].status), ("Rejected", "Discarded in chat", "Open"))

	def test_changes_lists_only_this_session(self):
		mine = self.stage_inventory([{"listing_id": PAUSED, "action": "pause"}], "chat-one")
		self.stage_inventory([{"listing_id": RESUMED, "action": "activate"}], "chat-two")
		with patch.object(AmazonMerchantBackend, "_listings", side_effect=AssertionError("read every listing")):
			listed = api.changes("chat-one")
			self.assertEqual(pipeline.snapshot()["stats"]["approval"], {"staged": 2, "approved": 0, "applied": 0, "failed": 0, "discarded": 0})
		self.assertEqual([c["change_id"] for c in listed], [mine.change_id])
		pause = self.proposals(mine.change_id)[0]
		self.assertEqual(listed[0]["proposals"], [{"name": pause.name, "kind": "pause", "sku": PAUSED, "status": "Open", "error": None}])
		self.assertEqual(listed[0]["status"], "staged")

	def test_confirmation_says_applying_now(self):
		change = self.stage_inventory([{"listing_id": PAUSED, "action": "pause"}, {"listing_id": self.red, "action": "restock", "quantity": 10}])
		frappe.set_user(self.retailer)
		state = MerchantSessionState()
		executor = merchant.build_executor(merchant.session_context("chat-one"), state)
		asyncio.run(executor.execute("get_pending_changes", {}))
		state.approved_change_ids.add(change.change_id)
		outcome = asyncio.run(executor.execute("apply_change", {"change_id": change.change_id}))
		self.assertFalse(outcome.refused, outcome.result_text)
		self.assertTrue(outcome.result_text.startswith(f"Approved {change.change_id} (inventory_action) as {self.retailer}; applying now."), outcome.result_text)
		self.assertIn(f"waiting for Admin: {self.red}", outcome.result_text)
		self.assertEqual(frappe.db.get_value(PROPOSAL, {"change_id": change.change_id, "kind": "pause"}, "status"), "Approved")

	def test_a_retailer_of_the_store_may_use_the_chat(self):
		frappe.set_user(self.retailer)
		api._guard()
		self.assertEqual(api.changes("chat-one"), [])

	def test_the_pipeline_is_for_staff_only(self):
		frappe.set_user(self.retailer)
		self.assertRaises(frappe.PermissionError, api.pipeline)
		frappe.set_user(self.admin)
		self.assertIn("stats", api.pipeline())

	def test_a_retailer_of_another_customer_may_not(self):
		if not frappe.db.exists("User", STRANGER):
			frappe.get_doc({"doctype": "User", "email": STRANGER, "first_name": "Stranger", "send_welcome_email": 0, "roles": [{"role": "Retailer"}]}).insert(ignore_permissions=True)
		frappe.set_user(STRANGER)
		self.assertRaises(frappe.PermissionError, api._guard)
		self.assertRaises(frappe.PermissionError, api.changes, "chat-one")
