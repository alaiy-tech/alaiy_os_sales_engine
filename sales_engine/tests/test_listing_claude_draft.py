from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase

from sales_engine.listing import draft
from sales_engine.tests.sourcing_fixtures import no_commit, set_up_store
from sales_engine.tests.test_listing_draft import RED, SHARED, reply, schema, set_images, shown_gap, store_connection


class TestListingClaudeDraft(IntegrationTestCase):
	def setUp(self):
		frappe.db.savepoint("before_test")
		self.no_commit = no_commit()
		self.no_commit.start()
		set_up_store()
		store_connection()
		self.candidate = shown_gap()
		# Approving the product for listing leaves it waiting for a Claude draft (server_drafting off).
		frappe.db.set_value("Sourcing Candidate", self.candidate.name, "listing_status", "Waiting for Claude")
		self.patches = [
			patch("sales_engine.listing.copy.write", side_effect=AssertionError("no API call")),
			patch("sales_engine.listing.images.edit", side_effect=AssertionError("no image edit")),
			patch("sales_engine.sourcing.amazon.read_items", return_value=[{"asin": "B0SIM", "productTypes": [{"productType": "PET_TOY"}]}]),
			patch("alaiy_os_connector_amazon_sp_api.spapi.product_types.get_definition", return_value=schema()),
			patch("alaiy_os_connector_amazon_sp_api.spapi.listings.create_asin", side_effect=AssertionError("live")),
		]
		for p in self.patches:
			p.start()

	def tearDown(self):
		for p in self.patches:
			p.stop()
		self.no_commit.stop()
		frappe.db.rollback(save_point="before_test")
		frappe.clear_document_cache("Sales Engine Settings", "Sales Engine Settings")
		frappe.clear_document_cache("Sourcing Gates", "Sourcing Gates")

	def candidate_value(self, field):
		return frappe.db.get_value("Sourcing Candidate", self.candidate.name, field)

	def listing(self, variant_id):
		item = next(row.item for row in self.candidate.variants if row.variant_id == variant_id)
		return frappe.get_doc("Amazon Product Listing", item)

	def test_server_drafting_off_queues_nothing(self):
		frappe.db.set_single_value("Sales Engine Settings", "server_drafting", 0)
		with patch("frappe.enqueue") as enqueue:
			draft.queue(self.candidate.name)
		enqueue.assert_not_called()
		self.assertEqual(self.candidate_value("listing_status"), "Waiting for Claude")

	def test_server_drafting_on_queues_the_job(self):
		frappe.db.set_single_value("Sales Engine Settings", "server_drafting", 1)
		with patch("frappe.enqueue") as enqueue:
			draft.queue(self.candidate.name)
		enqueue.assert_called_once()
		self.assertEqual(self.candidate_value("listing_status"), "Drafting")

	def test_gather_numbers_every_photo_without_loading(self):
		set_images(self.candidate, "31", [RED, SHARED])
		with patch("sales_engine.sourcing.claude.image_bytes", side_effect=AssertionError("no download")):
			gathered = draft.gather(self.candidate, load=False)
		self.assertEqual(gathered["product"]["variants"][0]["variant_id"], "31")
		self.assertEqual(gathered["photos"][0], {"url": RED, "variants": ["31"]})

	def test_claude_draft_writes_rows_without_edits(self):
		draft.save_claude_draft(self.candidate.name, reply(verdict="Good to list", blockers=[], open_questions=["Is it BPA free?"]))
		red = self.listing("31")
		self.assertEqual(red.title, "Cat Ball Red")
		self.assertEqual(self.candidate_value("listing_status"), "Drafted")
		self.assertIn("Photo 2 needs an edit: the Chinese text", red.review_notes)
		self.assertIn("Claude: Good to list", red.review_notes)
		self.assertIn("Question: Is it BPA free?", red.review_notes)
		self.assertTrue(frappe.db.exists("Sales Engine Proposal", {"kind": "publish_listing", "sourcing_candidate": self.candidate.name}))

	def test_claude_draft_with_few_photos_flags_needs_photos(self):
		draft.save_claude_draft(self.candidate.name, reply())
		self.assertEqual(self.candidate_value("needs_photos"), 1)
		self.assertTrue(any(line.startswith("Needs photos: ") for line in self.listing("31").review_notes.splitlines()))

	def test_six_good_photos_need_none(self):
		frappe.db.set_single_value("Sales Engine Settings", "listing_max_images", 10)
		urls = [f"https://img.example.test/g{n}.jpg" for n in range(6)]
		set_images(self.candidate, "31", [RED, *urls])
		set_images(self.candidate, "32", ["https://img.example.test/32.jpg"])
		photos = [{"photo": 1, "use": "variant_main", "action": "keep"}, {"photo": 2, "use": "variant_main", "action": "keep"}]
		photos += [{"photo": n, "use": "gallery", "action": "keep"} for n in range(3, 9)]
		draft.save_claude_draft(self.candidate.name, reply(photos=photos))
		self.assertEqual(self.candidate_value("needs_photos"), 0)
		self.assertEqual(len(self.listing("31").images), 7)

	def test_a_failed_claude_draft_raises_and_leaves_status(self):
		frappe.db.set_value("Sourcing Candidate", self.candidate.name, "listing_status", "Waiting for Claude")
		with self.assertRaises(Exception):
			draft.save_claude_draft(self.candidate.name, reply(brand="Nobody"))
		self.assertEqual(self.candidate_value("listing_status"), "Waiting for Claude")

	def test_a_product_not_waiting_is_not_drafted_over(self):
		draft.save_claude_draft(self.candidate.name, reply())
		with self.assertRaises(frappe.ValidationError):
			draft.save_claude_draft(self.candidate.name, reply(title_per_variant={"31": "Second", "32": "Second"}))
		self.assertEqual(self.listing("31").title, "Cat Ball Red")
