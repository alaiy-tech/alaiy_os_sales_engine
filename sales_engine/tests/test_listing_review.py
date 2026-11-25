from unittest.mock import patch

import frappe
from alaiy_os_commerce.permissions import set_role_permissions
from alaiy_os_commerce.tests.test_catalogue import make_retailer_user
from alaiy_os_connector_amazon_sp_api.spapi import listings
from frappe.tests import IntegrationTestCase

from sales_engine.listing import review
from sales_engine.tests.sourcing_fixtures import CUSTOMER, STORE, no_commit, set_single, set_up_store
from sales_engine.tests.test_listing_draft import approved_gap, store_connection

USER = "_test_listing_review@example.com"
READY = {"ready": True, "blockers": [], "attributes": {"item_name": []}, "required": [], "suggested_extra_attributes": None}


class TestListingReview(IntegrationTestCase):
	def setUp(self):
		frappe.db.savepoint("before_test")
		self.no_commit = no_commit()
		self.no_commit.start()
		set_up_store()
		store_connection()
		set_role_permissions()
		make_retailer_user(USER, CUSTOMER)
		self.candidate = approved_gap()
		self.sku = next(row.item for row in self.candidate.variants if row.variant_id == "31")
		listings.draft_listing(
			self.sku, title="Cat Ball Red", description="A ball.", price=649, quantity=30, product=self.sku,
			bullet_points=["ONE - a"], keywords=["kitten toy"],
			images=[{"url": "/files/e1.png", "is_main": 1}, {"url": "https://img.example.test/3001.jpg"}],
			connection=STORE, ignore_permissions=True,
		)
		frappe.db.set_value("Amazon Product Listing", self.sku, "review_notes", "Material not given\nProduct type from similar ASIN B0SIM")
		self.live = patch("alaiy_os_connector_amazon_sp_api.spapi.listings.create_asin", return_value={"action": "submitted"})
		self.create_asin = self.live.start()
		frappe.set_user(USER)

	def tearDown(self):
		frappe.set_user("Administrator")
		self.live.stop()
		self.no_commit.stop()
		frappe.db.rollback(save_point="before_test")
		frappe.clear_document_cache("Sales Engine Settings", "Sales Engine Settings")
		frappe.clear_document_cache("Sourcing Gates", "Sourcing Gates")

	def test_get_draft_returns_copy_and_notes(self):
		draft = review.get_draft(self.sku)
		self.assertEqual((draft["title"], draft["bullets"], draft["keywords"]), ("Cat Ball Red", ["ONE - a"], ["kitten toy"]))
		self.assertEqual(draft["review_notes"], ["Material not given", "Product type from similar ASIN B0SIM"])
		self.assertEqual([image["is_main"] for image in draft["images"]], [1, 0])
		self.assertEqual((draft["listing_status"], draft["listing_error"]), ("Drafting", None))

	def test_save_draft_writes_back(self):
		draft = review.save_draft(self.sku, "Round Cat Ball", ["A - 1", "B - 2", "C - 3", "D - 4", "E - 5"], "New text.", ["kitten ball"])
		self.assertEqual((draft["title"], len(draft["bullets"]), draft["keywords"]), ("Round Cat Ball", 5, ["kitten ball"]))
		self.assertEqual(frappe.db.get_value("Amazon Product Listing", self.sku, "description"), "New text.")

	def test_other_retailers_sku_is_refused(self):
		frappe.set_user("Administrator")
		frappe.db.set_value("Amazon Product Listing", self.sku, "connection", None)
		frappe.set_user(USER)
		self.assertRaises(frappe.PermissionError, review.get_draft, self.sku)
		self.assertRaises(frappe.PermissionError, review.create, self.sku)

	def test_unknown_sku_is_refused(self):
		self.assertRaises(frappe.PermissionError, review.get_draft, "NOPE-1")

	def test_row_with_asin_is_not_a_draft(self):
		frappe.set_user("Administrator")
		frappe.db.set_value("Amazon Product Listing", self.sku, "asin", "B0LIVE")
		frappe.set_user(USER)
		self.assertRaises(frappe.PermissionError, review.save_draft, self.sku, "x", [], "", [])

	def test_create_refuses_when_live_writes_off(self):
		set_single("Sales Engine Settings", {"live_writes": 0})
		with self.assertRaisesRegex(frappe.ValidationError, "Live writes are off on this site."):
			review.create(self.sku)
		self.create_asin.assert_not_called()

	def test_create_refuses_with_blockers(self):
		set_single("Sales Engine Settings", {"live_writes": 1})
		blocked = {**READY, "ready": False, "blockers": ["No product identifier and no brand."]}
		with patch("alaiy_os_connector_amazon_sp_api.spapi.listings.preview_asin_creation", return_value=blocked):
			with self.assertRaisesRegex(frappe.ValidationError, "No product identifier and no brand."):
				review.create(self.sku)
		self.create_asin.assert_not_called()

	def test_create_refuses_without_a_main_photo(self):
		set_single("Sales Engine Settings", {"live_writes": 1})
		frappe.db.set_value("Amazon Listing Image", {"parent": self.sku}, "is_main", 0)
		with patch("alaiy_os_connector_amazon_sp_api.spapi.listings.preview_asin_creation", return_value=READY):
			with self.assertRaisesRegex(frappe.ValidationError, "main photo"):
				review.create(self.sku)
		self.create_asin.assert_not_called()

	def test_create_calls_connector_when_ready(self):
		set_single("Sales Engine Settings", {"live_writes": 1})
		with patch("alaiy_os_connector_amazon_sp_api.spapi.listings.preview_asin_creation", return_value=READY):
			self.assertEqual(review.create(self.sku), {"action": "submitted"})
		self.create_asin.assert_called_once()
		self.assertEqual(self.create_asin.call_args.args[0], self.sku)

	def test_preview_create_returns_the_connector_preview(self):
		with patch("alaiy_os_connector_amazon_sp_api.spapi.listings.preview_asin_creation", return_value=READY) as preview:
			self.assertTrue(review.preview_create(self.sku)["ready"])
		self.assertEqual(preview.call_args.args[0], self.sku)

	def test_redraft_queues_the_job(self):
		with patch("sales_engine.listing.review.frappe.enqueue") as enqueue:
			self.assertEqual(review.redraft(self.sku), {"queued": True})
		self.assertEqual(enqueue.call_args.args[0], "sales_engine.listing.draft.run")
		self.assertEqual(enqueue.call_args.kwargs["candidate"], self.candidate.name)
		self.assertEqual((enqueue.call_args.kwargs["job_id"], enqueue.call_args.kwargs["deduplicate"]), (f"listing-draft-{self.candidate.name}", True))
		self.assertEqual(frappe.db.get_value("Sourcing Candidate", self.candidate.name, "listing_status"), "Drafting")

	def test_preview_reports_a_missing_main_photo(self):
		frappe.db.set_value("Amazon Listing Image", {"parent": self.sku}, "is_main", 0)
		with patch("alaiy_os_connector_amazon_sp_api.spapi.listings.preview_asin_creation", return_value=dict(READY, blockers=[])):
			preview = review.preview_create(self.sku)
		self.assertFalse(preview["ready"])
		self.assertIn("no main photo", preview["blockers"][0])

	def test_save_draft_splits_long_keywords(self):
		words = " ".join(["kitten"] * 40)
		draft = review.save_draft(self.sku, "Cat Ball", ["A - 1"], "Text.", [words])
		self.assertTrue(all(len(k) <= 140 for k in draft["keywords"]))
		self.assertEqual(" ".join(draft["keywords"]), words)
