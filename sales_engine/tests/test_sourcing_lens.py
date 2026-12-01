from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase
from frappe.utils.password import remove_encrypted_password

from sales_engine.sourcing import lens
from sales_engine.sourcing.common import NotSet
from sales_engine.tests.sourcing_fixtures import no_commit, set_up_store

PHOTO = "https://img.example.test/61.jpg"


class Answer:
	def __init__(self, status, payload):
		self.status_code = status
		self._payload = payload

	def json(self):
		return self._payload


class TestSourcingLens(IntegrationTestCase):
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

	def searched(self, payload, status=200):
		with patch("sales_engine.sourcing.lens.requests.get", return_value=Answer(status, payload)) as self.get:
			return lens.search(PHOTO)

	def test_only_amazon_in_product_pages_count(self):
		reply = {"visual_matches": [
			{"link": "https://www.amazon.in/-/hi/MERISHOPP/dp/B0DVZ4QZP3?th=1", "title": "Chick", "thumbnail": "https://t/1.jpg"},
			{"link": "https://www.amazon.in/gp/product/B0DNQGYWP3/ref=x", "title": "Chick 2", "image": "https://i/2.jpg"},
			{"link": "https://www.amazon.in/dp/B0DVZ4QZP3", "title": "Again"},
			{"link": "https://www.amazon.com/dp/B0CTQ1CFDL", "title": "US"},
			{"link": "https://www.flipkart.com/x/p/itm1", "title": "Other"},
		]}
		found = self.searched(reply)
		self.assertEqual(
			[(r["asin"], r["title"], r["image_url"], r["found_by"]) for r in found],
			[("B0DVZ4QZP3", "Chick", "https://t/1.jpg", PHOTO), ("B0DNQGYWP3", "Chick 2", "https://i/2.jpg", PHOTO)],
		)
		params = self.get.call_args.kwargs["params"]
		self.assertEqual((params["engine"], params["url"], params["country"], params["hl"], params["api_key"]), ("google_lens", PHOTO, "in", "en", "serp-test"))

	def test_used_up_searches_raise_searches_used_up(self):
		self.assertRaises(lens.SearchesUsedUp, self.searched, {"error": "Your account has run out of searches."})

	def test_no_lens_results_is_an_empty_list(self):
		self.assertEqual(self.searched({"error": "Google Lens hasn't returned any results for this query."}), [])

	def test_another_error_is_retried_once_then_raised(self):
		with patch("sales_engine.sourcing.lens.requests.get", return_value=Answer(500, {"error": "boom"})) as get:
			self.assertRaisesRegex(ValueError, "SerpApi: boom", lens.search, PHOTO)
		self.assertEqual(get.call_count, 2)

	def test_a_missing_key_is_not_set(self):
		remove_encrypted_password("Sales Engine Settings", "Sales Engine Settings", "serpapi_api_key")
		self.assertRaisesRegex(NotSet, "serpapi_api_key", lens.search, PHOTO)
