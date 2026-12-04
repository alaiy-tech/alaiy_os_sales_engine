from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase

from sales_engine.listing import copy, draft, progress
# The module, not its test class: a test class imported here would run here too.
from sales_engine.tests import test_listing_draft as base

reply = base.reply


# TestListingDraft's stand-ins for every outside call, without running its tests again.
class Stood(IntegrationTestCase):
	setUp = base.TestListingDraft.setUp
	tearDown = base.TestListingDraft.tearDown
	rows = base.TestListingDraft.rows


# What the Listing Agent is doing, recorded at each real step of a run. Nothing reaches
# Claude, the image model, Amazon or the supplier: TestListingDraft stands in for all of them.
class TestListingProgress(Stood):
	def setUp(self):
		super().setUp()
		frappe.cache.delete_value(progress._key(self.candidate.name))
		self.addCleanup(frappe.cache.delete_value, progress._key(self.candidate.name))

	def keys(self, record):
		return [step["key"] for step in record["steps"]]

	def test_a_run_records_each_step_in_order(self):
		draft.run(self.candidate.name)
		record = progress.read(self.candidate.name)
		self.assertEqual(record["state"], "done")
		self.assertIsNone(record["current"])
		self.assertIsNone(record["error"])
		self.assertEqual(self.keys(record), ["reading", "photos", "brand", "photo_edits", "product_type", "writing", "approval"])
		for step in record["steps"]:
			self.assertEqual(set(step), {"key", "label", "at", "seconds", "detail"})
			self.assertTrue(step["at"], step)
			self.assertIsNotNone(step["seconds"])
		steps = {step["key"]: step for step in record["steps"]}
		self.assertEqual(steps["brand"]["detail"], {"brand": "Naya", "chosen_by": "Claude"})
		self.assertEqual(steps["brand"]["label"], "Brand: Naya")
		self.assertEqual(steps["product_type"]["detail"]["product_type"], "PET_TOY")
		self.assertEqual(steps["writing"]["label"], "Writing 2 listings")
		self.assertEqual(steps["photos"]["detail"]["left_out"], 0)
		self.assertEqual(steps["photo_edits"]["detail"]["dropped"], 0)
		self.assertTrue(record["started"] and record["finished"])

	def test_dropped_photos_are_counted(self):
		self.mocks["check"].side_effect = lambda original, edited, asked: (False, "handle colour changed") if original == base.BLUE else (True, "")
		draft.run(self.candidate.name)
		step = next(step for step in progress.read(self.candidate.name)["steps"] if step["key"] == "photo_edits")
		self.assertEqual(step["detail"]["dropped"], 1)
		self.assertEqual(step["label"], "Photos cleaned: 2 of 3 kept")

	def test_each_step_is_readable_while_the_run_goes(self):
		seen = []

		def look(*args, **kwargs):
			record = progress.read(self.candidate.name)
			seen.append((record["state"], record["current"]))
			return (reply(), [])

		self.mocks["write"].side_effect = look
		draft.run(self.candidate.name)
		# While Claude is asked, the record shows the run under way at the photos it sent.
		self.assertEqual(seen, [("running", "photos")])

	def test_a_failed_run_keeps_its_steps_after_the_rollback(self):
		# It fails after the listings are written: the rollback takes them, not the progress.
		with patch("sales_engine.listing.draft.ask_approvals", side_effect=RuntimeError("proposal failed")):
			draft.run(self.candidate.name)
		self.assertEqual(frappe.db.get_value("Sourcing Candidate", self.candidate.name, "listing_status"), "Failed")
		self.assertFalse(self.rows())
		record = progress.read(self.candidate.name)
		self.assertEqual(record["state"], "failed")
		self.assertIn("proposal failed", record["error"])
		self.assertEqual(self.keys(record), ["reading", "photos", "brand", "photo_edits", "product_type", "writing", "approval"])
		self.assertTrue(all(step["seconds"] is not None for step in record["steps"]))
		# The run's own log is kept as before.
		self.assertIn("proposal failed", frappe.parse_json(frappe.db.get_value("Sourcing Candidate", self.candidate.name, "listing_runs"))[-1]["error"])

	def test_needs_brand_is_recorded(self):
		self.mocks["write"].return_value = (reply(brand="none"), [])
		draft.run(self.candidate.name)
		record = progress.read(self.candidate.name)
		self.assertEqual(record["state"], "needs_brand")
		self.assertEqual(self.keys(record)[-1], "brand")
		self.assertIn("fits none of your brands", record["error"])

	def test_the_endpoint_needs_read_permission(self):
		draft.run(self.candidate.name)
		shown = progress.get(self.candidate.name)
		self.assertEqual((shown["candidate"], shown["status"], shown["progress"]["state"]), (self.candidate.name, "Drafted", "done"))
		with self.set_user("Guest"):
			self.assertRaises(frappe.PermissionError, progress.get, self.candidate.name)

	def test_the_review_reads_progress_by_its_sku(self):
		from sales_engine.listing import review

		draft.run(self.candidate.name)
		parent = draft.parent_sku(self.candidate)
		with patch.object(review, "own_draft", side_effect=lambda sku: frappe.get_doc("Amazon Product Listing", sku)):
			by_child = review.progress(self.rows()["31"].name)
			by_parent = review.progress(parent)
		self.assertEqual(by_child["candidate"], self.candidate.name)
		self.assertEqual(by_parent["candidate"], self.candidate.name)
		self.assertEqual(by_parent["progress"]["state"], "done")


# The Claude steps, from copy.write with claude.ask stood in for.
class TestCopyProgress(Stood):
	def setUp(self):
		super().setUp()
		self.write.stop()
		self.tracker = progress.Tracker(self.candidate.name)
		self.addCleanup(frappe.cache.delete_value, progress._key(self.candidate.name))
		self.product = {"title": "Ball", "variants": [{"variant_id": "31"}, {"variant_id": "32"}], "brands": [{"brand": "Naya"}]}
		self.photos = [("Photo 1", "https://img.example.test/1.jpg"), ("Photo 2", "https://img.example.test/2.jpg"), ("Photo 3", "https://img.example.test/3.jpg")]

	def tearDown(self):
		self.write.start()
		super().tearDown()

	def test_claude_is_sent_the_listing_and_its_answer_is_recorded(self):
		with patch("sales_engine.sourcing.claude.ask", return_value=reply()) as ask:
			found_reply, found = copy.write(self.product, self.photos, self.tracker)
		ask.assert_called_once()
		self.assertEqual(found, [])
		steps = self.tracker.record["steps"]
		self.assertEqual([s["key"] for s in steps], ["claude", "checking"])
		claude_step = steps[0]
		self.assertEqual(claude_step["detail"], {"model": frappe.db.get_single_value("Sales Engine Settings", "listing_model"), "attempt": 1, "photos": 3})
		self.assertIsNotNone(claude_step["seconds"])
		self.assertTrue(claude_step["label"].startswith("Claude answered in"))
		self.assertEqual(steps[1]["detail"]["preview"]["title"], "Cat Ball Red")
		self.assertEqual(len(steps[1]["detail"]["preview"]["bullets"]), 5)
		# Readable at once by another request.
		self.assertEqual(progress.read(self.candidate.name)["current"], "checking")

	def test_a_second_ask_says_what_claude_is_fixing(self):
		answers = [reply(bullets=["only one"]), reply()]
		asked = []

		def ask(*args, **kwargs):
			# What a reader sees while Claude has the ask.
			asked.append(progress.read(self.candidate.name)["steps"][-1]["label"])
			return answers[len(asked) - 1]

		with patch("sales_engine.sourcing.claude.ask", side_effect=ask):
			_, found = copy.write(self.product, self.photos, self.tracker)
		self.assertEqual(found, [])
		self.assertEqual(asked, ["Claude is writing the listing", "Claude is fixing 1 problem in its reply"])
		steps = self.tracker.record["steps"]
		self.assertEqual([s["key"] for s in steps], ["claude", "checking", "claude", "checking"])
		self.assertEqual(steps[1]["detail"]["problems"], 1)
		self.assertEqual(steps[2]["detail"]["attempt"], 2)
		self.assertTrue(steps[2]["label"].startswith("Claude fixed its reply in"))

	def test_a_rejected_reply_is_noted(self):
		with patch("sales_engine.sourcing.claude.ask", side_effect=ValueError("listing reply rejected: not JSON")):
			copy.write(self.product, self.photos, self.tracker)
		steps = self.tracker.record["steps"]
		self.assertEqual([s["key"] for s in steps], ["claude", "claude"])
		self.assertIn("not JSON", steps[0]["detail"]["rejected"])
