import frappe
from frappe.tests import IntegrationTestCase

from sales_engine import api


class TestGatesApi(IntegrationTestCase):
	def setUp(self):
		frappe.db.savepoint("before_test")
		frappe.set_user("Administrator")

	def tearDown(self):
		frappe.set_user("Administrator")
		frappe.db.rollback(save_point="before_test")
		frappe.clear_document_cache("Sourcing Gates", "Sourcing Gates")

	def test_save_gates_adds_blocked_term(self):
		terms = api.gates()["blocked_terms"]
		saved = api.save_gates({"blocked_terms": [*terms, "battery"], "min_monthly_sold": 40})
		self.assertIn("battery", saved["blocked_terms"])
		self.assertIn("battery", api.gates()["blocked_terms"])
		self.assertEqual(api.gates()["min_monthly_sold"], 40)

	def test_save_gates_rejects_unknown(self):
		with self.assertRaises(frappe.ValidationError):
			api.save_gates({"nope": 1})

	def test_save_gates_is_staff_only(self):
		frappe.set_user("Guest")
		with self.assertRaises(frappe.PermissionError):
			api.save_gates({"min_monthly_sold": 1})
