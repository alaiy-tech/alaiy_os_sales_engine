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

	def test_operations_cannot_read_net_margin(self):
		from frappe import client

		customer = frappe.db.get_value("Customer", {}, "name")
		name = frappe.get_doc({
			"doctype": "Sourcing Candidate",
			"customer": customer,
			"offer_id": "_T-OFFER-1",
			"status": "Priced",
			"variants": [{"variant_id": "_T-V1", "gross_margin": 90, "net_margin": 40}],
		}).insert(ignore_permissions=True).name

		frappe.set_user(self.users["Operations"])
		row = client.get("Sourcing Candidate", name)["variants"][0]
		self.assertEqual(row["gross_margin"], 90)
		self.assertFalse(row.get("net_margin"))

		frappe.set_user(self.users["Admin"])
		self.assertEqual(client.get("Sourcing Candidate", name)["variants"][0]["net_margin"], 40)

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


class TestSourcingDesigns(IntegrationTestCase):
	def setUp(self):
		from sales_engine.tests.sourcing_fixtures import no_commit, set_up_store

		frappe.db.savepoint("before_test")
		self.no_commit = no_commit()
		self.no_commit.start()
		set_up_store()

	def tearDown(self):
		self.no_commit.stop()
		frappe.db.rollback(save_point="before_test")
		frappe.clear_document_cache("Sales Engine Settings", "Sales Engine Settings")
		frappe.clear_document_cache(GATES, GATES)

	def test_a_candidate_holds_designs_and_gap_reads_them(self):
		from sales_engine.sourcing.common import design, gap
		from sales_engine.tests.sourcing_fixtures import designed, gated, product, variant

		ball = product("7001", [variant("61", "Red"), variant("62", "Blue"), variant("63", "Green")])
		candidate = designed(gated(ball), [("D1", "Red ball", "Matched", ["61"]), ("D2", "Duck", "Gap", ["62", "63"])])
		candidate.reload()
		rows = {row.variant_id: row for row in candidate.variants}
		self.assertEqual([d.design for d in candidate.designs], ["D1", "D2"])
		self.assertEqual((gap(candidate, rows["61"]), gap(candidate, rows["62"])), (False, True))
		self.assertEqual(candidate.new_listing, 1)
		self.assertIsNone(design(candidate, "D9"))

	def test_a_card_from_before_designs_reads_its_new_listing_flag(self):
		from sales_engine.sourcing.common import gap

		candidate = frappe.get_doc({"doctype": "Sourcing Candidate", "new_listing": 1, "variants": [{"variant_id": "1"}]})
		self.assertTrue(gap(candidate, candidate.variants[0]))
		candidate.new_listing = 0
		self.assertFalse(gap(candidate, candidate.variants[0]))

	def test_count_adds_n(self):
		from sales_engine.sourcing.common import count
		from sales_engine.tests.sourcing_fixtures import new_run

		run = new_run()
		count(run, "match", "searches", 3)
		count(run, "match", "searches")
		self.assertEqual(frappe.parse_json(run.summary)["match"]["searches"], 4)
