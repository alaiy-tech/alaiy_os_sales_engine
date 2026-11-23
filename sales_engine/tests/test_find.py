import json
from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase
from frappe.utils import add_days, today

from sales_engine import find

CUSTOMER = "_Test SE Find Retailer"
CONNECTION = "_test-se-find-connection"
KITCHEN = "_Test Kitchen"
TOYS = "_Test Toys"
GARDEN = "_Test Garden"
NODES = {KITCHEN: "1001", TOYS: "1002", GARDEN: "1003"}


def card(key, price=500, currency="INR"):
	return {
		"product_id": f"P{key}",
		"offer_id": f"O{key}",
		"sku_id": f"S{key}",
		"title": f"Product {key}",
		"product_cost": price,
		"currency": currency,
		"month_sold": 100,
		"image_url": "https://example.com/product.jpg",
	}


def browse(pages):
	def products(category_id, level=None, page_no=1, page_size=10):
		rows = pages.get(category_id, [[]])
		return {"has_more": page_no < len(rows), "products": rows[page_no - 1]}

	return patch("sales_engine.find.catalogue.products", side_effect=products)


def many(prefix, count):
	return [[card(f"{prefix}{n}") for n in range(count)]]


def candidates(category):
	return frappe.get_all("Sales Product", filters={"customer": CUSTOMER, "category": category, "status": "Candidate"}, pluck="ng_product_id", order_by="creation asc, name asc")


class TestFind(IntegrationTestCase):
	def setUp(self):
		frappe.db.savepoint("before_find_test")
		frappe.get_doc({"doctype": "Customer", "name": CUSTOMER, "customer_name": CUSTOMER}).db_insert()
		frappe.get_doc({"doctype": "Retailer Channel", "name": "_test-se-find-channel", "customer": CUSTOMER, "marketplace": "Amazon", "connection": CONNECTION}).db_insert()
		for idx, category in enumerate((KITCHEN, TOYS), 1):
			self.choose(category, idx)
			self.confirm(category)
		settings = frappe.get_single("Sales Engine Settings")
		settings.amazon_connection = CONNECTION
		settings.candidates_per_day = 6
		settings.save(ignore_permissions=True)
		limits = frappe.get_single("Sales Engine Limits")
		limits.min_ng_price = 100
		limits.max_ng_price = 900
		limits.repropose_days = 60
		limits.save(ignore_permissions=True)

	def tearDown(self):
		frappe.db.rollback(save_point="before_find_test")
		frappe.clear_document_cache("Sales Engine Settings", "Sales Engine Settings")
		frappe.clear_document_cache("Sales Engine Limits", "Sales Engine Limits")

	def choose(self, category, idx):
		frappe.get_doc({"doctype": "Retailer Category", "name": f"_test-se-{category}", "parent": CUSTOMER, "parenttype": "Customer", "parentfield": "retailer_categories", "idx": idx, "category": category}).db_insert()

	def confirm(self, category):
		frappe.get_doc({"doctype": "Sales Engine Category Map", "customer": CUSTOMER, "category": category, "ng_category_id": NODES[category], "ng_category_level": 3, "confirmed": 1}).insert(ignore_permissions=True)

	def last_run(self):
		name = frappe.get_all("Sales Engine Run", filters={"kind": "find"}, order_by="creation desc, name desc", limit=1, pluck="name")[0]
		return json.loads(frappe.db.get_value("Sales Engine Run", name, "summary"))

	def test_the_cap_is_spread_evenly_across_categories(self):
		with browse({"1001": many("K", 10), "1002": many("T", 10)}):
			find.run()
		self.assertEqual(len(candidates(KITCHEN)), 3)
		self.assertEqual(len(candidates(TOYS)), 3)

	def test_an_uneven_cap_gives_the_extra_to_the_first_category(self):
		settings = frappe.get_single("Sales Engine Settings")
		settings.candidates_per_day = 5
		settings.save(ignore_permissions=True)
		with browse({"1001": many("K", 10), "1002": many("T", 10)}):
			find.run()
		self.assertEqual(len(candidates(KITCHEN)), 3)
		self.assertEqual(len(candidates(TOYS)), 2)

	def test_best_sellers_are_taken_first_across_pages(self):
		pages = [[card("K0"), card("K1")], [card("K2"), card("K3")]]
		with browse({"1001": pages, "1002": [[]]}):
			find.run()
		self.assertEqual(sorted(candidates(KITCHEN)), ["PK0", "PK1", "PK2"])

	def test_a_candidate_keeps_its_nayaglobal_details(self):
		with browse({"1001": [[card("K0", price=450)]], "1002": [[]]}):
			find.run()
		doc = frappe.get_doc("Sales Product", {"ng_product_id": "PK0"})
		self.assertEqual((doc.status, doc.ng_variant_id, doc.ng_title, doc.ng_price, doc.ng_month_sold, doc.source_path), ("Candidate", "SK0", "Product K0", 450, 100, "Supply-led"))
		self.assertEqual(str(doc.candidate_on), today())

	def test_a_single_sku_product_uses_its_product_id_as_the_variant(self):
		flat = card("K0")
		flat["sku_id"] = None
		with browse({"1001": [[flat]], "1002": [[]]}):
			find.run()
		self.assertEqual(frappe.db.get_value("Sales Product", {"ng_product_id": "PK0"}, "ng_variant_id"), "PK0")

	def test_prices_outside_the_limits_are_filtered(self):
		rows = [[card("LOW", price=99), card("OK1", price=100), card("OK2", price=900), card("HIGH", price=901)]]
		with browse({"1001": rows, "1002": [[]]}):
			summary = find.run()
		self.assertEqual(sorted(candidates(KITCHEN)), ["POK1", "POK2"])
		self.assertEqual(summary["categories"][KITCHEN]["filtered"], 2)

	def test_a_price_that_is_not_in_rupees_is_filtered(self):
		with browse({"1001": [[card("USD", price=500, currency="usd"), card("INR", price=500, currency="inr")]], "1002": [[]]}):
			find.run()
		self.assertEqual(candidates(KITCHEN), ["PINR"])

	def test_a_product_without_a_price_is_filtered(self):
		with browse({"1001": [[card("NONE", price=None)]], "1002": [[]]}):
			summary = find.run()
		self.assertEqual(candidates(KITCHEN), [])
		self.assertEqual(summary["categories"][KITCHEN]["filtered"], 1)

	def test_a_zero_minimum_price_is_a_real_limit(self):
		limits = frappe.get_single("Sales Engine Limits")
		limits.min_ng_price = 0
		limits.save(ignore_permissions=True)
		with browse({"1001": [[card("K0", price=50)]], "1002": [[]]}):
			summary = find.run()
		self.assertNotIn("stopped", summary)
		self.assertEqual(candidates(KITCHEN), ["PK0"])

	def test_an_existing_sales_product_is_skipped(self):
		with browse({"1001": [[card("K0")]], "1002": [[]]}):
			find.run()
			summary = find.run()
		self.assertEqual(candidates(KITCHEN), ["PK0"])
		self.assertEqual(summary["categories"][KITCHEN]["existing"], 1)

	def test_a_product_rejected_last_week_is_skipped(self):
		self.make_rejected("PK0", "SK0", days_ago=7)
		with browse({"1001": [[card("K0")]], "1002": [[]]}):
			summary = find.run()
		self.assertEqual(candidates(KITCHEN), [])
		self.assertEqual(summary["categories"][KITCHEN]["existing"], 1)

	def test_a_product_rejected_longer_ago_than_the_limit_comes_back(self):
		name = self.make_rejected("PK0", "SK0", days_ago=61)
		with browse({"1001": [[card("K0")]], "1002": [[]]}):
			summary = find.run()
		doc = frappe.get_doc("Sales Product", name)
		self.assertEqual((doc.status, str(doc.candidate_on), doc.rejected_on), ("Candidate", today(), None))
		self.assertEqual(summary["categories"][KITCHEN]["added"], 1)
		self.assertEqual(frappe.db.count("Sales Product", {"ng_product_id": "PK0"}), 1)

	def make_rejected(self, product_id, variant_id, days_ago):
		doc = frappe.get_doc({"doctype": "Sales Product", "status": "Rejected", "customer": CUSTOMER, "category": KITCHEN, "ng_product_id": product_id, "ng_variant_id": variant_id}).insert(ignore_permissions=True)
		frappe.db.set_value("Sales Product", doc.name, "rejected_on", add_days(today(), -days_ago))
		return doc.name

	def test_rejecting_a_product_records_the_date(self):
		doc = frappe.get_doc({"doctype": "Sales Product", "status": "Candidate", "customer": CUSTOMER, "category": KITCHEN, "ng_product_id": "PX", "ng_variant_id": "SX"}).insert(ignore_permissions=True)
		doc.status = "Rejected"
		doc.save(ignore_permissions=True)
		self.assertEqual(str(frappe.db.get_value("Sales Product", doc.name, "rejected_on")), today())

	def test_only_a_candidate_may_lack_a_supplier_product(self):
		doc = frappe.get_doc({"doctype": "Sales Product", "status": "Proposed", "ng_product_id": "PX", "ng_variant_id": "SX"})
		self.assertRaises(frappe.ValidationError, doc.insert, ignore_permissions=True)

	def test_a_later_run_the_same_day_only_fills_what_is_left(self):
		with browse({"1001": [[card("K0")]], "1002": [[]]}):
			find.run()
		with browse({"1001": many("K", 10), "1002": [[]]}):
			summary = find.run()
		self.assertEqual(len(candidates(KITCHEN)), 3)
		self.assertEqual(summary["categories"][KITCHEN]["added"], 2)

	def test_a_full_category_is_not_read_again_today(self):
		with browse({"1001": many("K", 10), "1002": many("T", 10)}):
			find.run()
		with browse({"1001": many("K", 10), "1002": many("T", 10)}) as products:
			find.run()
		products.assert_not_called()

	def test_an_unconfirmed_category_is_not_searched(self):
		self.choose(GARDEN, 3)
		frappe.get_doc({"doctype": "Sales Engine Category Map", "customer": CUSTOMER, "category": GARDEN, "ng_category_id": NODES[GARDEN], "ng_category_level": 3}).insert(ignore_permissions=True)
		with browse({"1001": many("K", 10), "1002": many("T", 10), "1003": many("G", 10)}) as products:
			summary = find.run()
		self.assertNotIn("1003", [call.args[0] for call in products.call_args_list])
		self.assertEqual(summary["categories"][GARDEN]["skipped"], "not confirmed")

	def test_a_confirmed_category_without_a_nayaglobal_id_is_reported(self):
		self.choose(GARDEN, 3)
		frappe.get_doc({"doctype": "Sales Engine Category Map", "customer": CUSTOMER, "category": GARDEN, "confirmed": 1}).insert(ignore_permissions=True)
		with browse({"1001": many("K", 10), "1002": many("T", 10)}):
			summary = find.run()
		self.assertEqual(summary["categories"][GARDEN]["skipped"], "not set: ng_category_id")

	def test_an_empty_field_stops_the_run_and_says_which(self):
		for doctype, field in (("Sales Engine Settings", "candidates_per_day"), ("Sales Engine Limits", "min_ng_price"), ("Sales Engine Limits", "max_ng_price"), ("Sales Engine Limits", "repropose_days")):
			doc = frappe.get_single(doctype)
			kept = doc.get(field)
			doc.set(field, None)
			doc.save(ignore_permissions=True)
			with browse({"1001": many("K", 10)}) as products:
				summary = find.run()
			products.assert_not_called()
			self.assertEqual(summary["stopped"], f"not set: {field}")
			self.assertEqual(self.last_run()["stopped"], f"not set: {field}")
			doc = frappe.get_single(doctype)
			doc.set(field, kept)
			doc.save(ignore_permissions=True)

	def test_a_connection_no_retailer_owns_stops_the_run(self):
		frappe.db.delete("Retailer Channel", {"connection": CONNECTION})
		with browse({}) as products:
			summary = find.run()
		products.assert_not_called()
		self.assertIn(CONNECTION, summary["stopped"])

	def test_a_failed_category_does_not_stop_the_others(self):
		def products(category_id, level=None, page_no=1, page_size=10):
			if category_id == "1001":
				return {"error": "NayaGlobal did not answer.", "code": "error"}
			return {"has_more": False, "products": [card("T0")]}

		with patch("sales_engine.find.catalogue.products", side_effect=products):
			summary = find.run()
		self.assertEqual(candidates(TOYS), ["PT0"])
		self.assertEqual(summary["categories"][KITCHEN]["error"], "NayaGlobal did not answer.")
		self.assertEqual(summary["errors"], [f"{KITCHEN}: NayaGlobal did not answer."])

	def test_the_demand_path_reports_off_and_spends_no_keepa_tokens(self):
		with browse({"1001": many("K", 1), "1002": [[]]}), patch("alaiy_os_connector_keepa.keepa.trend_radar.scan") as scan:
			summary = find.run()
		scan.assert_not_called()
		self.assertTrue(summary["demand_path"].startswith("off"))

	def test_the_run_records_counts_per_category(self):
		with browse({"1001": [[card("K0"), card("BAD", price=1)]], "1002": [[card("T0")]]}):
			find.run()
		run = self.last_run()
		self.assertEqual(run["categories"][KITCHEN], {"share": 3, "added": 1, "existing": 0, "filtered": 1})
		self.assertEqual(run["categories"][TOYS], {"share": 3, "added": 1, "existing": 0, "filtered": 0})
		self.assertEqual(run["added"], 2)
