import asyncio
from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase

from alaiy_os_commerce.patches.v0 import nayaglobal_price_lists
from alaiy_os_commerce.tests.utils import pin_exchange_rate

from sales_engine import merchant
from sales_engine.sourcing import price
from sales_engine.tests.sourcing_fixtures import STORE, FakeBuyerApi, no_commit, patched_api, product, set_up_store, variant
from sales_engine.tests.test_sourcing_records import make_user
from sales_engine.vendor.merchant_agent import MerchantSessionState

LISTED = [
	{"brand": "Naya", "category": "pets", "dropship": True, "id": "9001", "image_url": "https://img.example.test/9001.jpg", "monthly_sales": 2400, "moq": 1, "price": {"amount": 180, "currency": "INR"}, "supplier_rating": 4.5, "title": "Cat ball", "variant_count": 2},
	{"brand": "Naya", "category": "pets", "dropship": True, "id": "9002", "image_url": "https://img.example.test/9002.jpg", "monthly_sales": 900, "moq": 2, "price": {"amount": 120, "currency": "INR"}, "supplier_rating": 4.2, "title": "Cat tunnel", "variant_count": 1},
]



def usd(variant_row, amount):
	variant_row["price"] = {"amount": amount, "currency": "usd"}
	return variant_row


DETAILS = {
	"9001": product("9001", [usd(variant("90011", "Red", weight=0.08, size=(5, 5, 5)), 2.00), usd(variant("90012", "Blue", weight=0.08, size=(5, 5, 5)), 1.00)]),
	"9002": product("9002", [usd(variant("90021", "Grey", weight=None, size=None), 1.00)]),
}


def detail(product_id):
	return DETAILS[product_id]


class TestAskSupplierSearch(IntegrationTestCase):
	def setUp(self):
		frappe.db.savepoint("before_test")
		self.no_commit = no_commit()
		self.no_commit.start()
		set_up_store()
		if not frappe.db.exists("Amazon Connection", STORE):
			frappe.get_doc({"doctype": "Amazon Connection", "name": STORE, "connection_id": STORE, "primary_marketplace": "A21TJRUUN4KGV"}).db_insert()
		nayaglobal_price_lists.execute()
		pin_exchange_rate("USD", "INR", 80)
		pin_exchange_rate("INR", "CNY", 0.1)
		self.detail = patch("alaiy_os_commerce.catalogue_api.detail", side_effect=detail)
		self.detail.start()

	def tearDown(self):
		self.detail.stop()
		frappe.set_user("Administrator")
		self.no_commit.stop()
		frappe.db.rollback(save_point="before_test")
		frappe.clear_document_cache("Sales Engine Settings", "Sales Engine Settings")
		frappe.clear_document_cache("Supplier Catalogue API Settings", "Supplier Catalogue API Settings")
		frappe.clear_document_cache("Sourcing Gates", "Sourcing Gates")

	def search(self, category_or_store, sort="monthly_sales", page=1):
		executor = merchant.build_executor(merchant.session_context("ask-search"), MerchantSessionState())
		return asyncio.run(executor.execute("search_supplier_products", {"category_or_store": category_or_store, "sort": sort, "page": page}))

	def test_search_sends_the_gates_filters(self):
		api = FakeBuyerApi(stores=["naya-pets"])
		with patched_api(api), patch("alaiy_os_commerce.catalogue_api.list_products", return_value=(LISTED, False)) as listed:
			outcome = self.search("naya-pets", "monthly_sales", 2)
		gates = frappe.get_single("Sourcing Gates")
		listed.assert_called_once_with("store_id", "naya-pets", {"max_moq": gates.max_moq, "min_supplier_rating": gates.min_supplier_rating, "price": {"min": gates.min_ng_price, "max": gates.max_ng_price}}, 2)
		for text in ("Cat ball", "180", "INR", "https://img.example.test/9001.jpg", "2400"):
			self.assertIn(text, outcome.result_text)

	def test_empty_query_lists_categories_and_stores(self):
		with patched_api(FakeBuyerApi(categories=["pet-supplies"], stores=["naya-pets"])), patch("alaiy_os_commerce.catalogue_api.list_products") as listed:
			outcome = self.search("")
		listed.assert_not_called()
		self.assertIn("pet-supplies", outcome.result_text)
		self.assertIn("naya-pets", outcome.result_text)

	def test_search_writes_nothing(self):
		tables = ("Sourcing Candidate", "Sourcing Candidate Variant", "Item", "Item Price")
		before = [frappe.db.count(table) for table in tables]
		for query in ("", "pet-supplies"):
			with patched_api(FakeBuyerApi()), patch("alaiy_os_commerce.catalogue_api.list_products", return_value=(LISTED, False)):
				self.search(query)
			self.assertEqual([frappe.db.count(table) for table in tables], before, query)

	def results(self, outcome):
		return {row["product_id"]: row for row in frappe.parse_json(outcome.result_text[outcome.result_text.index("{"):outcome.result_text.rindex("}") + 1])["products"]}

	def test_a_retailer_sees_its_own_price_from_the_lowest_sva(self):
		lowest = price.formula(frappe._dict(cost_price=1.00, currency="USD", weight=0.08, length=5, width=5, height=5))["sva"]
		frappe.set_user(make_user("Retailer"))
		with patched_api(FakeBuyerApi(stores=["naya-pets"])), patch("alaiy_os_commerce.catalogue_api.list_products", return_value=(LISTED, False)):
			outcome = self.search("naya-pets")
		rows = self.results(outcome)
		self.assertEqual(rows["9001"]["price_from_inr"], price.whole_rupees(lowest))
		self.assertEqual(rows["9001"]["price_from_inr"], 722)
		for row in rows.values():
			self.assertNotIn("price", row)
			self.assertNotIn("currency", row)
		self.assertNotIn("USD", outcome.result_text.upper().replace("PRICE_FROM_INR", ""))

	def test_a_product_with_no_weight_or_size_has_no_price(self):
		frappe.set_user(make_user("Retailer"))
		with patched_api(FakeBuyerApi(stores=["naya-pets"])), patch("alaiy_os_commerce.catalogue_api.list_products", return_value=(LISTED, False)):
			rows = self.results(self.search("naya-pets"))
		self.assertIsNone(rows["9002"]["price_from_inr"])
		self.assertEqual(rows["9002"]["price_note"], "not enough data: weight or size")

	def test_staff_also_see_the_suppliers_price(self):
		with patched_api(FakeBuyerApi(stores=["naya-pets"])), patch("alaiy_os_commerce.catalogue_api.list_products", return_value=(LISTED, False)):
			rows = self.results(self.search("naya-pets"))
		self.assertEqual((rows["9001"]["price"], rows["9001"]["currency"], rows["9001"]["price_from_inr"]), (180, "INR", 722))
