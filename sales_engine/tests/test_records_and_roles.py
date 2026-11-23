import asyncio
import json
from unittest.mock import patch

import frappe
from alaiy_os_connector_amazon_sp_api.spapi.client import SpApiError
from frappe import client
from frappe.desk.form.load import getdoc, get_versions
from frappe.desk.form.save import savedocs
from frappe.tests import IntegrationTestCase
from frappe.utils import add_days, getdate, today
from frappe.utils.password import set_encrypted_password

from sales_engine import api, merchant, pipeline
from sales_engine.merchant import amazon_backend
from sales_engine.merchant.amazon_backend import AmazonMerchantBackend

RECORDS = (
	"Sales Engine Settings",
	"Sales Engine Limits",
	"Sales Engine Run",
	"Sales Product",
	"Sales Product Match",
	"Sales Daily Result",
	"Sales Engine Proposal",
	"Sales Engine Category Map",
	"Sales Position Plan",
	"Sales Stop Flag",
	"Sales Engine Recommendation",
)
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


def make_proposal(**fields):
	return frappe.get_doc({
		"doctype": "Sales Engine Proposal",
		"kind": "pause",
		"decider_role": "Operations",
		"why": "No sales in the window",
		**fields,
	}).insert(ignore_permissions=True)


def make_sales_product(**fields):
	doc = frappe.get_doc({"doctype": "Sales Product", "supplier_product": "_Test SE Supplier Product", **fields})
	doc.flags.ignore_links = True
	return doc.insert(ignore_permissions=True, ignore_mandatory=True)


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

	def test_operations_gets_gross_but_not_net_on_a_proposal(self):
		name = make_proposal(gross_margin=157.8, gross_margin_pct=30.6, net_margin=118.7, net_margin_pct=23, net_check="Pass").name

		frappe.set_user(self.users["Operations"])
		seen = client.get("Sales Engine Proposal", name)
		self.assertEqual(seen["gross_margin"], 157.8)
		self.assertEqual(seen["net_check"], "Pass")
		self.assertFalse(seen.get("net_margin"))
		self.assertFalse(seen.get("net_margin_pct"))
		listed = frappe.get_list("Sales Engine Proposal", filters={"name": name}, fields=["*"])[0]
		self.assertNotIn("net_margin", listed)
		self.assertNotIn("net_margin", client.get_list("Sales Engine Proposal", fields=["name", "net_margin"], filters={"name": name})[0])

		frappe.set_user(self.users["Admin"])
		self.assertEqual(client.get("Sales Engine Proposal", name)["net_margin"], 118.7)

	def test_operations_cannot_guess_net_with_a_filter_or_sort(self):
		name = make_proposal(net_margin=118.7).name
		frappe.set_user(self.users["Operations"])
		self.assertRaises(frappe.PermissionError, frappe.get_list, "Sales Engine Proposal", filters={"name": name, "net_margin": [">", 100]})
		self.assertRaises(frappe.PermissionError, frappe.get_list, "Sales Engine Proposal", order_by="net_margin desc")

	def test_the_form_timeline_never_shows_net(self):
		proposal = make_proposal(net_margin=118.7)
		proposal.net_margin = 99.5
		proposal.save(ignore_permissions=True, ignore_version=False)
		product = make_sales_product(net_margin=118.7)
		product.net_margin = 99.5
		product.save(ignore_permissions=True, ignore_version=False)
		frappe.set_user(self.users["Operations"])
		self.assertEqual(get_versions(proposal), [])
		self.assertEqual(get_versions(product), [])

	def test_operations_cannot_read_net_on_a_sales_product(self):
		name = make_sales_product(gross_margin=157.8, net_margin=118.7).name
		frappe.set_user(self.users["Operations"])
		seen = client.get("Sales Product", name)
		self.assertEqual(seen["gross_margin"], 157.8)
		self.assertFalse(seen.get("net_margin"))

	def test_operations_cannot_read_net_on_a_daily_result(self):
		product = make_sales_product().name
		name = frappe.get_doc({"doctype": "Sales Daily Result", "sales_product": product, "date": "2026-11-20", "margin": 90, "net_margin": 40}).insert(ignore_permissions=True).name
		frappe.set_user(self.users["Operations"])
		seen = client.get("Sales Daily Result", name)
		self.assertEqual(seen["margin"], 90)
		self.assertFalse(seen.get("net_margin"))

	def test_a_proposal_can_never_be_deleted(self):
		doc = make_proposal()
		self.assertRaises(frappe.ValidationError, frappe.delete_doc, "Sales Engine Proposal", doc.name, force=True)
		self.assertTrue(frappe.db.exists("Sales Engine Proposal", doc.name))

	def test_a_new_proposal_must_be_open(self):
		self.assertRaises(frappe.ValidationError, make_proposal, status="Approved")

	def test_after_a_decision_only_status_and_result_change(self):
		doc = make_proposal()
		doc.status = "Approved"
		doc.decided_by = self.users["Operations"]
		doc.save(ignore_permissions=True)

		doc.why = "Rewritten after the decision"
		self.assertRaises(frappe.ValidationError, doc.save, ignore_permissions=True)

		doc.reload()
		doc.status = "Applied"
		doc.result = frappe.as_json({"dry_run": True})
		doc.save(ignore_permissions=True)
		self.assertEqual(frappe.db.get_value("Sales Engine Proposal", doc.name, "status"), "Applied")

	def test_a_decided_proposal_cannot_go_back_to_open(self):
		doc = make_proposal()
		doc.status = "Rejected"
		doc.reject_reason = "Wrong product"
		doc.save(ignore_permissions=True)
		doc.status = "Open"
		self.assertRaises(frappe.ValidationError, doc.save, ignore_permissions=True)

	def test_a_failed_proposal_can_be_approved_again_by_a_new_person(self):
		doc = make_proposal()
		doc.status = "Approved"
		doc.decided_by = self.users["Operations"]
		doc.save(ignore_permissions=True)
		doc.status = "Failed"
		doc.save(ignore_permissions=True)
		doc.status = "Approved"
		doc.decided_by = self.users["Admin"]
		doc.save(ignore_permissions=True)
		self.assertEqual(frappe.db.get_value("Sales Engine Proposal", doc.name, "decided_by"), self.users["Admin"])

	def test_no_role_can_decide_by_editing_a_proposal(self):
		name = make_proposal().name
		for role in ROLES:
			self.assertFalse(frappe.has_permission("Sales Engine Proposal", "write", doc=name, user=self.users[role]), role)

	def test_store_agent_can_only_create_proposals(self):
		user = self.users["Store Agent"]
		self.assertTrue(frappe.has_permission("Sales Engine Proposal", "create", user=user))
		self.assertFalse(frappe.has_permission("Sales Engine Proposal", "read", user=user))
		for record in RECORDS:
			if record in ("Sales Engine Proposal", "Sales Product Match"):
				continue
			for ptype in ("read", "write", "create"):
				self.assertFalse(frappe.has_permission(record, ptype, user=user), f"{record} {ptype}")

	def test_store_agent_cannot_create_an_approved_proposal(self):
		frappe.set_user(self.users["Store Agent"])
		doc = frappe.get_doc({"doctype": "Sales Engine Proposal", "kind": "pause", "decider_role": "Operations", "status": "Approved"})
		self.assertRaises(frappe.ValidationError, doc.insert)

	def test_executive_view_reads_and_can_only_add_recommendations(self):
		user = self.users["Executive View"]
		self.assertTrue(frappe.has_permission("Sales Engine Proposal", "read", user=user))
		self.assertTrue(frappe.has_permission("Sales Daily Result", "read", user=user))
		self.assertTrue(frappe.has_permission("Sales Engine Recommendation", "create", user=user))
		self.assertFalse(frappe.has_permission("Sales Engine Proposal", "create", user=user))
		self.assertFalse(frappe.has_permission("Sales Product", "write", user=user))

	def test_builder_is_read_only(self):
		user = self.users["Builder"]
		for record in ("Sales Engine Proposal", "Sales Product", "Sales Daily Result", "Sales Engine Limits"):
			self.assertTrue(frappe.has_permission(record, "read", user=user), record)
			self.assertFalse(frappe.has_permission(record, "write", user=user), record)
			self.assertFalse(frappe.has_permission(record, "create", user=user), record)

	def test_operations_can_stop_its_own_area_only(self):
		frappe.set_user(self.users["Operations"])
		own = frappe.get_doc({"doctype": "Sales Stop Flag", "scope": "Role area", "role_area": "Operations", "reason": "Supplier problem"}).insert()
		self.assertEqual(own.set_by, self.users["Operations"])
		everything = frappe.get_doc({"doctype": "Sales Stop Flag", "scope": "Everything", "reason": "Too wide"})
		self.assertRaises(frappe.ValidationError, everything.insert)
		self.assertFalse(frappe.has_permission("Sales Stop Flag", "write", doc=own.name, user=self.users["Operations"]))

	def test_admin_can_set_and_clear_any_stop_flag(self):
		frappe.set_user(self.users["Admin"])
		flag = frappe.get_doc({"doctype": "Sales Stop Flag", "scope": "Everything", "reason": "Monthly loss"}).insert()
		flag.active = 0
		flag.save()
		self.assertEqual(flag.cleared_by, self.users["Admin"])

	def test_the_patch_moves_the_measurement_records_to_this_module(self):
		from sales_engine.patches.move_measurement_doctypes import execute

		frappe.db.set_value("DocType", "Sales Product", "module", "Alaiy OS Commerce")
		frappe.db.set_value("DocType", "Sales Daily Result", "module", "Alaiy OS Commerce")
		execute()
		self.assertEqual(frappe.db.get_value("DocType", "Sales Product", "module"), "Sales Engine")
		self.assertEqual(frappe.db.get_value("DocType", "Sales Daily Result", "module"), "Sales Engine")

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

	def test_a_run_has_a_kind_and_a_summary(self):
		meta = frappe.get_meta("Sales Engine Run")
		self.assertIn("nightly", meta.get_field("kind").options.split("\n"))
		self.assertEqual(meta.get_field("summary").fieldtype, "JSON")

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
			self.assertTrue(frappe.has_permission("Sales Engine Run", "read"), role)
		for role in ("OS Manager", "Builder", "Executive View", "Store Agent"):
			frappe.set_user(self.users[role])
			self.assertRaises(frappe.PermissionError, api._guard)
		frappe.set_user(self.users["OS Manager"])
		self.assertFalse(frappe.has_permission("Sales Engine Run", "read"))

	def test_the_pipeline_page_no_longer_offers_a_production_login(self):
		names = {row["name"] for row in pipeline.settings_form()}
		self.assertIn("amazon_connection", names)
		self.assertFalse({"production_url", "production_api_key"} & names)
