from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase

from sales_engine.proposals import apply, create, queue
from sales_engine.sourcing import page
from sales_engine.tests.sourcing_fixtures import CATEGORY, CUSTOMER, STORE, no_commit, set_single, set_up_store
from sales_engine.tests.test_proposal_apply import OFFER
from sales_engine.tests.test_proposal_checks import PROPOSAL
from sales_engine.tests.test_sourcing_approve import shown
from sales_engine.tests.test_sourcing_page import show_fields
from sales_engine.tests.test_sourcing_records import make_user

LISTINGS = "alaiy_os_connector_amazon_sp_api.spapi.listings"
OTHER_CUSTOMER = "_Test Queue Other Retailer"
OTHER_RETAILER = "_test_queue_other@example.com"
APPLY_USER = "_test_proposal_apply@example.com"


def keys(value):
	if isinstance(value, dict):
		return set(value) | {k for v in value.values() for k in keys(v)}
	if isinstance(value, list):
		return {k for v in value for k in keys(v)}
	return set()


class TestProposalQueue(IntegrationTestCase):
	def setUp(self):
		frappe.db.savepoint("before_test")
		self.no_commit = no_commit()
		self.no_commit.start()
		set_up_store()
		set_single("Sourcing Gates", {"ng_order_operations_limit": 1000})
		self.candidate = shown()
		red, green = self.candidate.variants
		self.sku = frappe.get_doc("Supplier Product", red.supplier_product).make_item()
		frappe.db.set_value("Sourcing Candidate Variant", red.name, {"item": self.sku, "kept": 1})
		self.unlisted = frappe.get_doc("Supplier Product", green.supplier_product).make_item()
		if not frappe.db.exists("Customer", OTHER_CUSTOMER):
			frappe.get_doc({"doctype": "Customer", "customer_name": OTHER_CUSTOMER, "customer_type": "Company"}).insert(ignore_permissions=True)
		if not frappe.db.exists("User", OTHER_RETAILER):
			frappe.get_doc({"doctype": "User", "email": OTHER_RETAILER, "first_name": "Other", "send_welcome_email": 0, "roles": [{"role": "Retailer"}]}).insert(ignore_permissions=True)
		self.retailer = make_user("Retailer")
		self.admin = make_user("Admin")
		for user, customer in ((self.retailer, CUSTOMER), (OTHER_RETAILER, OTHER_CUSTOMER)):
			if not frappe.db.exists("User Permission", {"user": user, "allow": "Customer", "for_value": customer}):
				frappe.get_doc({"doctype": "User Permission", "user": user, "allow": "Customer", "for_value": customer}).insert(ignore_permissions=True)
			frappe.clear_cache(user=user)
		self.patches = [
			patch("sales_engine.sourcing.price.amazon_fee", return_value=88.0),
			patch("alaiy_os_connector_amazon_sp_api.spapi.pricing.competitive_summary", return_value={}),
			patch(f"{LISTINGS}.create_listing", side_effect=AssertionError("sent")),
			patch(f"{LISTINGS}.update_listing", side_effect=AssertionError("sent")),
			patch(f"{LISTINGS}.create_asin", side_effect=AssertionError("sent")),
			patch(f"{LISTINGS}.preview_asin_creation", return_value={"ready": True, "blockers": [], "attributes": {}}),
			patch("sales_engine.sourcing.nayaglobal.requests.request", side_effect=AssertionError("sent")),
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
		frappe.clear_cache(user=OTHER_RETAILER)
		frappe.clear_document_cache("Sales Engine Settings", "Sales Engine Settings")
		frappe.clear_document_cache("Sourcing Gates", "Sourcing Gates")

	def make(self, kind, payload=None, customer=CUSTOMER, status=None, **kw):
		proposal = create.create(kind, customer, "chat", payload or {}, "because", sku=kw.pop("sku", self.sku), **kw)
		if status:
			frappe.db.set_value(PROPOSAL, proposal.name, "status", status)
		return proposal.name

	def listing(self, sku, **values):
		frappe.get_doc({"doctype": "Amazon Product Listing", "name": sku, "sku": sku, "connection": STORE, **values}).db_insert()

	def test_operations_sees_only_its_customers_operations_kinds(self):
		pause = self.make("pause")
		price = self.make("price_change", {"price": 599})
		publish = self.make("publish_listing", {"fields": {}}, sku=self.unlisted)
		other = self.make("pause", customer=OTHER_CUSTOMER)
		price_rejected = self.make("price_change", {"price": 599}, status="Rejected")
		other_rejected = self.make("pause", customer=OTHER_CUSTOMER, status="Rejected")
		failed = self.make("pause", status="Failed")

		frappe.set_user(self.retailer)
		mine = {c["name"]: c for c in queue.changes()}
		self.assertIn(pause, mine)
		self.assertIn(publish, mine)
		self.assertNotIn(price, mine)
		self.assertNotIn(other, mine)
		self.assertEqual(mine[pause]["title"], frappe.db.get_value("Item", self.sku, "item_name"))
		self.assertEqual(mine[publish]["draft_url"], f"/channels/amazon/drafts/{self.unlisted}")
		self.assertIsNone(mine[pause]["draft_url"])

		recent = {r["name"]: r for r in queue.recent()}
		self.assertIn(price_rejected, recent)
		self.assertNotIn(other_rejected, recent)
		self.assertFalse(recent[price_rejected]["can_reapprove"])
		self.assertTrue(recent[failed]["can_reapprove"])

	def test_system_manager_decides_admin_and_operations_kinds(self):
		pause = self.make("pause")
		price = self.make("price_change", {"price": 599})
		frappe.set_user(make_user("System Manager"))
		names = [c["name"] for c in queue.changes()]
		self.assertIn(pause, names)
		self.assertIn(price, names)

	def test_applied_proposals_read_from_what_was_saved_at_apply(self):
		if not frappe.db.exists("User", APPLY_USER):
			frappe.get_doc({"doctype": "User", "email": APPLY_USER, "first_name": "Apply", "send_welcome_email": 0}).insert(ignore_permissions=True)
		set_single("Sales Engine Settings", {"apply_user": APPLY_USER, "live_writes": 0})
		self.listing(self.sku, asin="B0RED", price=609, quantity=30)
		self.listing(self.unlisted)
		frappe.get_doc({"doctype": "Amazon Listing Image", "name": f"{self.unlisted}-main", "parent": self.unlisted, "parenttype": "Amazon Product Listing", "parentfield": "images", "image_url": "/files/main.png", "is_main": 1}).db_insert()
		price = self.make("price_change", {"price": 649}, status="Approved", decided_by=self.admin)
		publish = self.make("publish_listing", {"fields": {}}, sku=self.unlisted, status="Approved", decided_by=self.retailer)
		apply.run(price)
		apply.run(publish)
		frappe.db.set_value("Amazon Product Listing", self.sku, "price", 649)
		frappe.db.set_value("Amazon Product Listing", self.unlisted, "asin", "B0NEW")

		recent = {r["name"]: r for r in queue.recent()}
		self.assertEqual((recent[price]["status"], recent[price]["words"]), ("Applied", "Price ₹609 → ₹649"))
		self.assertEqual((recent[publish]["status"], recent[publish]["words"]), ("Applied", f"Create a new ASIN for {self.unlisted}"))
		self.assertEqual(queue.words(frappe._dict(kind="price_change", sku=self.sku, payload='{"price": 599}')), "Price ₹649 → ₹599")

	def test_a_malformed_payload_still_reads(self):
		self.assertEqual(queue.words(frappe._dict(kind="place_ng_order", sku=None, payload="{}")), "NayaGlobal order: None × variant None")
		self.assertEqual(queue.money(1234567), "₹12,34,567")

	def test_admin_sees_admin_kinds(self):
		pause = self.make("pause")
		price = self.make("price_change", {"price": 599})
		other_rejected = self.make("pause", customer=OTHER_CUSTOMER, status="Rejected")
		failed_pause = self.make("pause", status="Failed")

		frappe.set_user(self.admin)
		changes = {c["name"]: c for c in queue.changes()}
		self.assertIn(price, changes)
		self.assertNotIn(pause, changes)
		self.assertTrue(changes[price]["price_editable"])
		recent = {r["name"]: r for r in queue.recent()}
		self.assertIn(other_rejected, recent)
		self.assertFalse(recent[failed_pause]["can_reapprove"])

	def test_operations_gets_no_net_margin_anywhere(self):
		listed = self.make("list_product", OFFER)
		checks = frappe.parse_json(frappe.db.get_value(PROPOSAL, listed, "checks_at_creation"))
		checks.append({"check": "Net margin", "result": "pass", "reason": "net margin gate passes", "net_margin": 12.5})
		frappe.db.set_value(PROPOSAL, listed, "checks_at_creation", frappe.as_json(checks))
		applied = self.make("pause", status="Applied")
		result = {"function": "f", "args": {"net_margin_pct": 3}, "returned": {"rows": [{"net_margin": 1, "ok": 1}]}}
		frappe.db.set_value(PROPOSAL, applied, "result", frappe.as_json(result))
		show_fields("variant_money")

		frappe.set_user(self.retailer)
		seen = {"changes": queue.changes(), "recent": queue.recent(), "cards": page.cards()}
		self.assertIn(listed, [c["name"] for c in seen["changes"]])
		self.assertIn(applied, [r["name"] for r in seen["recent"]])
		self.assertTrue(seen["cards"])
		self.assertFalse([k for k in keys(seen) if "net_margin" in k])

		frappe.set_user(self.admin)
		self.assertIn("net_margin_pct", keys(queue.recent()))

	def test_words_for_each_kind(self):
		self.listing(self.sku, asin="B0RED", price=609, quantity=30)

		def words(kind, payload, sku=self.sku):
			return queue.words(frappe._dict(kind=kind, sku=sku, payload=frappe.as_json(payload), sourcing_candidate=self.candidate.name))

		c = self.candidate.name
		self.assertEqual(words("price_change", {"price": 449}), "Price ₹609 → ₹449")
		self.assertEqual(words("pause", {}), "Pause B0RED (quantity 30 → 0)")
		self.assertEqual(words("pause", {"quantity_before": 12}), "Pause B0RED (quantity 12 → 0)")
		self.assertEqual(words("resume", {}), "Resume B0RED")
		self.assertEqual(words("place_ng_order", {"quantity": 3, "variant_id": "21"}), "NayaGlobal order: 3 × variant 21")
		self.assertEqual(words("restock_po", {"quantity": 10, "variant_id": "21"}), "NayaGlobal restock: 10 × variant 21")
		self.assertEqual(words("list_product", OFFER), f"List {self.sku} on B0RED at ₹649, quantity 30")
		self.assertEqual(words("list_product", {"new_asin": 1}, sku=None), f"Draft a new Amazon listing for {c}")
		self.assertEqual(words("publish_listing", {"fields": {"item_name": "Cat ball"}}), "Update B0RED: item_name")
		self.assertEqual(words("publish_listing", {"fields": {}}, sku=self.unlisted), f"Create a new ASIN for {self.unlisted}")
		self.assertEqual(words("add_variants", {"variant_ids": ["21", "22"]}, sku=None), f"Add variants 21, 22 of {c}")

	def test_recent_is_capped_at_50(self):
		for _ in range(51):
			self.make("pause", status="Rejected")
		self.assertEqual(len(queue.recent()), 50)

	def test_cards_only_for_a_retailer_of_the_store_with_hs_code_and_gst_rate(self):
		gates = frappe.get_single("Sourcing Gates")
		gates.gst_rates = []
		gates.append("gst_rates", {"category": CATEGORY, "rate": 18, "hs_code": "9503"})
		gates.save(ignore_permissions=True)
		frappe.db.set_value("Sourcing Candidate", self.candidate.name, "category", CATEGORY)

		frappe.set_user(self.retailer)
		card = next(c for c in page.cards() if c["name"] == self.candidate.name)
		self.assertEqual((card["hs_code"], card["gst_rate"]), ("9503", 18))
		frappe.set_user(OTHER_RETAILER)
		self.assertRaises(frappe.PermissionError, page.cards)
