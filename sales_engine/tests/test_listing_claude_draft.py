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
		# Approving the product for listing leaves it waiting for a Claude draft.
		frappe.db.set_value("Sourcing Candidate", self.candidate.name, "listing_status", "Waiting for Claude")
		self.patches = [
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
		if hasattr(frappe.local, "claude_routine_asked"):
			del frappe.local.claude_routine_asked
		frappe.db.after_commit.reset()
		frappe.db.after_rollback.reset()
		frappe.clear_document_cache("Sales Engine Settings", "Sales Engine Settings")
		frappe.clear_document_cache("Sourcing Gates", "Sourcing Gates")

	def candidate_value(self, field):
		return frappe.db.get_value("Sourcing Candidate", self.candidate.name, field)

	def listing(self, variant_id):
		item = next(row.item for row in self.candidate.variants if row.variant_id == variant_id)
		return frappe.get_doc("Amazon Product Listing", item)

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
		run = frappe.parse_json(self.candidate_value("listing_runs"))[-1]
		plans = {url: asked for sku_log in run["skus"].values() for url, asked in (sku_log.get("photo_plan") or {}).items()}
		kept = {image.image_url for sku in run["skus"] for image in frappe.get_doc("Amazon Product Listing", sku).images}
		self.assertIn("Remove: the Chinese text", " ".join(plans.values()))
		self.assertTrue(set(plans) <= kept)
		self.assertIn("Claude: Good to list", red.review_notes)
		self.assertIn("Question: Is it BPA free?", red.review_notes)
		self.assertTrue(frappe.db.exists("Sales Engine Proposal", {"kind": "publish_listing", "sourcing_candidate": self.candidate.name}))

	def test_a_reply_in_another_shape_is_saved_whole(self):
		photos = [{"n": 1, "role": "main", "action": "use"}, {"n": 2, "role": "main", "action": "use"}, {"n": 3, "action": "clean", "note": "Chinese text"}]
		changes = {"needs_review": True, "notes": "Blades look metal.", "keywords": ["kitten toy", "rolling ball"], "hazardous": False, "photos": photos}
		draft.save_claude_draft(self.candidate.name, reply(**changes))
		red = self.listing("31")
		self.assertEqual(self.candidate_value("listing_status"), "Drafted")
		self.assertEqual([image.image_url for image in red.images], [RED])
		self.assertIn("Blades look metal.", red.review_notes.splitlines())
		self.assertEqual([row.keyword for row in red.keywords], ["kitten toy rolling ball"])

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
		with self.assertRaisesRegex(ValueError, "the draft picked no brand"):
			draft.save_claude_draft(self.candidate.name, reply(brand="Nobody"))
		self.assertEqual(self.candidate_value("listing_status"), "Waiting for Claude")

	def test_brand_none_asks_the_person_to_pick(self):
		frappe.db.set_value("Sourcing Candidate", self.candidate.name, "claude_session", "https://claude.ai/code/session_x")
		result = draft.save_claude_draft(self.candidate.name, reply(brand="none"))
		self.assertIn("fits none of your brands", result["needs_brand"])
		self.assertEqual(self.candidate_value("listing_status"), "Needs brand")
		self.assertEqual(self.candidate_value("listing_error"), result["needs_brand"])
		self.assertIsNone(self.candidate_value("claude_session"))

	def test_a_product_not_waiting_is_not_drafted_over(self):
		draft.save_claude_draft(self.candidate.name, reply())
		with self.assertRaises(frappe.ValidationError):
			draft.save_claude_draft(self.candidate.name, reply(title_per_variant={"31": "Second", "32": "Second"}))
		self.assertEqual(self.listing("31").title, "Cat Ball Red")

	def test_comments_wait_for_claude_and_are_answered(self):
		feedback = {"current": {"title": "Old"}, "comments": [{"id": "c1", "text": "Shorter title"}]}
		draft.queue(self.candidate.name, feedback)
		doc = frappe.get_doc("Sourcing Candidate", self.candidate.name)
		gathered = draft.gather(doc, load=False, feedback=frappe.parse_json(doc.listing_feedback))
		self.assertEqual(gathered["product"]["reviewer_feedback"]["comments"], feedback["comments"])
		draft.save_claude_draft(self.candidate.name, reply(feedback_replies=[{"id": "c1", "reply": "Cut to 60 characters"}]))
		run = frappe.parse_json(self.candidate_value("listing_runs"))[-1]
		self.assertEqual(run["feedback"], ["c1"])
		self.assertEqual(run["replies"], {"c1": "Cut to 60 characters"})
		self.assertIsNone(self.candidate_value("listing_feedback"))

	def test_saving_the_draft_clears_the_claude_session(self):
		frappe.db.set_value("Sourcing Candidate", self.candidate.name, "claude_session", "https://claude.ai/code/session_x")
		draft.save_claude_draft(self.candidate.name, reply())
		self.assertIsNone(self.candidate_value("claude_session"))

	def test_a_product_stuck_drafting_waits_for_claude_after_the_patch(self):
		frappe.db.sql("update `tabSourcing Candidate` set listing_status='Drafting' where name=%s", self.candidate.name)
		from sales_engine.patches import drafting_waits_for_claude
		drafting_waits_for_claude.execute()
		self.assertEqual(self.candidate_value("listing_status"), "Waiting for Claude")

	def test_separate_listings_each_ask_approval(self):
		with patch("sales_engine.listing.draft.amazon_theme", return_value=None):
			skus = draft.save_claude_draft(self.candidate.name, reply())["skus"]
		self.assertEqual(len(skus), 2)
		for sku in skus:
			self.assertTrue(frappe.db.exists("Sales Engine Proposal", {"kind": "publish_listing", "sku": sku}))
