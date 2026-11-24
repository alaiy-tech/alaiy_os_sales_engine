import frappe
from frappe.tests import IntegrationTestCase

from sales_engine.sourcing import gates, pull
from sales_engine.tests.sourcing_fixtures import (
	CUSTOMER,
	FakeBuyerApi,
	new_run,
	no_commit,
	patched_api,
	product,
	set_up_store,
	variant,
)


def pulled(item):
	with patched_api(FakeBuyerApi([item])):
		pull.run(new_run())
	return frappe.get_doc("Sourcing Candidate", {"customer": CUSTOMER, "offer_id": item["id"]})


def gated(item):
	name = pulled(item).name
	gates.run(new_run())
	return frappe.get_doc("Sourcing Candidate", name)


def results(candidate, check_name):
	return [row for row in candidate.checks if row.check == check_name]


class TestSourcingGates(IntegrationTestCase):
	def setUp(self):
		frappe.db.savepoint("before_test")
		self.no_commit = no_commit()
		self.no_commit.start()
		set_up_store()

	def tearDown(self):
		self.no_commit.stop()
		frappe.db.rollback(save_point="before_test")
		frappe.clear_document_cache("Sales Engine Settings", "Sales Engine Settings")
		frappe.clear_document_cache("Sourcing Gates", "Sourcing Gates")

	def test_a_variant_with_no_weight_is_not_enough_data(self):
		candidate = gated(product("8001", [variant("81", "Red", weight=None)]))
		data = results(candidate, "Data")[0]
		self.assertEqual(data.result, "not enough data")
		self.assertIn("weight", data.reason)
		self.assertEqual(candidate.status, "Stopped")

	def test_chargeable_weight_uses_volume(self):
		candidate = gated(product("8002", [variant("82", "Red", weight=0.3, size=(30, 20, 10))]))
		size = results(candidate, "Size")[0]
		self.assertEqual(size.result, "fail")
		self.assertIn("1.2", size.reason)

	def test_a_blocked_term_matches_a_whole_word_only(self):
		doc = frappe.get_single("Sourcing Gates")
		doc.append("blocked_terms", {"term": "gun"})
		doc.save(ignore_permissions=True)
		blocked = gated(product("8003", [variant("83", "Black")], title="Gun bag for hunting"))
		self.assertEqual(results(blocked, "Blocked terms")[0].result, "fail")
		self.assertIn("gun", results(blocked, "Blocked terms")[0].reason)
		allowed = gated(product("8004", [variant("84", "Grey")], title="Gunmetal grey cat ball"))
		self.assertEqual(results(allowed, "Blocked terms")[0].result, "pass")

	def test_a_product_goes_on_with_its_passing_variants(self):
		candidate = gated(product("8005", [variant("85", "Red"), variant("86", "Blue", stock=10), variant("87", "Green")]))
		self.assertEqual(candidate.status, "Shortlisted")
		self.assertEqual([row.variant_id for row in candidate.variants if row.passed], ["85", "87"])

	def test_only_not_enough_data_failures_are_retried(self):
		missing = gated(product("8006", [variant("88", "Red", weight=None)]))
		self.assertEqual(missing.retry, 1)
		too_many = gated(product("8007", [variant("89", "Red")], moq=10))
		self.assertEqual(too_many.status, "Stopped")
		self.assertEqual(too_many.retry, 0)
