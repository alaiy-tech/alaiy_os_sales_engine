from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase

from sales_engine.proposals import apply, checks, create, gates_version
from sales_engine.tests.sourcing_fixtures import CUSTOMER, DETAIL, STORE, no_commit, set_single, set_up_store, shown
from sales_engine.tests.test_proposal_checks import PROPOSAL
from sales_engine.tests.test_sourcing_records import make_user

LISTINGS = "alaiy_os_connector_amazon_sp_api.spapi.listings"
APPLY_USER = "_test_proposal_apply@example.com"
OFFER = {"asin": "B0RED", "product_type": "PET_TOY", "price": 649, "quantity": 30, "condition": "new_new", "fulfillment_channel": "DEFAULT"}


class TestProposalApply(IntegrationTestCase):
	def setUp(self):
		frappe.db.savepoint("before_test")
		self.no_commit = no_commit()
		self.no_commit.start()
		set_up_store()
		set_single("Sourcing Gates", {"ng_order_operations_limit": 1000})
		candidate = shown()
		red, green = candidate.variants
		self.sku = red.item
		frappe.db.set_value("Sourcing Candidate Variant", red.name, {"item": self.sku, "kept": 1})
		self.unsourced = green.item
		frappe.db.set_value("Sourcing Candidate Variant", green.name, "item", None)
		if not frappe.db.exists("User", APPLY_USER):
			frappe.get_doc({"doctype": "User", "email": APPLY_USER, "first_name": "Apply", "send_welcome_email": 0}).insert(ignore_permissions=True)
		set_single("Sales Engine Settings", {"apply_user": APPLY_USER, "live_writes": 0})
		self.retailer = make_user("Retailer")
		self.admin = make_user("Admin")
		if not frappe.db.exists("User Permission", {"user": self.retailer, "allow": "Customer", "for_value": CUSTOMER}):
			frappe.get_doc({"doctype": "User Permission", "user": self.retailer, "allow": "Customer", "for_value": CUSTOMER}).insert(ignore_permissions=True)
		frappe.clear_cache(user=self.retailer)
		self.preview = {"ready": True, "blockers": [], "attributes": {"item_name": [{"value": "Cat ball"}]}}
		self.patches = {
			"create_listing": patch(f"{LISTINGS}.create_listing", side_effect=AssertionError("sent")),
			"update_listing": patch(f"{LISTINGS}.update_listing", side_effect=AssertionError("sent")),
			"create_asin": patch(f"{LISTINGS}.create_asin", side_effect=AssertionError("sent")),
			"preview": patch(f"{LISTINGS}.preview_asin_creation", side_effect=lambda sku: self.preview),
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
		frappe.clear_cache(user=self.retailer)
		frappe.clear_document_cache("Sales Engine Settings", "Sales Engine Settings")
		frappe.clear_document_cache("Supplier Catalogue API Settings", "Supplier Catalogue API Settings")
		frappe.clear_document_cache("Sourcing Gates", "Sourcing Gates")

	def approved(self, kind, payload, sku=None, decided_by=None):
		proposal = create.create(kind, CUSTOMER, "chat", payload, "because", status="Approved", sku=sku or self.sku, decided_by=decided_by or self.retailer)
		return proposal.name

	def live(self):
		set_single("Sales Engine Settings", {"live_writes": 1})
		conf = patch.dict(frappe.local.conf, {"sales_engine_allow_live_writes": 1})
		conf.start()
		self.addCleanup(conf.stop)

	def applied(self, name):
		apply.run(name)
		self.assertEqual(frappe.session.user, "Administrator")
		return frappe.get_doc(PROPOSAL, name)

	def listing(self, sku, main_photo=True, **values):
		frappe.get_doc({"doctype": "Amazon Product Listing", "name": sku, "sku": sku, "connection": STORE, **values}).db_insert()
		if main_photo:
			frappe.get_doc({"doctype": "Amazon Listing Image", "name": f"{sku}-main", "parent": sku, "parenttype": "Amazon Product Listing", "parentfield": "images", "image_url": "/files/main.png", "is_main": 1}).db_insert()

	def test_dry_run_saves_the_exact_call(self):
		doc = self.applied(self.approved("list_product", OFFER))
		self.assertEqual((doc.status, doc.dry_run, doc.error), ("Applied", 1, None))
		result = frappe.parse_json(doc.result)
		self.assertEqual(result["function"], f"{LISTINGS}.create_listing")
		self.assertEqual(result["args"], {**OFFER, "sku": self.sku})
		self.assertNotIn("returned", result)
		self.assertEqual(doc.gates_version_at_apply, gates_version())
		self.assertTrue(all(c["result"] == "pass" for c in frappe.parse_json(doc.checks_at_apply)))
		self.mocks["create_listing"].assert_not_called()

	def test_live_calls_and_saves_what_returned(self):
		self.live()
		seen = {}

		def create_listing(sku, **kwargs):
			seen.update(user=frappe.session.user, connection=getattr(frappe.local, "amazon_connection", None))
			return {"status": "ACCEPTED"}

		self.mocks["create_listing"].side_effect = create_listing
		doc = self.applied(self.approved("list_product", OFFER))
		self.assertEqual((doc.status, doc.dry_run), ("Applied", 0))
		self.assertEqual(frappe.parse_json(doc.result)["returned"], {"status": "ACCEPTED"})
		self.mocks["create_listing"].assert_called_once_with(sku=self.sku, **OFFER)
		self.assertEqual(seen, {"user": APPLY_USER, "connection": STORE})

	def test_live_writes_need_the_site_config_too(self):
		set_single("Sales Engine Settings", {"live_writes": 1})
		with patch.dict(frappe.local.conf, {"sales_engine_allow_live_writes": None}):
			doc = self.applied(self.approved("list_product", OFFER))
		self.assertEqual((doc.status, doc.error), ("Failed", "live writes are not allowed on this site (site config sales_engine_allow_live_writes)"))
		self.assertFalse(doc.result)
		self.mocks["create_listing"].assert_not_called()

	def test_recheck_fails_when_the_decider_lost_the_role(self):
		name = self.approved("list_product", OFFER)
		frappe.get_doc("User", self.retailer).remove_roles("Retailer")
		frappe.clear_cache(user=self.retailer)
		doc = self.applied(name)
		self.assertEqual(doc.status, "Failed")
		self.assertIn(self.retailer, doc.error)
		self.assertTrue(frappe.parse_json(doc.checks_at_apply))
		self.assertEqual(doc.gates_version_at_apply, gates_version())
		self.assertFalse(doc.result)
		self.mocks["create_listing"].assert_not_called()

	def test_recheck_fails_when_a_gate_rose(self):
		name = self.approved("list_product", OFFER)
		set_single("Sourcing Gates", {"price_cap": 600})
		doc = self.applied(name)
		self.assertEqual(doc.status, "Failed")
		self.assertIn("₹649 is above the ₹600 cap", doc.error)
		self.mocks["create_listing"].assert_not_called()

	def test_an_exception_fails_and_is_not_retried(self):
		self.live()
		self.listing(self.sku, asin="B0RED", quantity=12)
		self.mocks["update_listing"].side_effect = Exception("Amazon said no")
		with patch("frappe.log_error") as logged:
			doc = self.applied(self.approved("pause", {}))
		self.assertEqual((doc.status, doc.error), ("Failed", "Amazon said no"))
		logged.assert_called_once()
		self.mocks["enqueue"].assert_not_called()
		apply.run(doc.name)
		self.assertEqual(self.mocks["update_listing"].call_count, 1)

	def test_pause_saves_the_quantity_before(self):
		self.listing(self.sku, asin="B0RED", quantity=12)
		doc = self.applied(self.approved("pause", {}))
		self.assertEqual((doc.status, doc.dry_run), ("Applied", 1))
		self.assertEqual(frappe.parse_json(doc.payload)["quantity_before"], 12)
		self.assertEqual(frappe.parse_json(doc.result), {"function": f"{LISTINGS}.update_listing", "args": {"sku": self.sku, "changes": {"quantity": 0}}})

	def test_resume_uses_live_stock_or_the_last_pause(self):
		with patch("alaiy_os_commerce.catalogue_api.detail", return_value=DETAIL) as detail:
			doc = self.applied(self.approved("resume", {}))
		detail.assert_called_once_with("2001")
		self.assertEqual(frappe.parse_json(doc.result)["args"], {"sku": self.sku, "changes": {"quantity": 30}})

		low = {"id": 2001, "variants": [{"id": 21, "stock": 20}]}
		with patch("alaiy_os_commerce.catalogue_api.detail", return_value=low):
			doc = self.applied(self.approved("resume", {}))
		self.assertEqual(frappe.parse_json(doc.result)["args"]["changes"], {"quantity": 15})

		self.listing(self.unsourced, quantity=7)
		self.applied(self.approved("pause", {}, sku=self.unsourced))
		frappe.db.set_value("Amazon Product Listing", self.unsourced, "quantity", 0)
		doc = self.applied(self.approved("resume", {}, sku=self.unsourced))
		self.assertEqual((doc.status, frappe.parse_json(doc.result)["args"]), ("Applied", {"sku": self.unsourced, "changes": {"quantity": 7}}))

	def test_resume_with_no_quantity_fails(self):
		doc = self.applied(self.approved("resume", {}, sku=self.unsourced))
		self.assertEqual(doc.status, "Failed")
		self.assertIn("no quantity to resume with", doc.error)

	def test_price_change_updates_the_price(self):
		doc = self.applied(self.approved("price_change", {"price": 659}, decided_by=self.admin))
		self.assertEqual(doc.status, "Applied")
		self.assertEqual(frappe.parse_json(doc.result)["args"], {"sku": self.sku, "changes": {"price": 659}})

	def test_publish_listing_with_an_asin_updates_the_fields(self):
		self.listing(self.sku, asin="B0RED")
		fields = {"title": "Rolling cat ball"}
		doc = self.applied(self.approved("publish_listing", {"fields": fields}))
		self.assertEqual(frappe.parse_json(doc.result), {"function": f"{LISTINGS}.update_listing", "args": {"sku": self.sku, "changes": fields}})

	def test_publish_listing_never_sends_fields_outside_content(self):
		self.listing(self.sku, asin="B0RED")
		name = self.approved("publish_listing", {"fields": {"title": "Rolling cat ball"}})
		frappe.db.set_value(PROPOSAL, name, "payload", frappe.as_json({"fields": {"title": "Rolling cat ball", "quantity": 0}}))
		doc = self.applied(name)
		self.assertEqual(doc.status, "Failed")
		self.assertIn("not quantity", doc.error)
		self.assertFalse(doc.result)

	def test_publish_listing_without_a_main_photo_fails(self):
		self.listing(self.sku, main_photo=False, listing_status="incomplete")
		doc = self.applied(self.approved("publish_listing", {"fields": {}}, decided_by=self.admin))
		self.assertEqual((doc.status, doc.error), ("Failed", checks.NO_MAIN))
		self.assertFalse(doc.result)

	def test_publish_listing_without_an_asin_saves_the_body(self):
		self.listing(self.sku, listing_status="incomplete")
		doc = self.applied(self.approved("publish_listing", {"fields": {}}, decided_by=self.admin))
		self.assertEqual(doc.status, "Applied")
		self.assertEqual(frappe.parse_json(doc.result), {"function": f"{LISTINGS}.create_asin", "args": {"sku": self.sku}, "body": self.preview["attributes"]})
		self.mocks["create_asin"].assert_not_called()

	def test_a_new_family_is_created_parent_first(self):
		self.listing("2001-FAM", listing_status="incomplete", is_variation_parent=1)
		self.listing(self.sku, listing_status="incomplete", parent_listing="2001-FAM")
		doc = self.applied(self.approved("publish_listing", {}, sku="2001-FAM", decided_by=self.admin))
		self.assertEqual(doc.status, "Applied")
		self.assertEqual(frappe.parse_json(doc.result), {"function": f"{LISTINGS}.create_family", "args": {"sku": "2001-FAM"}, "body": self.preview["attributes"]})

	def test_a_child_with_no_main_photo_stops_the_family(self):
		self.listing("2001-FAM", listing_status="incomplete", is_variation_parent=1)
		self.listing(self.sku, main_photo=False, listing_status="incomplete", parent_listing="2001-FAM")
		doc = self.applied(self.approved("publish_listing", {}, sku="2001-FAM", decided_by=self.admin))
		self.assertEqual((doc.status, doc.error), ("Failed", f"{self.sku}: {checks.NO_MAIN}"))

	def test_a_child_amazon_would_refuse_stops_the_family(self):
		self.listing("2001-FAM", listing_status="incomplete", is_variation_parent=1)
		self.listing(self.sku, listing_status="incomplete", parent_listing="2001-FAM")
		name = self.approved("publish_listing", {}, sku="2001-FAM", decided_by=self.admin)
		self.mocks["preview"].side_effect = lambda sku: self.preview if sku == "2001-FAM" else {"ready": False, "blockers": ["No product type"], "attributes": {}}
		doc = self.applied(name)
		self.assertEqual((doc.status, doc.error), ("Failed", f"{self.sku}: No product type"))

	def test_new_asin_with_blockers_fails_even_in_dry_run(self):
		self.listing(self.sku, listing_status="incomplete")
		name = self.approved("publish_listing", {"fields": {}}, decided_by=self.admin)
		self.preview = {"ready": False, "blockers": ["No GTIN exemption"], "attributes": {}}
		doc = self.applied(name)
		self.assertEqual((doc.status, doc.error), ("Failed", "No GTIN exemption"))
		self.mocks["create_asin"].assert_not_called()

	def test_only_an_approved_proposal_is_applied(self):
		name = create.create("pause", CUSTOMER, "chat", {}, "because", sku=self.sku).name
		doc = self.applied(name)
		self.assertEqual((doc.status, doc.result), ("Open", None))

	def test_no_apply_user_fails(self):
		name = self.approved("pause", {})
		set_single("Sales Engine Settings", {"apply_user": None})
		doc = self.applied(name)
		self.assertEqual((doc.status, doc.error), ("Failed", "not set: apply_user"))

	def test_a_thrown_error_is_saved_as_its_message(self):
		self.listing(self.sku, listing_status="incomplete")
		name = self.approved("publish_listing", {"fields": {}}, decided_by=self.admin)
		calls = iter([{"ready": True, "blockers": [], "attributes": {}}, {"ready": False, "blockers": ["No GTIN exemption"], "attributes": {}}])
		self.mocks["preview"].side_effect = lambda sku: next(calls)
		doc = self.applied(name)
		self.assertEqual((doc.status, doc.error), ("Failed", "No GTIN exemption"))

	def test_a_failed_save_after_a_live_write_still_records_the_outcome(self):
		self.live()
		name = self.approved("list_product", OFFER)

		def create_listing(sku, **kwargs):
			frappe.db.set_value(PROPOSAL, name, "why", "edited while applying")
			return {"status": "ACCEPTED"}

		self.mocks["create_listing"].side_effect = create_listing
		doc = self.applied(name)
		self.assertEqual((doc.status, doc.dry_run, doc.error, doc.why), ("Applied", 0, None, "edited while applying"))
		self.assertEqual(frappe.parse_json(doc.result)["returned"], {"status": "ACCEPTED"})
		self.assertTrue(frappe.parse_json(doc.checks_at_apply))
		self.assertEqual(doc.gates_version_at_apply, gates_version())

	def test_resume_on_a_sourced_sku_with_no_stock_uses_the_last_pause(self):
		self.listing(self.sku, asin="B0RED", quantity=9)
		self.applied(self.approved("pause", {}))
		no_stock = {"id": "2001", "variants": [{"id": "21", "stock": None}]}
		with patch("alaiy_os_commerce.catalogue_api.detail", return_value=no_stock) as detail:
			doc = self.applied(self.approved("resume", {}))
		detail.assert_called_once_with("2001")
		self.assertEqual((doc.status, frappe.parse_json(doc.result)["args"]), ("Applied", {"sku": self.sku, "changes": {"quantity": 9}}))
