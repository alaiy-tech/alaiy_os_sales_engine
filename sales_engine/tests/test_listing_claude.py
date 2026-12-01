from types import SimpleNamespace
from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase

from sales_engine.sourcing import claude
from sales_engine.tests.sourcing_fixtures import no_commit, set_up_store

REPLY = SimpleNamespace(stop_reason="end_turn", content=[SimpleNamespace(type="text", text="{}")])


class TestListingClaude(IntegrationTestCase):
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

	def test_local_file_is_read_from_the_image_store(self):
		with patch("alaiy_os.image_store.read", return_value=(b"png", "image/png")), patch("sales_engine.sourcing.claude.requests.get") as get:
			block = claude.image_block("/files/x.png", 5)
		self.assertEqual(block["source"]["media_type"], "image/png")
		get.assert_not_called()

	def test_image_bytes_returns_raw_bytes(self):
		with patch("alaiy_os.image_store.read", return_value=(b"png", "image/png")):
			self.assertEqual(claude.image_bytes("/files/x.png", 5), (b"png", "image/png"))

	def test_ask_uses_the_named_model_fields(self):
		with patch("sales_engine.sourcing.claude.anthropic.Anthropic") as client:
			client.return_value.messages.create.return_value = REPLY
			claude.ask("system", "user", model_field="listing_model", tokens_field="listing_max_tokens")
		kwargs = client.return_value.messages.create.call_args.kwargs
		self.assertEqual((kwargs["model"], kwargs["max_tokens"]), ("claude-listing-test", 4000))

	def test_cut_off_names_the_tokens_field(self):
		cut = SimpleNamespace(stop_reason="max_tokens", content=[])
		with patch("sales_engine.sourcing.claude.anthropic.Anthropic") as client:
			client.return_value.messages.create.return_value = cut
			with self.assertRaises(ValueError) as caught:
				claude.ask("system", "user", model_field="listing_model", tokens_field="listing_max_tokens")
		self.assertIn("listing_max_tokens", str(caught.exception))
