from unittest.mock import patch

import frappe
from frappe.custom.doctype.property_setter.property_setter import make_property_setter
from alaiy_os_commerce.permissions import set_role_permissions
from alaiy_os_commerce.tests.test_catalogue import make_retailer_user
from alaiy_os_connector_amazon_sp_api.spapi import listings
from frappe.tests import IntegrationTestCase

from sales_engine.listing import images, review
from sales_engine.proposals import create
from sales_engine.tests.sourcing_fixtures import CUSTOMER, STORE, no_commit, set_up_store
from sales_engine.tests.test_listing_draft import gap_with_items, store_connection

USER = "_test_listing_review@example.com"
PROPOSAL = "Sales Engine Proposal"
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
		frappe.get_doc("User", USER).add_roles("Admin")
		self.candidate = gap_with_items()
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
		self.enqueue = patch("sales_engine.proposals.decide.frappe.enqueue")
		self.enqueued = self.enqueue.start()
		frappe.set_user(USER)

	def tearDown(self):
		frappe.set_user("Administrator")
		self.live.stop()
		self.enqueue.stop()
		self.no_commit.stop()
		frappe.db.rollback(save_point="before_test")
		frappe.clear_document_cache("Sales Engine Settings", "Sales Engine Settings")
		frappe.clear_document_cache("Supplier Catalogue API Settings", "Supplier Catalogue API Settings")
		frappe.clear_document_cache("Sourcing Gates", "Sourcing Gates")

	def test_get_draft_returns_copy_and_notes(self):
		draft = review.get_draft(self.sku)
		self.assertEqual((draft["title"], draft["bullets"], draft["keywords"]), ("Cat Ball Red", ["ONE - a"], ["kitten toy"]))
		self.assertEqual(draft["review_notes"], ["Material not given", "Product type from similar ASIN B0SIM"])
		self.assertEqual([image["is_main"] for image in draft["images"]], [1, 0])
		self.assertEqual((draft["listing_status"], draft["listing_error"]), ("Drafted", None))

	def test_save_draft_writes_back(self):
		draft = review.save_draft(self.sku, "Round Cat Ball", ["A - 1", "B - 2", "C - 3", "D - 4", "E - 5"], "New text.", ["kitten ball"])
		self.assertEqual((draft["title"], len(draft["bullets"]), draft["keywords"]), ("Round Cat Ball", 5, ["kitten ball"]))
		self.assertEqual(frappe.db.get_value("Amazon Product Listing", self.sku, "description"), "New text.")

	def test_live_listing_syncs_keep_no_history(self):
		frappe.set_user("Administrator")
		make_property_setter("Amazon Product Listing", None, "track_changes", 1, "Check", for_doctype=True)
		frappe.clear_cache(doctype="Amazon Product Listing")
		versions = lambda: frappe.db.count("Version", {"ref_doctype": "Amazon Product Listing", "docname": self.sku})
		frappe.db.set_value("Amazon Product Listing", self.sku, "asin", "B0LIVE")
		before = versions()
		with patch.object(frappe, "in_test", False):
			listing = frappe.get_doc("Amazon Product Listing", self.sku)
			listing.title = "Synced title"
			listing.save(ignore_permissions=True)
			self.assertEqual(versions(), before)
			listing.title = "Edited title"
			listing.flags.updater_reference = review.edited_by("Administrator")
			listing.save(ignore_permissions=True)
		self.assertEqual(versions(), before + 1)

	def publish_listing(self):
		frappe.set_user("Administrator")
		with patch("alaiy_os_connector_amazon_sp_api.spapi.listings.preview_asin_creation", return_value=READY):
			name = create.create("publish_listing", CUSTOMER, "apply", {}, "drafted", sku=self.sku, sourcing_candidate=self.candidate.name).name
		frappe.set_user(USER)
		return name

	def test_approve_on_the_draft_page_approves_its_publish_listing(self):
		self.assertIsNone(review.get_draft(self.sku)["proposal"])
		name = self.publish_listing()
		self.assertEqual(review.get_draft(self.sku)["proposal"], {"name": name, "status": "Open", "result": None, "error": None, "dry_run": 0})
		with patch("alaiy_os_connector_amazon_sp_api.spapi.listings.preview_asin_creation", return_value=READY):
			draft = review.approve(self.sku)
		self.assertEqual((draft["sku"], draft["proposal"]["name"], draft["proposal"]["status"]), (self.sku, name, "Approved"))
		self.assertEqual(frappe.db.get_value(PROPOSAL, name, "decided_by"), USER)
		self.enqueued.assert_called_once()
		self.assertEqual(self.enqueued.call_args.kwargs["job_id"], f"proposal-apply-{name}")
		self.create_asin.assert_not_called()

	def test_get_draft_shows_the_saved_call_after_a_dry_run(self):
		name = self.publish_listing()
		call = {"function": "create_asin", "args": {"sku": self.sku}, "body": {"item_name": []}}
		frappe.db.set_value(PROPOSAL, name, {"status": "Applied", "dry_run": 1, "result": frappe.as_json(call)})
		self.assertEqual(review.get_draft(self.sku)["proposal"], {"name": name, "status": "Applied", "result": call, "error": None, "dry_run": 1})

	def test_a_retailer_who_is_not_an_admin_cannot_approve_a_new_listing(self):
		self.publish_listing()
		frappe.set_user("Administrator")
		frappe.get_doc("User", USER).remove_roles("Admin")
		frappe.set_user(USER)
		with patch("alaiy_os_connector_amazon_sp_api.spapi.listings.preview_asin_creation", return_value=READY):
			self.assertRaises(frappe.PermissionError, review.approve, self.sku)

	def test_approve_without_a_waiting_change_is_refused(self):
		with self.assertRaisesRegex(frappe.ValidationError, "No change waiting for this draft."):
			review.approve(self.sku)

	def test_approve_refuses_without_a_main_photo(self):
		name = self.publish_listing()
		frappe.db.set_value("Amazon Listing Image", {"parent": self.sku}, "is_main", 0)
		with patch("alaiy_os_connector_amazon_sp_api.spapi.listings.preview_asin_creation", return_value=READY):
			with self.assertRaisesRegex(frappe.ValidationError, "^This draft has no main photo"):
				review.approve(self.sku)
		self.assertEqual(frappe.db.get_value(PROPOSAL, name, "status"), "Open")

	def test_reject_needs_a_reason(self):
		name = self.publish_listing()
		with self.assertRaisesRegex(frappe.ValidationError, "Say why you are rejecting it"):
			review.reject(self.sku, " ")
		self.assertEqual(frappe.db.get_value(PROPOSAL, name, "status"), "Open")
		draft = review.reject(self.sku, "Photos are wrong")
		self.assertEqual(draft["proposal"]["status"], "Rejected")
		self.assertEqual(frappe.db.get_value(PROPOSAL, name, "reject_reason"), "Photos are wrong")
		self.enqueued.assert_not_called()

	def test_a_failed_publish_can_be_rejected(self):
		name = self.publish_listing()
		frappe.db.set_value(PROPOSAL, name, "status", "Failed")
		self.assertEqual(review.reject(self.sku, "Not this product")["proposal"]["status"], "Rejected")

	def test_other_retailers_draft_is_refused(self):
		name = self.publish_listing()
		frappe.set_user("Administrator")
		frappe.db.set_value("Amazon Product Listing", self.sku, "connection", None)
		frappe.set_user(USER)
		self.assertRaises(frappe.PermissionError, review.get_draft, self.sku)
		self.assertRaises(frappe.PermissionError, review.approve, self.sku)
		self.assertRaises(frappe.PermissionError, review.reject, self.sku, "no")
		self.assertEqual(frappe.db.get_value(PROPOSAL, name, "status"), "Open")

	def test_create_is_gone(self):
		self.assertFalse(hasattr(review, "create"))

	def test_unknown_sku_is_refused(self):
		self.assertRaises(frappe.PermissionError, review.get_draft, "NOPE-1")

	def test_row_with_asin_is_not_a_draft(self):
		frappe.set_user("Administrator")
		frappe.db.set_value("Amazon Product Listing", self.sku, "asin", "B0LIVE")
		frappe.set_user(USER)
		self.assertRaises(frappe.PermissionError, review.save_draft, self.sku, "x", [], "", [])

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

	def test_redraft_with_comments_sends_them_with_the_current_draft(self):
		comments = [{"id": "c1", "text": "Shorter title"}, {"id": "c2", "text": "  "}, {"text": "no id"}]
		with patch("sales_engine.listing.review.frappe.enqueue") as enqueue:
			review.redraft(self.sku, frappe.as_json(comments))
		feedback = enqueue.call_args.kwargs["feedback"]
		# Only comments with an id and some text.
		self.assertEqual(feedback["comments"], [{"id": "c1", "text": "Shorter title"}])
		self.assertEqual(feedback["current"]["title"], "Cat Ball Red")
		self.assertEqual(feedback["current"]["bullets"], ["ONE - a"])
		with patch("sales_engine.listing.review.frappe.enqueue") as enqueue:
			review.redraft(self.sku)
		self.assertIsNone(enqueue.call_args.kwargs["feedback"])

	def test_the_draft_shows_the_last_revision_that_followed_comments(self):
		self.assertIsNone(review.get_draft(self.sku)["last_revision"])
		runs = [
			{"at": "2026-12-01 10:00:00", "error": None, "skus": {}, "feedback": ["c1"], "replies": {"c1": "Shortened the title."}},
			{"at": "2026-12-02 10:00:00", "error": None, "skus": {}},
		]
		frappe.db.set_value("Sourcing Candidate", self.candidate.name, "listing_runs", frappe.as_json(runs))
		revision = review.get_draft(self.sku)["last_revision"]
		self.assertEqual(revision, {"at": "2026-12-01 10:00:00", "error": None, "feedback": ["c1"], "replies": {"c1": "Shortened the title."}})

	def test_the_change_log_names_who_edited_the_copy_and_what_changed(self):
		# The app's fixture turns change tracking on for listings; a test site may not have synced it.
		frappe.set_user("Administrator")
		make_property_setter("Amazon Product Listing", None, "track_changes", 1, "Check", for_doctype=True)
		frappe.clear_cache(doctype="Amazon Product Listing")
		frappe.set_user(USER)
		# Frappe skips Versions in tests unless told otherwise.
		with patch.object(frappe, "in_test", False):
			review.save_draft(self.sku, "Cat Ball Red, Soft", ["ONE - a", "TWO - b"], "A ball.", ["kitten toy"])
		[edit] = [e for e in review.history(self.sku) if e["kind"] == "edited"]
		self.assertEqual(edit["actor"], frappe.utils.get_fullname(USER))
		self.assertIn({"label": "Title", "before": "Cat Ball Red", "after": "Cat Ball Red, Soft"}, edit["changes"])
		# The bullet kept is not a change; the one added is.
		self.assertIn({"label": "Bullets", "added": ["TWO - b"], "removed": []}, edit["changes"])
		self.assertFalse([c for c in edit["changes"] if c["label"] == "Keywords"])

	def test_the_change_log_shows_agent_runs_and_the_approval(self):
		runs = [
			{"at": "2026-12-01 10:00:00", "error": None, "skus": {}},
			{"at": "2026-12-02 10:00:00", "error": None, "skus": {}, "feedback": ["c1", "c2"], "replies": {}},
			{"at": "2026-12-02 11:00:00", "error": "listing copy failed", "skus": {}, "feedback": ["c3"]},
		]
		frappe.db.set_value("Sourcing Candidate", self.candidate.name, "listing_runs", frappe.as_json(runs))
		name = create.create("publish_listing", CUSTOMER, "to_list", {}, "test", sku=self.sku, sourcing_candidate=self.candidate.name).name
		frappe.db.set_value(PROPOSAL, name, {"status": "Rejected", "decided_by": USER, "decided_on": "2026-12-03 09:00:00", "reject_reason": "Wrong brand"})
		log = review.history(self.sku)
		summaries = [(e["kind"], e["summary"]) for e in log if e["kind"] != "edited"]
		self.assertIn(("revised", "Wrote a new draft from 2 comments"), summaries)
		self.assertIn(("failed", "Couldn't write the draft"), summaries)
		self.assertIn(("drafted", "Wrote the draft"), summaries)
		rejected = next(e for e in log if e["kind"] == "rejected")
		self.assertEqual((rejected["note"], rejected["actor"]), ("Wrong brand", frappe.utils.get_fullname(USER)))
		# Newest first.
		self.assertEqual(log, sorted(log, key=lambda e: frappe.utils.get_datetime(e["at"]), reverse=True))

	def test_each_photo_shows_what_the_image_model_would_be_asked(self):
		photos = review.get_draft(self.sku)["images"]
		self.assertEqual(photos[0]["suggested_edit"], images.WHITE)
		self.assertIsNone(photos[1]["suggested_edit"])
		runs = [{"at": "2026-12-01 10:00:00", "error": None, "skus": {self.sku: {"photo_plan": {"https://img.example.test/3001.jpg": "Remove: the watermark"}}}}]
		frappe.db.set_value("Sourcing Candidate", self.candidate.name, "listing_runs", frappe.as_json(runs))
		self.assertEqual(review.get_draft(self.sku)["images"][1]["suggested_edit"], "Remove: the watermark")

	def test_a_person_enhances_one_photo_and_can_go_back(self):
		gallery = "https://img.example.test/3001.jpg"
		with patch("sales_engine.listing.images.edit", return_value="/files/clean.png") as edit, patch("sales_engine.listing.images.check", return_value=(True, "")):
			shown = review.enhance_image(self.sku, gallery, "Remove the logo")
		self.assertEqual(edit.call_args.args[:2], (gallery, "Remove the logo"))
		photo = shown["images"][1]
		self.assertEqual((photo["source"], photo["original_url"]), ("/files/clean.png", gallery))
		shown = review.revert_image(self.sku, "/files/clean.png")
		self.assertEqual((shown["images"][1]["source"], shown["images"][1]["original_url"]), (gallery, None))

	def test_an_edit_that_changes_the_product_is_not_used(self):
		gallery = "https://img.example.test/3001.jpg"
		with patch("sales_engine.listing.images.edit", return_value="/files/bad.png"), patch("sales_engine.listing.images.check", return_value=(False, "the lid changed colour")):
			self.assertRaisesRegex(frappe.ValidationError, "the lid changed colour", review.enhance_image, self.sku, gallery)
		self.assertEqual(review.get_draft(self.sku)["images"][1]["source"], gallery)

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
