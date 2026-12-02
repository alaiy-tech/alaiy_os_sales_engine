import frappe
from frappe.tests import IntegrationTestCase

from sales_engine.sourcing import gates
from sales_engine.sourcing import run as nightly_run
from sales_engine.tests.sourcing_fixtures import FakeBuyerApi, gated, pulled, new_run, no_commit, patched_api, product, set_up_store, variant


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
		frappe.clear_document_cache("Supplier Catalogue API Settings", "Supplier Catalogue API Settings")
		frappe.clear_document_cache("Sourcing Gates", "Sourcing Gates")

	def test_a_variant_with_no_weight_is_not_enough_data(self):
		candidate = gated(product("8001", [variant("81", "Red", weight=None, size=None)]))
		data = results(candidate, "Data")[0]
		self.assertEqual(data.result, "not enough data")
		self.assertIn("weight", data.reason)
		self.assertEqual(candidate.status, "Stopped")

	def test_a_variant_with_a_size_but_no_weight_is_judged_on_its_volume(self):
		light = gated(product("8012", [variant("72", "Red", weight=None, size=(20, 10, 5))]))
		self.assertEqual((light.status, results(light, "Data")[0].result), ("Shortlisted", "pass"))
		self.assertEqual(results(light, "Size")[0].reason, "chargeable weight 0.2 kg")
		bulky = gated(product("8013", [variant("73", "Red", weight=None, size=(30, 20, 10))]))
		self.assertEqual(results(bulky, "Size")[0].reason, "chargeable weight 1.2 kg is above 1.0 kg")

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

	def test_gates_update_the_passing_variants_and_count_them(self):
		item = product("8006", [variant("88", "Red"), variant("89", "Blue", stock=10), variant("90", "Green")])
		name = pulled(item).name
		self.assertEqual(frappe.db.get_value("Sourcing Candidate", name, ["variant_count", "passing_variants"]), (3, 0))
		run = new_run()
		gates.run(run)
		self.assertEqual(frappe.db.get_value("Sourcing Candidate", name, ["variant_count", "passing_variants"]), (3, 2))
		self.assertEqual(frappe.parse_json(run.summary)["gates"]["variants passed"], 2)

	def test_a_product_goes_on_with_its_passing_variants(self):
		candidate = gated(product("8005", [variant("85", "Red"), variant("86", "Blue", stock=10), variant("87", "Green")]))
		self.assertEqual(candidate.status, "Shortlisted")
		self.assertEqual([row.variant_id for row in candidate.variants if row.passed], ["85", "87"])

	def test_only_not_enough_data_failures_are_retried(self):
		missing = gated(product("8006", [variant("88", "Red", weight=None, size=None)]))
		self.assertEqual(missing.retry, 1)
		too_many = gated(product("8007", [variant("89", "Red")], moq=10))
		self.assertEqual(too_many.status, "Stopped")
		self.assertEqual(too_many.retry, 0)

	def test_a_null_stock_is_not_enough_data(self):
		candidate = gated(product("8008", [variant("80", "Red", stock=None)]))
		self.assertIn("stock", frappe.parse_json(candidate.variants[0].missing))
		self.assertEqual(results(candidate, "Stock")[0].result, "not enough data")
		self.assertEqual((candidate.status, candidate.retry), ("Stopped", 1))

	def test_stock_is_not_checked_when_the_admin_turns_it_off(self):
		from sales_engine.tests.sourcing_fixtures import set_single

		set_single("Sourcing Gates", {"require_stock": 0})
		candidate = gated(product("8009", [variant("79", "Red", stock=None)]))
		stock = results(candidate, "Stock")[0]
		self.assertEqual((stock.result, stock.reason), ("not checked", "not checked: NayaGlobal gives no stock"))
		self.assertEqual((candidate.status, candidate.variants[0].passed), ("Shortlisted", 1))

	def test_without_a_size_the_weight_alone_is_checked(self):
		from sales_engine.tests.sourcing_fixtures import set_single

		set_single("Sourcing Gates", {"require_size": 0})
		candidate = gated(product("8010", [variant("70", "Red", weight=0.3, size=None)]))
		self.assertEqual(results(candidate, "Data")[0].result, "pass")
		size = results(candidate, "Size")[0]
		self.assertEqual(size.result, "pass")
		self.assertIn("size not given: checked on weight only", size.reason)
		self.assertEqual(candidate.status, "Shortlisted")

	def test_a_missing_size_stops_when_required(self):
		candidate = gated(product("8011", [variant("71", "Red", weight=0.3, size=None)]))
		self.assertEqual(results(candidate, "Size")[0].result, "not enough data")

	def test_only_blocked_brands_fail(self):
		doc = frappe.get_single("Sourcing Gates")
		doc.append("blocked_brands", {"brand": "Tupperware"})
		doc.save(ignore_permissions=True)
		generic = gated(product("8012", [variant("72", "Red")], brand="Generic"))
		self.assertEqual(results(generic, "Brand")[0].result, "pass")
		famous = gated(product("8013", [variant("73", "Red")], brand="tupperware"))
		self.assertEqual(results(famous, "Brand")[0].result, "fail")

	def test_a_variant_no_longer_offered_fails_and_the_others_carry_on(self):
		stale = gated(product("8020", [variant("74", "Red", weight=None, size=None), variant("75", "Blue", weight=None, size=None)]))
		self.assertEqual((stale.status, stale.retry), ("Stopped", 1))
		with patched_api(FakeBuyerApi([product("8020", [variant("74", "Red")])])):
			nightly_run.retry_stopped(new_run())
		run = new_run()
		gates.run(run)
		candidate = frappe.get_doc("Sourcing Candidate", stale.name)
		rows = {row.variant_id: row for row in candidate.variants}
		self.assertEqual((candidate.status, rows["74"].passed, rows["75"].passed), ("Shortlisted", 1, 0))
		self.assertEqual([(c.result, c.reason) for c in candidate.checks if c.variant_id == "75"], [("fail", "variant 75 is no longer offered by NayaGlobal")])
		self.assertFalse(run.errors)

	def test_a_product_whose_only_variant_is_no_longer_offered_is_not_retried(self):
		stale = gated(product("8021", [variant("76", "Red", weight=None, size=None)]))
		with patched_api(FakeBuyerApi([product("8021", [variant("77", "Blue")])])):
			nightly_run.retry_stopped(new_run())
		gates.run(new_run())
		candidate = frappe.get_doc("Sourcing Candidate", stale.name)
		self.assertEqual((candidate.status, candidate.retry, candidate.stop_reason), ("Stopped", 0, "76: variant 76 is no longer offered by NayaGlobal"))

	def test_a_candidate_pulled_before_live_search_is_stopped_with_the_reason(self):
		from sales_engine.tests.sourcing_fixtures import CUSTOMER

		old = frappe.get_doc({"doctype": "Sourcing Candidate", "customer": CUSTOMER, "offer_id": "7901", "status": "Pulled", "variants": [{"variant_id": "79011"}]}).insert(ignore_permissions=True)
		gates.run(new_run())
		stopped = frappe.db.get_value("Sourcing Candidate", old.name, ["status", "stop_reason", "stopped_step", "retry"])
		self.assertEqual(stopped, ("Stopped", "no NayaGlobal data; pulled before live search", "gates", 0))
