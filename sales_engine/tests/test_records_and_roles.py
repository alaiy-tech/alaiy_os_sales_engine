import asyncio
import json
from unittest.mock import patch

import frappe
from alaiy_os_connector_amazon_sp_api.spapi.client import SpApiError
from frappe.desk.form.load import getdoc
from frappe.desk.form.save import savedocs
from frappe.tests import IntegrationTestCase
from frappe.utils import add_days, getdate, today
from frappe.utils.password import set_encrypted_password

from sales_engine import api, merchant, pipeline
from sales_engine.merchant import amazon_backend
from sales_engine.merchant.amazon_backend import AmazonMerchantBackend

RECORDS = ("Sales Engine Settings", "Sales Engine Limits")
ROLES = ("Admin", "Operations", "Builder", "Executive View", "Store Agent")
CONNECTION = "_test-se-connection"
MARKETPLACE = "_TEST-SE-IN"
SKU = "_TEST-SE-SKU"
ORDER = "_TEST-SE-ORDER"
AMAZON_ORDER = "403-0000000-0000001"


def make_user(role):
	email = f"_test_se_{frappe.scrub(role)}@example.com"
	if not frappe.db.exists("User", email):
		frappe.get_doc({
			"doctype": "User",
			"email": email,
			"first_name": role,
			"send_welcome_email": 0,
			"roles": [{"role": role}],
		}).insert(ignore_permissions=True)
	return email


class TestRecordsAndRoles(IntegrationTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		cls.users = {role: make_user(role) for role in (*ROLES, "OS Manager")}

	def setUp(self):
		frappe.db.savepoint("before_test")

	def tearDown(self):
		frappe.set_user("Administrator")
		frappe.db.rollback(save_point="before_test")
		frappe.clear_document_cache("Sales Engine Settings", "Sales Engine Settings")
		frappe.clear_document_cache("Sales Engine Limits", "Sales Engine Limits")

	def test_every_record_exists(self):
		for record in RECORDS:
			self.assertTrue(frappe.db.exists("DocType", record), record)
			self.assertEqual(frappe.db.get_value("DocType", record, "module"), "Sales Engine", record)

	def test_every_role_exists(self):
		for role in ROLES:
			self.assertTrue(frappe.db.exists("Role", role), role)

	def test_limits_and_settings_ship_without_values(self):
		for record in ("Sales Engine Limits", "Sales Engine Settings"):
			with_default = [df.fieldname for df in frappe.get_meta(record).fields if df.default]
			self.assertEqual(with_default, [], record)

	def test_an_empty_limit_stays_empty_and_zero_stays_zero(self):
		limits = frappe.get_single("Sales Engine Limits")
		limits.gross_gate_pct = 20
		limits.undercut_pct = 0
		limits.net_gate_pct = None
		limits.save(ignore_permissions=True)
		saved = frappe.get_doc("Sales Engine Limits")
		self.assertEqual(saved.gross_gate_pct, 20)
		self.assertEqual(saved.undercut_pct, 0)
		self.assertIsNone(saved.net_gate_pct)

	def test_only_admin_can_write_limits(self):
		for role, can_write in (("Admin", True), ("Operations", False), ("Builder", False), ("Executive View", False), ("Store Agent", False)):
			allowed = frappe.has_permission("Sales Engine Limits", "write", user=self.users[role])
			self.assertEqual(bool(allowed), can_write, role)
		system_manager_can = "write" in [
			p for p in ("read", "write")
			if frappe.get_all("DocPerm", filters={"parent": "Sales Engine Limits", "role": "System Manager", p: 1}, limit=1)
		]
		self.assertFalse(system_manager_can)

	def test_operations_cannot_read_limits(self):
		self.assertFalse(frappe.has_permission("Sales Engine Limits", "read", user=self.users["Operations"]))

	def test_a_limits_change_keeps_a_version(self):
		limits = frappe.get_single("Sales Engine Limits")
		limits.gross_gate_pct = 21
		limits.save(ignore_permissions=True, ignore_version=False)
		before = frappe.db.count("Version", {"ref_doctype": "Sales Engine Limits"})
		limits = frappe.get_single("Sales Engine Limits")
		limits.gross_gate_pct = 25
		limits.save(ignore_permissions=True, ignore_version=False)
		self.assertEqual(frappe.db.count("Version", {"ref_doctype": "Sales Engine Limits"}), before + 1)

	def test_an_empty_limit_survives_the_desk_form(self):
		frappe.set_user(self.users["Admin"])
		frappe.response["docs"] = []
		getdoc("Sales Engine Limits", "Sales Engine Limits")
		sent = json.loads(frappe.as_json(frappe.response["docs"][0]))
		sent["gross_gate_pct"] = 20
		savedocs(json.dumps(sent), "Save")
		saved = frappe.get_doc("Sales Engine Limits")
		self.assertEqual(saved.gross_gate_pct, 20)
		self.assertIsNone(saved.net_gate_pct)
		self.assertIsNone(saved.max_moq)

	def test_an_empty_setting_stays_empty(self):
		settings = frappe.get_single("Sales Engine Settings")
		settings.proposals_per_day = 100
		settings.candidates_per_day = None
		settings.save(ignore_permissions=True)
		saved = frappe.get_doc("Sales Engine Settings")
		self.assertEqual(saved.proposals_per_day, 100)
		self.assertIsNone(saved.candidates_per_day)

	def test_builder_can_only_read_limits(self):
		user = self.users["Builder"]
		self.assertTrue(frappe.has_permission("Sales Engine Limits", "read", user=user))
		self.assertFalse(frappe.has_permission("Sales Engine Limits", "write", user=user))

	def test_settings_no_longer_hold_a_production_login(self):
		meta = frappe.get_meta("Sales Engine Settings")
		self.assertFalse(meta.has_field("production_url"))
		self.assertFalse(meta.has_field("production_api_key"))

	def test_the_patch_erases_the_stored_production_login(self):
		from sales_engine.patches.remove_production_login import execute

		doctype = "Sales Engine Settings"
		frappe.db.delete("Singles", {"doctype": doctype, "field": ("in", ("production_url", "production_api_key"))})
		frappe.db.sql("insert into tabSingles (doctype, field, value) values (%s, 'production_url', 'https://example.com'), (%s, 'production_api_key', '*****')", (doctype, doctype))
		set_encrypted_password(doctype, doctype, "made-up-key:made-up-secret", "production_api_key")
		execute()
		self.assertFalse(frappe.db.sql("select 1 from tabSingles where doctype = %s and field in ('production_url', 'production_api_key')", doctype))
		self.assertFalse(frappe.db.sql("select 1 from __Auth where doctype = %s and fieldname = 'production_api_key'", doctype))

	def test_settings_keep_the_fields_merged_from_commerce(self):
		meta = frappe.get_meta("Sales Engine Settings")
		for field in ("enabled", "amazon_connection", "nayaglobal_supplier", "max_live_products", "min_margin_amount", "min_margin_percent", "handling_days", "stock_threshold", "nightly_run", "live_writes", "candidates_per_day", "proposals_per_day", "globali_warehouse", "rank_pool_size", "rank_batch_size", "recompute_days"):
			self.assertTrue(meta.has_field(field), field)

	def test_live_writes_start_off(self):
		self.assertFalse(frappe.get_meta("Sales Engine Settings").get_field("live_writes").default)

	def make_amazon_store(self):
		frappe.get_doc({"doctype": "Amazon Marketplace", "name": MARKETPLACE, "domain": "amazon.in", "currency": "INR"}).db_insert()
		frappe.get_doc({"doctype": "Amazon Connection", "name": CONNECTION, "connection_id": CONNECTION, "primary_marketplace": MARKETPLACE}).db_insert()
		frappe.get_doc({"doctype": "Amazon Product Listing", "name": SKU, "sku": SKU, "connection": CONNECTION, "title": "Silicone spatula set", "price": 609, "quantity": 10, "listing_status": "active", "is_variation_parent": 0}).db_insert()
		frappe.get_doc({"doctype": "Sales Order", "name": ORDER, "amazon_connection": CONNECTION, "amazon_order_id": AMAZON_ORDER, "amazon_order_status": "Unshipped", "transaction_date": add_days(today(), -2), "delivery_date": add_days(today(), -1)}).db_insert()
		frappe.get_doc({"doctype": "Sales Order Item", "name": f"{ORDER}-1", "parent": ORDER, "parenttype": "Sales Order", "parentfield": "items", "item_code": "_Test SE Item", "qty": 2, "amount": 1218, "amazon_seller_sku": SKU}).db_insert()
		frappe.db.set_single_value("Sales Engine Settings", "amazon_connection", CONNECTION)
		frappe.clear_document_cache("Sales Engine Settings", "Sales Engine Settings")

	def test_the_amazon_backend_reads_this_site_without_http(self):
		self.make_amazon_store()
		frappe.set_user(self.users["Operations"])
		with patch("requests.sessions.Session.request", side_effect=AssertionError("no HTTP")):
			backend = AmazonMerchantBackend(merchant.build_config())
			rows = backend._listings()
			start, end = getdate(add_days(today(), -3)), getdate(today())
			sold = backend._sales(start, end)
			lines = backend._order_lines(start, end)
			issues = asyncio.run(backend.get_order_issues(None))
			listing = asyncio.run(backend.get_listing(None, SKU))
			owner = backend._store_owner()
			returns = backend._store_returns(start)
		self.assertEqual(rows[SKU]["price"], 609)
		self.assertEqual(rows[SKU]["stock"], 10)
		self.assertEqual([(line["sku"], line["units"], line["revenue"]) for line in sold], [(SKU, 2, 1218)])
		self.assertEqual([line["order_id"] for line in lines], [AMAZON_ORDER])
		self.assertEqual([issue.order_id for issue in issues], [AMAZON_ORDER])
		self.assertEqual(listing.title, "Silicone spatula set")
		self.assertIsNone(owner)
		self.assertIsNone(returns)

	def test_a_failed_fee_estimate_is_reported_not_guessed(self):
		self.make_amazon_store()
		backend = AmazonMerchantBackend(merchant.build_config())
		sold = [{"order_id": AMAZON_ORDER, "sku": SKU}]
		with (
			patch.object(amazon_backend.amazon_api, "get_settled_fees", return_value={"by_sku_day": []}),
			patch.object(amazon_backend.amazon_api, "get_fee_estimates", side_effect=SpApiError("Amazon refused")),
		):
			self.assertEqual(backend._fees_per_unit(sold, getdate(today())), ({}, {}, True))

	def test_an_unset_connection_stops_the_backend(self):
		frappe.db.set_single_value("Sales Engine Settings", "amazon_connection", None)
		frappe.clear_document_cache("Sales Engine Settings", "Sales Engine Settings")
		self.assertRaisesRegex(frappe.ValidationError, "not set: amazon_connection", AmazonMerchantBackend, merchant.build_config())

	def test_chat_and_pipeline_open_for_admin_and_operations_only(self):
		for role in ("Admin", "Operations"):
			frappe.set_user(self.users[role])
			api._guard()
		for role in ("OS Manager", "Builder", "Executive View", "Store Agent"):
			frappe.set_user(self.users[role])
			self.assertRaises(frappe.PermissionError, api._guard)

	def test_the_pipeline_page_no_longer_offers_a_production_login(self):
		names = {row["name"] for row in pipeline.settings_form()}
		self.assertIn("amazon_connection", names)
		self.assertFalse({"production_url", "production_api_key"} & names)
