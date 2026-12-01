import asyncio
from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase

from sales_engine import merchant
from sales_engine.tests.sourcing_fixtures import STORE, FakeBuyerApi, no_commit, patched_api, set_up_store
from sales_engine.vendor.merchant_agent import MerchantSessionState

LISTED = [
	{"brand": "Naya", "category": "pets", "dropship": True, "id": "9001", "image_url": "https://img.example.test/9001.jpg", "monthly_sales": 2400, "moq": 1, "price": {"amount": 180, "currency": "INR"}, "supplier_rating": 4.5, "title": "Cat ball", "variant_count": 2},
	{"brand": "Naya", "category": "pets", "dropship": True, "id": "9002", "image_url": "https://img.example.test/9002.jpg", "monthly_sales": 900, "moq": 2, "price": {"amount": 120, "currency": "INR"}, "supplier_rating": 4.2, "title": "Cat tunnel", "variant_count": 1},
]


class TestAskSupplierSearch(IntegrationTestCase):
	def setUp(self):
		frappe.db.savepoint("before_test")
		self.no_commit = no_commit()
		self.no_commit.start()
		set_up_store()
		if not frappe.db.exists("Amazon Connection", STORE):
			frappe.get_doc({"doctype": "Amazon Connection", "name": STORE, "connection_id": STORE, "primary_marketplace": "A21TJRUUN4KGV"}).db_insert()

	def tearDown(self):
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
		tables = ("Sourcing Candidate", "Item")
		before = [frappe.db.count(table) for table in tables]
		for query in ("", "pet-supplies"):
			with patched_api(FakeBuyerApi()), patch("alaiy_os_commerce.catalogue_api.list_products", return_value=(LISTED, False)):
				self.search(query)
			self.assertEqual([frappe.db.count(table) for table in tables], before, query)
