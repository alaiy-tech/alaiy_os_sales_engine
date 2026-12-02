import copy

import frappe
from frappe.tests import IntegrationTestCase
from frappe.utils import add_days, now_datetime

from sales_engine.patches.variant_counts import execute as backfill_variants
from sales_engine.sourcing import product, pull
from sales_engine.tests.sourcing_fixtures import (
	CUSTOMER,
	FakeBuyerApi,
	Reply,
	new_run,
	no_commit,
	patched_api,
	set_up_store,
	variant,
)
from sales_engine.tests.sourcing_fixtures import product as make_product

CAT_BALL = make_product("9001", [variant("91", "Red"), variant("92", "Blue"), variant("93", "Green")])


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
		frappe.clear_document_cache("Supplier Catalogue API Settings", "Supplier Catalogue API Settings")
		frappe.clear_document_cache("Sourcing Gates", "Sourcing Gates")

	def test_pull_writes_product_data(self):
		with patched_api(FakeBuyerApi([CAT_BALL])):
			pull.run(new_run())
		candidate = frappe.get_doc("Sourcing Candidate", {"customer": CUSTOMER, "offer_id": "9001"})
		self.assertEqual(candidate.status, "Pulled")
		self.assertEqual(candidate.category, "pet-supplies")
		self.assertEqual(frappe.parse_json(candidate.product_data), CAT_BALL)
		self.assertEqual([row.variant_id for row in candidate.variants], ["91", "92", "93"])
		self.assertEqual(candidate.variants[0].stock, 50)
		blue = product.variant_values(candidate, "92")
		self.assertEqual((blue.supplier_offer_id, blue.monthly_sales, blue.images[0]), ("9001", 2400, "https://img.example.test/92.jpg"))

	def test_refresh_updates_product_data_and_stock(self):
		with patched_api(FakeBuyerApi([CAT_BALL])):
			pull.run(new_run())
		candidate = frappe.get_doc("Sourcing Candidate", {"customer": CUSTOMER, "offer_id": "9001"})
		changed = copy.deepcopy(CAT_BALL)
		changed["variants"][1].update({"stock": 7, "weight_kg": 0.4})
		with patched_api(FakeBuyerApi([changed])):
			pull.refresh(candidate)
		self.assertEqual(frappe.parse_json(candidate.product_data), changed)
		self.assertEqual(product.variant_values(candidate, "92").weight, 0.4)
		self.assertEqual([row.stock for row in candidate.variants], [50, 7, 50])

	def test_pull_sets_the_variant_count_and_refresh_updates_it(self):
		with patched_api(FakeBuyerApi([CAT_BALL])):
			pull.run(new_run())
		candidate = frappe.get_doc("Sourcing Candidate", {"customer": CUSTOMER, "offer_id": "9001"})
		self.assertEqual((candidate.variant_count, candidate.passing_variants), (3, 0))
		fewer = copy.deepcopy(CAT_BALL)
		fewer["variants"].pop()
		with patched_api(FakeBuyerApi([fewer])):
			pull.refresh(candidate)
		self.assertEqual(candidate.variant_count, 2)

	def test_pull_counts_the_variants_added_and_the_most_in_one_product(self):
		big = make_product("9002", [variant(f"94{n}", "Red") for n in range(5)])
		run = new_run()
		with patched_api(FakeBuyerApi([CAT_BALL, big])):
			pull.run(run)
		self.assertEqual({key: frappe.parse_json(run.summary)["pull"][key] for key in ("variants", "most variants")}, {"variants": 8, "most variants": 5})

	def test_the_current_product_shows_its_variant_count(self):
		run = new_run()
		with patched_api(FakeBuyerApi([CAT_BALL])):
			pull.run(run)
		self.assertEqual(frappe.db.get_value("Sourcing Run", run.name, "current_product"), "9001 Auto-rotating cat ball (3 variants)")

	def test_the_patch_backfills_the_variant_counts(self):
		with patched_api(FakeBuyerApi([CAT_BALL])):
			pull.run(new_run())
		name = frappe.db.get_value("Sourcing Candidate", {"customer": CUSTOMER, "offer_id": "9001"})
		frappe.db.set_value("Sourcing Candidate Variant", {"parent": name, "variant_id": ["in", ["91", "93"]]}, "passed", 1)
		frappe.db.set_value("Sourcing Candidate", name, {"variant_count": 0, "passing_variants": 0})
		backfill_variants()
		self.assertEqual(frappe.db.get_value("Sourcing Candidate", name, ["variant_count", "passing_variants"]), (3, 2))

	def test_a_second_pull_refreshes_not_duplicates(self):
		with patched_api(FakeBuyerApi([CAT_BALL])):
			pull.run(new_run())
			pull.run(new_run())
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
		other = make_product("9002", [variant("94", "Red")])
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

	def test_no_chosen_category_searches_every_nayaglobal_category(self):
		frappe.db.delete("Retailer Category", {"parent": CUSTOMER})
		api = FakeBuyerApi([CAT_BALL], categories=("kids-and-toys", "pet-supplies", "kitchen"))
		run = new_run()
		with patched_api(api):
			pull.run(run)
		lists = [body["category_id"] for path, body in api.calls if path == "/v1/products/list"]
		self.assertEqual(lists, ["kids-and-toys", "pet-supplies", "kitchen"])
		self.assertEqual(frappe.db.get_value("Sourcing Candidate", {"customer": CUSTOMER, "offer_id": "9001"}, "category"), "kids-and-toys")
		self.assertEqual(frappe.parse_json(run.summary)["pull"]["searched all NayaGlobal categories"], 3)

	def test_chosen_categories_are_searched_alone(self):
		api = FakeBuyerApi([CAT_BALL], categories=("kids-and-toys", "pet-supplies"))
		run = new_run()
		with patched_api(api):
			pull.run(run)
		lists = [body["category_id"] for path, body in api.calls if path == "/v1/products/list"]
		self.assertEqual(lists, ["pet-supplies"])
		self.assertNotIn("searched all NayaGlobal categories", frappe.parse_json(run.summary)["pull"])
