import frappe
from frappe.tests import IntegrationTestCase

from sales_engine.sourcing.common import NotSet, required

GATES = "Sourcing Gates"


def make_user(role):
	email = f"_test_sourcing_{frappe.scrub(role)}@example.com"
	if not frappe.db.exists("User", email):
		frappe.get_doc({
			"doctype": "User",
			"email": email,
			"first_name": role,
			"send_welcome_email": 0,
			"roles": [{"role": role}],
		}).insert(ignore_permissions=True)
	return email


class TestSourcingRecords(IntegrationTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		cls.users = {role: make_user(role) for role in ("Admin", "Operations", "System Manager")}

	def setUp(self):
		frappe.db.savepoint("before_test")

	def tearDown(self):
		frappe.set_user("Administrator")
		frappe.db.rollback(save_point="before_test")
		frappe.clear_document_cache(GATES, GATES)

	def test_gates_install_empty(self):
		for df in frappe.get_meta(GATES).fields:
			self.assertFalse(df.default, df.fieldname)

	def test_only_admin_writes_gates(self):
		self.assertTrue(frappe.has_permission(GATES, "write", user=self.users["Admin"]))
		self.assertFalse(frappe.has_permission(GATES, "write", user=self.users["Operations"]))
		self.assertFalse(frappe.has_permission(GATES, "write", user=self.users["System Manager"]))
		self.assertTrue(frappe.has_permission(GATES, "read", user=self.users["System Manager"]))
		self.assertFalse(frappe.has_permission(GATES, "read", user=self.users["Operations"]))

	def test_gates_keep_version_history(self):
		gates = frappe.get_single(GATES)
		gates.min_stock = 20
		gates.save(ignore_permissions=True, ignore_version=False)
		before = frappe.db.count("Version", {"ref_doctype": GATES})
		gates = frappe.get_single(GATES)
		gates.min_stock = 25
		gates.save(ignore_permissions=True, ignore_version=False)
		self.assertEqual(frappe.db.count("Version", {"ref_doctype": GATES}), before + 1)

	def test_required_names_every_empty_field(self):
		gates = frappe.get_single(GATES)
		gates.min_stock = None
		gates.max_moq = None
		with self.assertRaises(NotSet) as caught:
			required(gates, "min_stock", "max_moq")
		self.assertEqual(str(caught.exception), "not set: min_stock, max_moq")
		gates.min_stock = 0
		with self.assertRaises(NotSet) as caught:
			required(gates, "min_stock", "max_moq")
		self.assertEqual(str(caught.exception), "not set: max_moq")

	def test_operations_cannot_read_nlc_sv_or_svc(self):
		from frappe import client

		customer = frappe.db.get_value("Customer", {}, "name")
		name = frappe.get_doc({
			"doctype": "Sourcing Candidate",
			"customer": customer,
			"offer_id": "_T-OFFER-1",
			"status": "Priced",
			"variants": [{"variant_id": "_T-V1", "nlc": 407.8, "sv": 507.34, "svc": 577.34, "sva": 721.68, "asp": 902}],
		}).insert(ignore_permissions=True).name

		frappe.set_user(self.users["Operations"])
		row = client.get("Sourcing Candidate", name)["variants"][0]
		self.assertEqual((row["sva"], row["asp"]), (721.68, 902))
		self.assertFalse(row.get("nlc") or row.get("sv") or row.get("svc"))

		frappe.set_user(self.users["Admin"])
		self.assertEqual(client.get("Sourcing Candidate", name)["variants"][0]["nlc"], 407.8)

	def test_empty_gate_numbers_survive_a_save(self):
		gates = frappe.get_single(GATES)
		gates.min_stock = 20
		gates.save(ignore_permissions=True)
		gates = frappe.get_single(GATES)
		gates.min_stock = None
		gates.price_cap = None
		gates.save(ignore_permissions=True)
		frappe.clear_document_cache(GATES, GATES)
		saved = frappe.get_single(GATES)
		self.assertIsNone(saved.min_stock)
		self.assertIsNone(saved.price_cap)

	def test_gap_reads_the_variant_flag(self):
		from sales_engine.sourcing.common import gap

		candidate = frappe.get_doc({"doctype": "Sourcing Candidate", "variants": [{"variant_id": "1", "new_listing": 1}, {"variant_id": "2"}]})
		self.assertEqual([gap(candidate, row) for row in candidate.variants], [True, False])
