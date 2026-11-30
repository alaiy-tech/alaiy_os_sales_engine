import copy
from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase

from sales_engine.sourcing import amazon, match
from sales_engine.tests.sourcing_fixtures import STORE, gated, new_run, no_commit, product, set_single, set_up_store, variant

BALL = product("7001", [variant("61", "Red"), variant("62", "Blue"), variant("63", "Green")])
RESULTS = [{"asin": "B0RED", "title": "Cat ball red", "image_url": "https://x/r.jpg", "product_type": "PET_TOY", "brand": None}]
FAMILY = {
	"parent_asin": "B0PARENT",
	"children": [
		{"asin": "B0RED", "title": "Cat ball red", "image_url": "https://x/r.jpg", "product_type": "PET_TOY", "attributes": {"color": "Red"}},
		{"asin": "B0GRN", "title": "Cat ball green", "image_url": "https://x/g.jpg", "product_type": "PET_TOY", "attributes": {"color": "Green"}},
		{"asin": "B0BLK", "title": "Cat ball black", "image_url": "https://x/b.jpg", "product_type": "PET_TOY", "attributes": {"color": "Black"}},
	],
}
CHOSEN = {"results": [{"asin": "B0RED", "same_product": True, "reason": "same ribbed shell"}], "chosen": "B0RED", "other_brand": None}


def branded(brands):
	family = copy.deepcopy(FAMILY)
	for child in family["children"]:
		child["brand"] = brands.get(child["asin"])
	return family


def pairs(*rows):
	return {"pairs": [{"variant_id": v, "asin": a, "reason": "colour"} for v, a in rows]}


class TestSourcingMatch(IntegrationTestCase):
	def setUp(self):
		frappe.db.savepoint("before_test")
		self.no_commit = no_commit()
		self.no_commit.start()
		set_up_store()
		self.candidate = gated(BALL)

	def tearDown(self):
		self.no_commit.stop()
		frappe.db.rollback(save_point="before_test")
		frappe.clear_document_cache("Sales Engine Settings", "Sales Engine Settings")
		frappe.clear_document_cache("Sourcing Gates", "Sourcing Gates")

	def matched(self, replies, family=FAMILY):
		with (
			patch("sales_engine.sourcing.amazon.search_catalog", return_value=RESULTS),
			patch("sales_engine.sourcing.amazon.family", return_value=family),
			patch("sales_engine.sourcing.amazon.buy_box", return_value={"B0RED": 693.0, "B0GRN": 649.0}),
			patch("sales_engine.sourcing.claude.ask", side_effect=replies),
		):
			match.run(new_run())
		return frappe.get_doc("Sourcing Candidate", self.candidate.name)

	def test_no_same_product_on_amazon_goes_on_as_a_new_listing(self):
		candidate = self.matched([{"results": [{"asin": "B0RED", "same_product": False, "reason": "a dog toy"}], "chosen": None, "other_brand": None}])
		self.assertEqual((candidate.status, candidate.new_listing), ("Matched", 1))
		self.assertEqual([row.asin for row in candidate.matches], ["B0RED"])
		self.assertTrue(all(not row.asin for row in candidate.variants))

	def test_no_amazon_results_at_all_stops(self):
		with patch("sales_engine.sourcing.amazon.search_catalog", return_value=[]), patch("sales_engine.sourcing.claude.ask") as ask:
			match.run(new_run())
		ask.assert_not_called()
		candidate = frappe.get_doc("Sourcing Candidate", self.candidate.name)
		self.assertEqual((candidate.status, candidate.retry), ("Stopped", 0))
		self.assertIn("no similar Amazon items", candidate.stop_reason)

	def test_variants_pair_with_their_child_asins(self):
		candidate = self.matched([CHOSEN, pairs(("61", "B0RED"), ("62", None), ("63", "B0GRN"))])
		self.assertEqual(candidate.status, "Matched")
		self.assertEqual(candidate.parent_asin, "B0PARENT")
		rows = {row.variant_id: row for row in candidate.variants}
		self.assertEqual((rows["61"].asin, rows["61"].buy_box), ("B0RED", 693.0))
		self.assertEqual(rows["63"].asin, "B0GRN")
		self.assertEqual(rows["62"].passed, 0)
		self.assertIn("no matching Amazon variant", [row.reason for row in candidate.checks if row.variant_id == "62"])

	def test_an_already_sold_child_is_dropped(self):
		frappe.get_doc({"doctype": "Amazon Product Listing", "name": "_T-SOLD", "sku": "_T-SOLD", "connection": STORE, "asin": "B0RED", "title": "Mine"}).db_insert()
		candidate = self.matched([CHOSEN, pairs(("61", "B0RED"), ("62", None), ("63", "B0GRN"))])
		rows = {row.variant_id: row for row in candidate.variants}
		self.assertEqual(rows["61"].passed, 0)
		self.assertIn("already sold", [row.reason for row in candidate.checks if row.variant_id == "61"])
		self.assertEqual(rows["63"].passed, 1)

	def test_a_reply_pairing_one_asin_twice_is_rejected(self):
		candidate = self.matched([CHOSEN, pairs(("61", "B0RED"), ("62", "B0RED"), ("63", "B0GRN"))])
		self.assertEqual(candidate.status, "Stopped")
		self.assertTrue(candidate.stop_reason.startswith("match reply rejected"))
		self.assertEqual(candidate.retry, 1)

	def test_a_reply_naming_an_unknown_asin_is_rejected(self):
		candidate = self.matched([{"results": [{"asin": "B0RED", "same_product": True, "reason": "x"}], "chosen": "B0NOPE"}])
		self.assertTrue(candidate.stop_reason.startswith("match reply rejected"))

	def test_match_spends_no_keepa(self):
		with patch("alaiy_os_connector_keepa.keepa.product.get_products") as keepa:
			self.matched([CHOSEN, pairs(("61", "B0RED"), ("62", None), ("63", "B0GRN"))])
		keepa.assert_not_called()

	def test_a_reply_with_a_null_asin_is_rejected(self):
		candidate = self.matched([{"results": [{"asin": None, "same_product": True, "reason": "x"}], "chosen": None}])
		self.assertTrue(candidate.stop_reason.startswith("match reply rejected"))

	def test_a_title_with_no_searchable_words_is_no_match(self):
		frappe.db.set_value("Supplier Product", self.candidate.variants[0].supplier_product, "title", "猫玩具球")
		candidate = self.matched([])
		self.assertEqual((candidate.status, candidate.retry), ("Stopped", 0))
		self.assertIn("no match", candidate.stop_reason)

	def test_a_missing_buy_box_is_named(self):
		with (
			patch("sales_engine.sourcing.amazon.search_catalog", return_value=RESULTS),
			patch("sales_engine.sourcing.amazon.family", return_value=FAMILY),
			patch("sales_engine.sourcing.amazon.buy_box", return_value={"B0RED": None, "B0GRN": 649.0}),
			patch("sales_engine.sourcing.claude.ask", side_effect=[CHOSEN, pairs(("61", "B0RED"), ("62", None), ("63", "B0GRN"))]),
		):
			match.run(new_run())
		rows = {row.variant_id: row for row in frappe.get_doc("Sourcing Candidate", self.candidate.name).variants}
		self.assertIn("buy_box", frappe.parse_json(rows["61"].missing))
		self.assertNotIn("buy_box", frappe.parse_json(rows["63"].missing or "[]"))

	def test_a_long_amazon_title_is_kept(self):
		long_title = "BLUETAILS Pet Vocal Dog Plush Toy for Chewing & Play | Bite Resistant Molar Pet Toy for Dogs & Cats | Footprint Chicken Legs Design - 0.03 kg"
		long_results = [dict(RESULTS[0], title=long_title)]
		with (
			patch("sales_engine.sourcing.amazon.search_catalog", return_value=long_results),
			patch("sales_engine.sourcing.amazon.family", return_value=FAMILY),
			patch("sales_engine.sourcing.amazon.buy_box", return_value={"B0RED": 693.0, "B0GRN": 649.0}),
			patch("sales_engine.sourcing.claude.ask", side_effect=[CHOSEN, pairs(("61", "B0RED"), ("62", None), ("63", "B0GRN"))]),
		):
			match.run(new_run())
		candidate = frappe.get_doc("Sourcing Candidate", self.candidate.name)
		self.assertEqual(candidate.status, "Matched")
		self.assertEqual(candidate.matches[0].title, long_title)

	def test_a_reply_cut_off_at_the_token_limit_says_so(self):
		from types import SimpleNamespace

		from sales_engine.sourcing import claude

		cut = SimpleNamespace(stop_reason="max_tokens", content=[SimpleNamespace(type="text", text='{"pairs": [{"variant_id": "61"')])
		with patch("sales_engine.sourcing.claude.anthropic.Anthropic") as client:
			client.return_value.messages.create.return_value = cut
			with self.assertRaises(ValueError) as caught:
				claude.ask("system", "user")
		self.assertIn("token limit", str(caught.exception))

	def test_the_family_call_sends_labelled_images(self):
		calls = []

		def ask(system, user, images=()):
			calls.append(list(images))
			return [CHOSEN, pairs(("61", "B0RED"), ("62", None), ("63", "B0GRN"))][len(calls) - 1]

		with (
			patch("sales_engine.sourcing.amazon.search_catalog", return_value=RESULTS),
			patch("sales_engine.sourcing.amazon.family", return_value=FAMILY),
			patch("sales_engine.sourcing.amazon.buy_box", return_value={"B0RED": 693.0, "B0GRN": 649.0}),
			patch("sales_engine.sourcing.claude.ask", side_effect=ask),
		):
			match.run(new_run())
		self.assertEqual([label for label, _ in calls[0]], ["NayaGlobal product", "Amazon result B0RED"])
		self.assertIn("Amazon variant B0GRN", [label for label, _ in calls[1]])

	def test_images_go_to_the_model_and_a_broken_one_is_skipped(self):
		from types import SimpleNamespace

		from sales_engine.sourcing import claude

		good = SimpleNamespace(status_code=200, headers={"Content-Type": "image/jpeg"}, content=b"jpegbytes")
		bad = SimpleNamespace(status_code=404, headers={}, content=b"")
		reply = SimpleNamespace(stop_reason="end_turn", content=[SimpleNamespace(type="text", text="{}")])
		with patch("sales_engine.sourcing.claude.requests.get", side_effect=[good, bad]), patch("sales_engine.sourcing.claude.anthropic.Anthropic") as client:
			client.return_value.messages.create.return_value = reply
			claude.ask("system", "user", [("Amazon result B0RED", "https://x/r.jpg"), ("Amazon result B0GRN", "https://x/g.jpg")])
		content = client.return_value.messages.create.call_args.kwargs["messages"][0]["content"]
		self.assertEqual([block["type"] for block in content], ["text", "text", "image", "text"])
		self.assertEqual(content[2]["source"]["media_type"], "image/jpeg")
		self.assertIn("B0GRN could not be loaded", content[3]["text"])

	def test_a_listing_with_another_brand_fails_the_variant(self):
		family = branded({"B0RED": "Petco", "B0GRN": "Generic"})
		candidate = self.matched([CHOSEN, pairs(("61", "B0RED"), ("62", None), ("63", "B0GRN"))], family)
		rows = {row.variant_id: row for row in candidate.variants}
		self.assertEqual((rows["61"].passed, rows["63"].passed), (0, 1))
		fail = [c for c in candidate.checks if c.check == "Brand on Amazon" and c.variant_id == "61"][0]
		self.assertEqual(fail.result, "fail")
		self.assertIn("Petco", fail.reason)

	def test_generic_in_any_case_and_our_own_brand_pass(self):
		set_single("Sales Engine Settings", {"listing_brand": "Naya Pets"})
		family = branded({"B0RED": " GENERIC ", "B0GRN": "naya pets"})
		candidate = self.matched([CHOSEN, pairs(("61", "B0RED"), ("62", None), ("63", "B0GRN"))], family)
		rows = {row.variant_id: row for row in candidate.variants}
		self.assertEqual((rows["61"].passed, rows["63"].passed), (1, 1))

	def test_no_listing_brand_setting_allows_only_unbranded_or_generic(self):
		set_single("Sales Engine Settings", {"listing_brand": None})
		family = branded({"B0RED": None, "B0GRN": "Acme"})
		candidate = self.matched([CHOSEN, pairs(("61", "B0RED"), ("62", None), ("63", "B0GRN"))], family)
		rows = {row.variant_id: row for row in candidate.variants}
		self.assertEqual((rows["61"].passed, rows["63"].passed), (1, 0))

	def test_describe_reads_the_brand(self):
		item = {"asin": "B0X", "summaries": [{"itemName": "Ball", "brand": "Acme"}]}
		self.assertEqual(amazon.describe(item)["brand"], "Acme")

	def test_another_brand_on_the_product_stops_it(self):
		reply = {**CHOSEN, "other_brand": "Disney logo on the ball"}
		with patch("sales_engine.sourcing.amazon.search_catalog", return_value=RESULTS), patch("sales_engine.sourcing.claude.ask", side_effect=[reply]):
			match.run(new_run())
		candidate = frappe.get_doc("Sourcing Candidate", self.candidate.name)
		self.assertEqual((candidate.status, candidate.retry, candidate.stopped_step), ("Stopped", 0, "match"))
		self.assertIn("Disney", candidate.stop_reason)
		self.assertEqual([c.result for c in candidate.checks if c.check == "Brand on product"], ["fail"])

	def test_a_new_listing_with_another_brand_is_stopped_too(self):
		reply = {"results": [{"asin": "B0RED", "same_product": False, "reason": "a dog toy"}], "chosen": None, "other_brand": "Nike"}
		candidate = self.matched([reply])
		self.assertEqual(candidate.status, "Stopped")

	def test_a_blank_other_brand_is_no_brand(self):
		candidate = self.matched([{**CHOSEN, "other_brand": "  "}, pairs(("61", "B0RED"), ("62", None), ("63", "B0GRN"))])
		self.assertEqual(candidate.status, "Matched")
		self.assertEqual([c.result for c in candidate.checks if c.check == "Brand on product"], ["pass"])

	def test_an_other_brand_that_is_not_text_is_rejected(self):
		with patch("sales_engine.sourcing.amazon.search_catalog", return_value=RESULTS), patch("sales_engine.sourcing.claude.ask", return_value={**CHOSEN, "other_brand": True}):
			match.run(new_run())
		candidate = frappe.get_doc("Sourcing Candidate", self.candidate.name)
		self.assertIn("match reply rejected", candidate.stop_reason)

	def test_a_reply_without_other_brand_is_rejected(self):
		reply = {key: value for key, value in CHOSEN.items() if key != "other_brand"}
		with patch("sales_engine.sourcing.amazon.search_catalog", return_value=RESULTS), patch("sales_engine.sourcing.claude.ask", return_value=reply):
			match.run(new_run())
		candidate = frappe.get_doc("Sourcing Candidate", self.candidate.name)
		self.assertIn("match reply rejected", candidate.stop_reason)
		self.assertNotIn("pass", [c.result for c in candidate.checks if c.check == "Brand on product"])


VARIANTS = [{"variant_id": v, "options": {"Color": c}, "image_url": f"https://x/{v}.jpg"} for v, c in (("61", "Red"), ("62", "Blue"), ("63", "Green"))]


class TestMatchHelpers(IntegrationTestCase):
	def setUp(self):
		frappe.db.savepoint("before_test")
		self.no_commit = no_commit()
		self.no_commit.start()
		set_up_store()

	def tearDown(self):
		self.no_commit.stop()
		frappe.db.rollback(save_point="before_test")
		frappe.clear_document_cache("Sales Engine Settings", "Sales Engine Settings")

	def test_group_designs_returns_claudes_designs(self):
		reply = {"designs": [{"label": "Red ball", "variant_ids": ["61", "62"]}, {"label": "Duck", "variant_ids": ["63"]}]}
		with patch("sales_engine.sourcing.claude.ask", return_value=reply):
			self.assertEqual(match.group_designs("Toys", VARIANTS, 31), reply["designs"])

	def test_group_designs_rejects_a_missing_or_repeated_variant(self):
		for ids in (["61", "62"], ["61", "62", "63", "63"]):
			with patch("sales_engine.sourcing.claude.ask", return_value={"designs": [{"label": "All", "variant_ids": ids}]}):
				self.assertRaisesRegex(ValueError, "match reply rejected", match.group_designs, "Toys", VARIANTS, 31)

	def test_group_designs_keeps_a_shared_photo_in_one_design(self):
		shared = [dict(v, image_url="https://x/same.jpg") for v in VARIANTS[:2]] + VARIANTS[2:]
		reply = {"designs": [{"label": "A", "variant_ids": ["61"]}, {"label": "B", "variant_ids": ["62", "63"]}]}
		with patch("sales_engine.sourcing.claude.ask", return_value=reply):
			self.assertRaisesRegex(ValueError, "same photo", match.group_designs, "Toys", shared, 31)

	def test_group_designs_sends_distinct_photos_most_used_first_up_to_the_limit(self):
		shared = [dict(VARIANTS[0], image_url="https://x/b.jpg"), dict(VARIANTS[1], image_url="https://x/a.jpg"), dict(VARIANTS[2], image_url="https://x/a.jpg")]
		with patch("sales_engine.sourcing.claude.ask", return_value={"designs": [{"label": "A", "variant_ids": ["61", "62", "63"]}]}) as ask:
			match.group_designs("Toys", shared, 1)
		self.assertEqual([url for _, url in ask.call_args.args[2]], ["https://x/a.jpg"])

	def test_write_phrases_uses_the_phrase_model_and_keeps_n(self):
		with patch("sales_engine.sourcing.claude.ask", return_value={"phrases": ["chicken catnip", " ", "chicken catnip", "yellow chicken toy", "cat toy"]}) as ask:
			self.assertEqual(match.write_phrases({"title": "Toys", "attributes": {}}, "Chicken", VARIANTS[:1], "https://x/c.jpg", 2), ["chicken catnip", "yellow chicken toy"])
		self.assertEqual((ask.call_args.kwargs["model_field"], ask.call_args.kwargs["tokens_field"]), ("phrase_model", "phrase_max_tokens"))

	def test_write_phrases_rejects_an_empty_reply(self):
		with patch("sales_engine.sourcing.claude.ask", return_value={"phrases": [" "]}):
			self.assertRaisesRegex(ValueError, "no phrases", match.write_phrases, {"title": "Toys", "attributes": {}}, "Chicken", VARIANTS[:1], None, 3)

	def test_search_combines_results_by_asin_and_keeps_the_first_phrase(self):
		by_phrase = {"a": [{"asin": "B1"}, {"asin": "B2"}], "b": [{"asin": "B2"}, {"asin": "B3"}]}
		with patch("sales_engine.sourcing.amazon.search_catalog", side_effect=lambda q, **_: by_phrase[q]):
			found = match.search(["a", "b"], 10, STORE)
		self.assertEqual([(r["asin"], r["phrase"]) for r in found], [("B1", "a"), ("B2", "a"), ("B3", "b")])
