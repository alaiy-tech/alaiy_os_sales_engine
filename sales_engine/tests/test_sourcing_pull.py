import frappe
from frappe.tests import IntegrationTestCase
from frappe.utils import add_days, now_datetime

from sales_engine.sourcing import nayaglobal, pull
from sales_engine.tests.sourcing_fixtures import (
	CUSTOMER,
	SUPPLIER,
	FakeBuyerApi,
	Reply,
	new_run,
	no_commit,
	patched_api,
	product,
	set_up_store,
	variant,
)

CAT_BALL = product("9001", [variant("91", "Red"), variant("92", "Blue"), variant("93", "Green")])


class TestSourcingPull(IntegrationTestCase):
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

	def test_a_429_waits_and_retries(self):
		api = FakeBuyerApi()
		api.queued = [Reply(429, {"success": False}, {"Retry-After": "0"})]
		with patched_api(api):
			self.assertEqual(nayaglobal.categories(), ["pet-supplies"])
		self.assertEqual([path for path, _ in api.calls], ["/v1/categories", "/v1/categories"])

	def test_an_api_error_names_its_code(self):
		api = FakeBuyerApi()
		api.queued = [Reply(401, {"success": False, "error": {"code": "BAD_KEY", "message": "no"}})]
		with patched_api(api), self.assertRaises(frappe.ValidationError) as caught:
			nayaglobal.categories()
		self.assertIn("BAD_KEY", str(caught.exception))

	def test_pull_writes_one_supplier_product_per_variant(self):
		with patched_api(FakeBuyerApi([CAT_BALL])):
			pull.run(new_run())
		names = sorted(frappe.get_all("Supplier Product", {"supplier": SUPPLIER, "supplier_offer_id": "9001"}, pluck="name"))
		self.assertEqual(names, [f"{SUPPLIER}-91", f"{SUPPLIER}-92", f"{SUPPLIER}-93"])
		self.assertEqual(frappe.db.get_value("Supplier Product", f"{SUPPLIER}-91", "monthly_sales"), 2400)
		self.assertFalse(frappe.db.get_value("Supplier Product", f"{SUPPLIER}-91", "supplier_stock"))
		candidate = frappe.get_doc("Sourcing Candidate", {"customer": CUSTOMER, "offer_id": "9001"})
		self.assertEqual(candidate.status, "Pulled")
		self.assertEqual(candidate.category, "pet-supplies")
		self.assertEqual([row.supplier_product for row in candidate.variants], [f"{SUPPLIER}-91", f"{SUPPLIER}-92", f"{SUPPLIER}-93"])
		self.assertEqual(candidate.variants[0].stock, 50)

	def test_a_second_pull_refreshes_not_duplicates(self):
		with patched_api(FakeBuyerApi([CAT_BALL])):
			pull.run(new_run())
			pull.run(new_run())
		self.assertEqual(frappe.db.count("Supplier Product", {"supplier": SUPPLIER, "supplier_offer_id": "9001"}), 3)
		self.assertEqual(frappe.db.count("Sourcing Candidate", {"customer": CUSTOMER, "offer_id": "9001"}), 1)

	def test_an_unknown_category_is_reported(self):
		frappe.db.set_value("Retailer Category", {"parent": CUSTOMER}, "category", "not-a-slug")
		api = FakeBuyerApi([CAT_BALL])
		run = new_run()
		with patched_api(api):
			pull.run(run)
		self.assertEqual(frappe.parse_json(run.summary)["pull"]["unknown category"], 1)
		self.assertIn("not-a-slug", run.errors)
		self.assertNotIn("/v1/products/list", [path for path, _ in api.calls])

	def test_a_rejected_product_comes_back_after_the_reshow_period(self):
		with patched_api(FakeBuyerApi([CAT_BALL])):
			pull.run(new_run())
			old = frappe.get_doc("Sourcing Candidate", {"customer": CUSTOMER, "offer_id": "9001"})
			frappe.db.set_value("Sourcing Candidate", old.name, {"status": "Rejected", "modified": now_datetime()}, update_modified=False)
			pull.run(new_run())
			self.assertEqual(frappe.db.count("Sourcing Candidate", {"customer": CUSTOMER, "offer_id": "9001"}), 1)
			frappe.db.set_value("Sourcing Candidate", old.name, "modified", add_days(now_datetime(), -31), update_modified=False)
			pull.run(new_run())
		self.assertEqual(frappe.db.count("Sourcing Candidate", {"customer": CUSTOMER, "offer_id": "9001"}), 2)

	def test_a_failed_detail_call_skips_only_that_product(self):
		other = product("9002", [variant("94", "Red")])
		api = FakeBuyerApi([CAT_BALL, other])
		real = api.__call__

		def flaky(method, url, headers=None, json=None, timeout=None):
			if url.endswith("/v1/products/detail") and json["product_id"] == "9001":
				return Reply(500, {"success": False, "error": {"code": "INTERNAL", "message": "down"}})
			return real(method, url, headers=headers, json=json, timeout=timeout)

		run = new_run()
		with patched_api(flaky):
			pull.run(run)
		self.assertFalse(frappe.db.exists("Sourcing Candidate", {"customer": CUSTOMER, "offer_id": "9001"}))
		self.assertTrue(frappe.db.exists("Sourcing Candidate", {"customer": CUSTOMER, "offer_id": "9002"}))
		self.assertIn("INTERNAL", run.errors)

	def test_a_store_id_is_pulled_by_store(self):
		frappe.db.set_value("Retailer Category", {"parent": CUSTOMER}, "category", "naya-pets")
		api = FakeBuyerApi([CAT_BALL], categories=("kids-and-toys",), stores=("naya-pets",))
		with patched_api(api):
			pull.run(new_run())
		lists = [body for path, body in api.calls if path == "/v1/products/list"]
		self.assertEqual((lists[0].get("store_id"), lists[0].get("category_id")), ("naya-pets", None))
		self.assertEqual(frappe.db.get_value("Sourcing Candidate", {"customer": CUSTOMER, "offer_id": "9001"}, "category"), "naya-pets")
