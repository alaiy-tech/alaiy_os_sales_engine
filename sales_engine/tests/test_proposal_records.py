from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase

from sales_engine.proposals import gates_version
from sales_engine.tests.sourcing_fixtures import no_commit, set_up_store
from sales_engine.tests.test_sourcing_records import make_user

PROPOSAL = "Sales Engine Proposal"
SETTINGS = "Sales Engine Settings"
ROLES = ("Operations", "Admin", "System Manager", "Executive View", "Store Agent")


class TestProposalRecords(IntegrationTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		cls.users = {role: make_user(role) for role in ROLES}

	def setUp(self):
		frappe.db.savepoint("before_test")
		self.no_commit = no_commit()
		self.no_commit.start()
		set_up_store()

	def tearDown(self):
		frappe.set_user("Administrator")
		self.no_commit.stop()
		frappe.db.rollback(save_point="before_test")
		frappe.clear_document_cache(SETTINGS, SETTINGS)
		frappe.clear_document_cache("Supplier Catalogue API Settings", "Supplier Catalogue API Settings")
		frappe.clear_document_cache("Sourcing Gates", "Sourcing Gates")

	def test_store_agent_can_create_but_not_read_others_or_delete(self):
		agent = self.users["Store Agent"]
		self.assertTrue(frappe.has_permission(PROPOSAL, "create", user=agent))
		self.assertFalse(frappe.has_permission(PROPOSAL, "delete", user=agent))
		for role in ("Operations", "Admin", "System Manager", "Store Agent"):
			self.assertFalse(frappe.has_permission(PROPOSAL, "write", user=self.users[role]), role)

	def test_readers(self):
		for role in ("Operations", "Admin", "System Manager", "Executive View"):
			self.assertTrue(frappe.has_permission(PROPOSAL, "read", user=self.users[role]), role)

	def test_live_writes_change_alerts_every_admin(self):
		for n in (1, 2):
			email = f"_test_proposal_admin_{n}@example.com"
			frappe.get_doc({
				"doctype": "User", "email": email, "first_name": f"Admin{n}", "send_welcome_email": 0,
				"roles": [{"role": "Admin"}],
			}).insert(ignore_permissions=True)
		admins = set(frappe.get_all("Has Role", filters={"role": "Admin", "parenttype": "User"}, pluck="parent")) & set(
			frappe.get_all("User", filters={"enabled": 1}, pluck="name")
		)
		frappe.db.set_single_value(SETTINGS, "live_writes", 0)
		frappe.clear_document_cache(SETTINGS, SETTINGS)
		with patch("sales_engine.sales_engine.doctype.sales_engine_settings.sales_engine_settings.frappe.sendmail") as sendmail:
			settings = frappe.get_doc(SETTINGS)
			settings.live_writes = 1
			settings.save(ignore_permissions=True)
			self.assertEqual(sendmail.call_count, 1)
			self.assertEqual(set(sendmail.call_args.kwargs["recipients"]), admins)
			self.assertIn("live writes turned on", sendmail.call_args.kwargs["subject"])
			for admin in admins:
				self.assertTrue(frappe.db.exists("Notification Log", {"for_user": admin, "type": "Alert", "subject": sendmail.call_args.kwargs["subject"]}))
			settings = frappe.get_doc(SETTINGS)
			settings.save(ignore_permissions=True)
			self.assertEqual(sendmail.call_count, 1)

	def test_gates_version_names_the_latest_version(self):
		gates = frappe.get_doc("Sourcing Gates")
		gates.price_cap = 1234
		gates.save(ignore_permissions=True, ignore_version=False)
		newest = frappe.get_all("Version", filters={"ref_doctype": "Sourcing Gates"}, order_by="creation desc, name desc", limit=1, pluck="name")[0]
		self.assertEqual(gates_version(), newest)

	def test_order_item_has_ng_order_id(self):
		self.assertTrue(frappe.get_meta("Sales Order Item").has_field("ng_order_id"))
