from unittest.mock import patch

import frappe
from alaiy_os_commerce import catalogue_api
from frappe.tests import IntegrationTestCase

from sales_engine.proposals import apply, create, decide, sources
from sales_engine.sourcing.product import make_item
from sales_engine.tests.sourcing_fixtures import CUSTOMER, FakeBuyerApi, Reply, no_commit, patched_api, set_single, set_up_store
from sales_engine.tests.test_proposal_checks import PROPOSAL
from sales_engine.tests.test_sourcing_approve import BALL, shown
from sales_engine.tests.test_sourcing_records import make_user

LISTINGS = "alaiy_os_connector_amazon_sp_api.spapi.listings"
APPLY_USER = "_test_proposal_apply@example.com"
ORDER = "SO-NG-TEST"
ORDER_ITEM = "SOI-NG-TEST-1"
KEY = "ng_live_test"


class OrderApi(FakeBuyerApi):
	def __init__(self, products):
		super().__init__(products)
		self.orders = []
		self.replies = []

	def __call__(self, method, url, headers=None, json=None, timeout=None):
		if not url.endswith("/v1/orders"):
			return super().__call__(method, url, headers=headers, json=json, timeout=timeout)
		self.orders.append({"method": method, "headers": dict(headers), "body": json})
		if self.replies:
			return self.replies.pop(0)
		order = {"id": f"NG-ORD-{len(self.orders)}", "status": "WAITING_PO", "product_id": json["product_id"], "variant_id": json["variant_id"], "quantity": json["quantity"]}
		return Reply(201, {"success": True, "data": {"order": order, "pricing": {}, "replayed": False}, "request_id": "t"})


class TestProposalNgOrders(IntegrationTestCase):
	def setUp(self):
		frappe.db.savepoint("before_test")
		self.no_commit = no_commit()
		self.no_commit.start()
		set_up_store()
		set_single("Sourcing Gates", {"ng_order_operations_limit": 1000})
		candidate = shown()
		red = candidate.variants[0]
		self.sku = make_item(candidate, red)
		frappe.db.set_value("Sourcing Candidate Variant", red.name, {"item": self.sku, "kept": 1})
		if not frappe.db.exists("User", APPLY_USER):
			frappe.get_doc({"doctype": "User", "email": APPLY_USER, "first_name": "Apply", "send_welcome_email": 0}).insert(ignore_permissions=True)
		set_single("Sales Engine Settings", {"apply_user": APPLY_USER, "live_writes": 0})
		self.retailer = make_user("Retailer")
		self.admin = make_user("Admin")
		if not frappe.db.exists("User Permission", {"user": self.retailer, "allow": "Customer", "for_value": CUSTOMER}):
			frappe.get_doc({"doctype": "User Permission", "user": self.retailer, "allow": "Customer", "for_value": CUSTOMER}).insert(ignore_permissions=True)
		frappe.clear_cache(user=self.retailer)
		frappe.get_doc({"doctype": "Sales Order", "name": ORDER, "customer": CUSTOMER, "transaction_date": frappe.utils.today()}).db_insert()
		frappe.get_doc({"doctype": "Sales Order Item", "name": ORDER_ITEM, "parent": ORDER, "parenttype": "Sales Order", "parentfield": "items", "item_code": self.sku, "qty": 2}).db_insert()
		self.api = OrderApi([BALL])
		self.stack = patched_api(self.api)
		self.patches = [
			patch("alaiy_os_connector_amazon_sp_api.spapi.pricing.competitive_summary", return_value={}),
			patch(f"{LISTINGS}.create_listing", side_effect=AssertionError("sent")),
			patch(f"{LISTINGS}.update_listing", side_effect=AssertionError("sent")),
			patch(f"{LISTINGS}.create_asin", side_effect=AssertionError("sent")),
			patch("frappe.enqueue"),
		]
		for p in self.patches:
			p.start()

	def tearDown(self):
		for p in self.patches:
			p.stop()
		self.stack.close()
		frappe.set_user("Administrator")
		self.no_commit.stop()
		frappe.db.rollback(save_point="before_test")
		frappe.clear_cache(user=self.retailer)
		frappe.clear_document_cache("Sales Engine Settings", "Sales Engine Settings")
		frappe.clear_document_cache("Supplier Catalogue API Settings", "Supplier Catalogue API Settings")
		frappe.clear_document_cache("Sourcing Gates", "Sourcing Gates")

	def approve(self, name, user=None):
		frappe.set_user(user or self.admin)
		try:
			decide.decide(name, "approve")
		finally:
			frappe.set_user("Administrator")

	def live(self):
		set_single("Sales Engine Settings", {"live_writes": 1})
		conf = patch.dict(frappe.local.conf, {"sales_engine_allow_live_writes": 1})
		conf.start()
		self.addCleanup(conf.stop)

	def applied(self, name):
		apply.run(name)
		return frappe.get_doc(PROPOSAL, name)

	def ordered(self):
		name = sources.propose_ng_order(ORDER_ITEM).name
		self.approve(name)
		return self.applied(name)

	def key(self, name):
		return f"{frappe.local.site}:{name}"

	def body(self, quantity=2):
		return {"destination": {"country": "IN"}, "product_id": "2001", "variant_id": "21", "quantity": quantity, "shipping_mode": "CIF (Air)"}

	def test_order_body_is_exactly_the_five_fields(self):
		self.assertEqual(apply.order_body("2001", "21", 2, "CIF (Air)"), self.body())

		proposal = sources.propose_ng_order(ORDER_ITEM)
		self.assertEqual(frappe.parse_json(proposal.payload), {"product_id": "2001", "variant_id": "21", "quantity": 2, "shipping_mode": "CIF (Air)", "cost": 460.0})
		self.assertEqual(
			(proposal.kind, proposal.status, proposal.created_by_kind, proposal.customer, proposal.sales_order, proposal.sales_order_item, proposal.sku, proposal.decider_role),
			("place_ng_order", "Open", "orders", CUSTOMER, ORDER, ORDER_ITEM, self.sku, "Admin"),
		)

	def test_dry_run_hides_the_key_and_shows_the_idempotency_key(self):
		doc = self.ordered()
		self.assertEqual((doc.status, doc.dry_run, doc.error), ("Applied", 1, None))
		self.assertEqual(frappe.parse_json(doc.result), {"function": "POST /v1/orders", "headers": {"Idempotency-Key": self.key(ORDER_ITEM)}, "body": self.body()})
		self.assertNotIn(KEY, doc.as_json())
		self.assertNotIn("Authorization", doc.as_json())
		self.assertEqual(self.api.orders, [])
		self.assertFalse(frappe.db.get_value("Sales Order Item", ORDER_ITEM, "ng_order_id"))

	def test_live_order_saves_the_ng_order_id_on_the_order_item(self):
		self.live()
		doc = self.ordered()
		self.assertEqual((doc.status, doc.dry_run, doc.error), ("Applied", 0, None))
		self.assertEqual(self.api.orders, [{"method": "POST", "headers": {"Authorization": f"Bearer {KEY}", "Accept": "application/json", "Idempotency-Key": self.key(ORDER_ITEM)}, "body": self.body()}])
		self.assertEqual(frappe.db.get_value("Sales Order Item", ORDER_ITEM, "ng_order_id"), "NG-ORD-1")
		result = frappe.parse_json(doc.result)
		self.assertEqual((result["returned"]["id"], result["headers"]), ("NG-ORD-1", {"Idempotency-Key": self.key(ORDER_ITEM)}))
		self.assertNotIn(KEY, doc.as_json())

	def test_second_order_for_the_same_item_is_refused(self):
		self.live()
		self.ordered()
		doc = self.ordered()
		self.assertEqual(doc.status, "Failed")
		self.assertIn("NG-ORD-1", doc.error)
		self.assertTrue(frappe.parse_json(doc.checks_at_apply))
		self.assertFalse(doc.result)
		self.assertEqual(len(self.api.orders), 1)
		self.assertEqual(frappe.db.get_value("Sales Order Item", ORDER_ITEM, "ng_order_id"), "NG-ORD-1")

	def test_a_lasting_502_fails_and_reapproving_resends_the_same_key(self):
		self.live()
		self.api.replies += [Reply(502, {"success": False, "error": {"code": "UPSTREAM_ERROR", "message": "timeout"}}) for _ in range(catalogue_api.TRIES)]
		doc = self.ordered()
		self.assertEqual((doc.status, doc.error), ("Failed", "UPSTREAM_ERROR: timeout"))
		self.assertFalse(frappe.db.get_value("Sales Order Item", ORDER_ITEM, "ng_order_id"))
		logged = frappe.get_all("Error Log", {"method": f"Apply {PROPOSAL} {doc.name}"}, pluck="error", order_by="creation desc", limit=1)
		self.assertIn("UPSTREAM_ERROR", logged[0])
		self.assertNotIn(KEY, logged[0])

		self.approve(doc.name)
		doc = self.applied(doc.name)
		self.assertEqual(doc.status, "Applied")
		self.assertEqual(len(self.api.orders), catalogue_api.TRIES + 1)
		self.assertEqual({order["headers"]["Idempotency-Key"] for order in self.api.orders}, {self.key(ORDER_ITEM)})
		self.assertEqual(len({frappe.as_json(order["body"]) for order in self.api.orders}), 1)
		self.assertEqual(frappe.db.get_value("Sales Order Item", ORDER_ITEM, "ng_order_id"), f"NG-ORD-{catalogue_api.TRIES + 1}")

	def test_restock_key_is_the_proposal(self):
		payload = sources.ng_payload(self.sku, 10)
		self.assertEqual(payload, {"product_id": "2001", "variant_id": "21", "quantity": 10, "shipping_mode": "CIF (Air)", "cost": 2300.0})
		self.live()
		name = create.create("restock_po", CUSTOMER, "chat", payload, "low stock", status="Approved", sku=self.sku, decided_by=self.admin).name
		doc = self.applied(name)
		self.assertEqual(doc.status, "Applied")
		self.assertEqual(self.api.orders, [{"method": "POST", "headers": {"Authorization": f"Bearer {KEY}", "Accept": "application/json", "Idempotency-Key": self.key(name)}, "body": self.body(10)}])
		result = frappe.parse_json(doc.result)
		self.assertEqual((result["headers"], result["returned"]["id"]), ({"Idempotency-Key": self.key(name)}, "NG-ORD-1"))
		self.assertFalse(frappe.db.get_value("Sales Order Item", ORDER_ITEM, "ng_order_id"))

	def test_every_order_goes_to_the_admin(self):
		proposal = sources.propose_ng_order(ORDER_ITEM)
		self.assertEqual((frappe.parse_json(proposal.payload)["cost"], proposal.decider_role), (460.0, "Admin"))
		with self.assertRaises(frappe.PermissionError):
			self.approve(proposal.name, user=self.retailer)
		self.approve(proposal.name)
		self.assertEqual(frappe.db.get_value(PROPOSAL, proposal.name, "status"), "Approved")

	def test_an_order_approved_by_operations_fails_now_that_the_admin_decides(self):
		name = sources.propose_ng_order(ORDER_ITEM).name
		frappe.db.set_value(PROPOSAL, name, {"decider_role": "Operations", "status": "Approved", "decided_by": self.retailer})
		self.live()
		doc = self.applied(name)
		self.assertEqual((doc.status, doc.error), ("Failed", "the deciding role changed since approval: now Admin"))
		self.assertEqual(self.api.orders, [])

	def test_an_order_needs_its_order_line(self):
		with self.assertRaisesRegex(frappe.ValidationError, "no order line"):
			create.create("place_ng_order", CUSTOMER, "orders", sources.ng_payload(self.sku, 2), "ordered", sku=self.sku)
		self.assertFalse(frappe.db.exists(PROPOSAL, {"kind": "place_ng_order"}))
