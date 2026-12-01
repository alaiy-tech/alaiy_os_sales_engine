import base64
from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase
from frappe.utils.password import set_encrypted_password
from google.auth.exceptions import RefreshError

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
		self.access = patch("sales_engine.listing.images.access", return_value="vertex-test-token")
		self.access.start()

	def tearDown(self):
		self.access.stop()
		self.read.stop()
		self.no_commit.stop()
		frappe.db.rollback(save_point="before_test")
		frappe.clear_document_cache("Sales Engine Settings", "Sales Engine Settings")
		frappe.clear_document_cache("Supplier Catalogue API Settings", "Supplier Catalogue API Settings")

	def test_edit_sends_instruction_and_saves_the_image(self):
		reply = gemini([{"text": "here"}, {"inlineData": {"mimeType": "image/png", "data": base64.b64encode(b"img").decode()}}])
		with patch("sales_engine.listing.images.requests.post", return_value=reply) as post, patch("alaiy_os.image_store.save", return_value="/files/out.png") as save:
			url = images.edit("https://img.example.test/1.jpg", images.WHITE, "1-main")
		self.assertEqual(url, "/files/out.png")
		self.assertEqual(
			post.call_args.args[0],
			"https://aiplatform.googleapis.com/v1/projects/vertex-test-project/locations/global/publishers/google/models/gemini-test-image:generateContent",
		)
		self.assertEqual(post.call_args.kwargs["headers"]["Authorization"], "Bearer vertex-test-token")
		self.assertEqual(images.access.call_args.args[0]["client_email"], "test@vertex-test-project.iam.gserviceaccount.com")
		self.assertEqual(post.call_args.kwargs["json"]["contents"][0]["role"], "user")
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

	def test_missing_vertex_key_is_not_set(self):
		frappe.db.delete("__Auth", {"doctype": "Sales Engine Settings", "fieldname": "vertex_service_account_key"})
		with self.assertRaisesRegex(NotSet, "vertex_service_account_key"):
			images.edit("https://img.example.test/1.jpg", images.WHITE, "1.png")

	def test_vertex_key_that_is_not_json_is_not_set(self):
		set_encrypted_password("Sales Engine Settings", "Sales Engine Settings", "AIza-not-a-json-key", "vertex_service_account_key")
		with self.assertRaisesRegex(NotSet, "vertex_service_account_key"):
			images.edit("https://img.example.test/1.jpg", images.WHITE, "1.png")

	def test_key_google_refuses_fails_the_edit(self):
		images.access.side_effect = RefreshError("invalid_grant: Invalid JWT Signature.")
		with patch("sales_engine.listing.images.requests.post") as post:
			with self.assertRaisesRegex(ValueError, "image edit failed: invalid_grant"):
				images.edit("https://img.example.test/1.jpg", images.WHITE, "1.png")
		post.assert_not_called()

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
