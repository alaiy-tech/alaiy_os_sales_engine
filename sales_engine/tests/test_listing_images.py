import base64
from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase

from sales_engine.listing import images
from sales_engine.sourcing.common import NotSet
from sales_engine.tests.sourcing_fixtures import Reply, no_commit, set_up_store


def gemini(parts):
	return Reply(200, {"candidates": [{"content": {"parts": parts}}]})


class TestListingImages(IntegrationTestCase):
	def setUp(self):
		frappe.db.savepoint("before_test")
		self.no_commit = no_commit()
		self.no_commit.start()
		set_up_store()
		self.read = patch("sales_engine.sourcing.claude.image_bytes", return_value=(b"jpeg", "image/jpeg"))
		self.read.start()

	def tearDown(self):
		self.read.stop()
		self.no_commit.stop()
		frappe.db.rollback(save_point="before_test")
		frappe.clear_document_cache("Sales Engine Settings", "Sales Engine Settings")

	def test_edit_sends_instruction_and_saves_the_image(self):
		reply = gemini([{"text": "here"}, {"inlineData": {"mimeType": "image/png", "data": base64.b64encode(b"img").decode()}}])
		with patch("sales_engine.listing.images.requests.post", return_value=reply) as post, patch("alaiy_os.image_store.save", return_value="/files/out.png") as save:
			url = images.edit("https://img.example.test/1.jpg", images.WHITE, "1-main")
		self.assertEqual(url, "/files/out.png")
		self.assertIn("gemini-test-image:generateContent", post.call_args.args[0])
		self.assertEqual(post.call_args.kwargs["headers"]["x-goog-api-key"], "gemini-test-key")
		text = post.call_args.kwargs["json"]["contents"][0]["parts"][0]["text"]
		self.assertIn(images.WHITE, text)
		self.assertIn(images.KEEP_PRODUCT, text)
		self.assertEqual(save.call_args.args[:3], ("1-main.png", b"img", "image/png"))
		self.assertEqual(save.call_args.kwargs["category"], "listing")

	def test_gemini_without_image_raises(self):
		with patch("sales_engine.listing.images.requests.post", return_value=gemini([{"text": "I cannot"}])):
			with self.assertRaisesRegex(ValueError, "image edit failed"):
				images.edit("https://img.example.test/1.jpg", images.WHITE, "1.png")

	def test_gemini_error_status_raises(self):
		with patch("sales_engine.listing.images.requests.post", return_value=Reply(400, {"error": {"message": "bad"}})):
			with self.assertRaisesRegex(ValueError, "image edit failed"):
				images.edit("https://img.example.test/1.jpg", images.WHITE, "1.png")

	def test_photo_that_cannot_be_loaded_raises(self):
		with patch("sales_engine.sourcing.claude.image_bytes", return_value=None):
			with self.assertRaisesRegex(ValueError, "image edit failed"):
				images.edit("https://img.example.test/1.jpg", images.WHITE, "1.png")

	def test_missing_gemini_key_is_not_set(self):
		frappe.db.delete("__Auth", {"doctype": "Sales Engine Settings", "fieldname": "gemini_api_key"})
		with self.assertRaises(NotSet):
			images.edit("https://img.example.test/1.jpg", images.WHITE, "1.png")

	def test_check_returns_claudes_verdict(self):
		with patch("sales_engine.sourcing.claude.ask", return_value={"ok": False, "reason": "handle colour changed"}) as ask:
			self.assertEqual(images.check("https://a/1.jpg", "/files/e1.png", "Remove: the watermark"), (False, "handle colour changed"))
		self.assertEqual(ask.call_args.kwargs["model_field"], "listing_model")
		self.assertEqual([label for label, _ in ask.call_args.args[2]], ["Original", "Edited"])

	def test_saved_file_is_named_by_the_reply_type(self):
		reply = gemini([{"inlineData": {"mimeType": "image/jpeg", "data": base64.b64encode(b"img").decode()}}])
		with patch("sales_engine.listing.images.requests.post", return_value=reply), patch("alaiy_os.image_store.save", return_value="/files/out.jpg") as save:
			images.edit("https://img.example.test/1.jpg", images.WHITE, "1-main")
		self.assertEqual(save.call_args.args[0], "1-main.jpg")
