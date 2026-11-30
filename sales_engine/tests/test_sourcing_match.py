import copy
from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase

from sales_engine.sourcing import amazon, match
from sales_engine.sourcing.common import gap
from sales_engine.sourcing.run import retry_stopped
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
CHOSEN = {"results": [{"asin": "B0RED", "same_product": True, "kind": "same", "reason": "same ribbed shell"}], "chosen": "B0RED", "other_brand": None}
BUY_BOX = {"B0RED": 693.0, "B0GRN": 649.0}
ONE = {"designs": [{"label": "Cat ball", "variant_ids": ["61", "62", "63"]}]}
TWO = {"designs": [{"label": "Cat ball", "variant_ids": ["61", "62"]}, {"label": "Duck", "variant_ids": ["63"]}]}
PHRASES = {"phrases": ["cat ball", "rolling cat ball", "pet ball"]}


def judge(asin, same, kind="same", other_brand=None):
	return {"results": [{"asin": asin, "same_product": same, "kind": kind, "reason": "looked"}], "chosen": asin if same else None, "other_brand": other_brand}


NOT_SAME = judge("B0RED", same=False, kind="other")


def branded(brands):
	family = copy.deepcopy(FAMILY)
	for child in family["children"]:
		child["brand"] = brands.get(child["asin"])
	return family


def pairs(*rows):
	return {"pairs": [{"variant_id": v, "asin": a, "reason": "colour"} for v, a in rows]}


ALL_PAIRED = pairs(("61", "B0RED"), ("62", None), ("63", "B0GRN"))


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

	def matched(self, replies, family=FAMILY, results=RESULTS, buy_box=BUY_BOX, offers=None, search_error=None):
		self.run_doc = new_run()
		with (
			patch("sales_engine.sourcing.amazon.search_catalog", return_value=results, side_effect=search_error) as self.search,
			patch("sales_engine.sourcing.amazon.family", return_value=family),
			patch("sales_engine.sourcing.amazon.buy_box", return_value=buy_box),
			patch("sales_engine.sourcing.amazon.offer_counts", return_value=offers or {}) as self.offers,
			patch("sales_engine.sourcing.claude.ask", side_effect=replies) as self.ask,
		):
			match.run(self.run_doc)
		return frappe.get_doc("Sourcing Candidate", self.candidate.name)

	def test_one_design_matches_its_family(self):
		candidate = self.matched([ONE, PHRASES, CHOSEN, ALL_PAIRED])
		d1 = candidate.designs[0]
		self.assertEqual((candidate.status, candidate.new_listing, d1.outcome, d1.parent_asin), ("Matched", 0, "Matched", "B0PARENT"))
		self.assertEqual(frappe.parse_json(d1.phrases), PHRASES["phrases"])
		self.assertEqual({row.design for row in candidate.variants}, {"D1"})
		self.assertEqual([(m.asin, m.design, m.phrase, m.kind) for m in candidate.matches], [("B0RED", "D1", "cat ball", "same")])
		self.assertEqual(self.search.call_count, 3)
		self.assertEqual(frappe.parse_json(self.run_doc.summary)["match"], {"designs": 1, "claude_calls": 4, "searches": 3, "matched": 1})

	def test_each_design_gets_its_own_outcome(self):
		candidate = self.matched([TWO, PHRASES, CHOSEN, pairs(("61", "B0RED"), ("62", "B0GRN")), PHRASES, NOT_SAME])
		self.assertEqual([(d.design, d.outcome) for d in candidate.designs], [("D1", "Matched"), ("D2", "Gap")])
		self.assertEqual((candidate.status, candidate.new_listing), ("Matched", 1))
		rows = {row.variant_id: row for row in candidate.variants}
		self.assertTrue(gap(candidate, rows["63"]) and not gap(candidate, rows["61"]))
		self.assertEqual({(m.asin, m.design) for m in candidate.matches}, {("B0RED", "D1"), ("B0RED", "D2")})

	def test_a_family_with_no_offers_is_a_gap_with_evidence(self):
		candidate = self.matched([ONE, PHRASES, CHOSEN], buy_box={}, offers={"B0RED": 0, "B0GRN": 0, "B0BLK": 0})
		d1 = candidate.designs[0]
		self.assertEqual((d1.outcome, d1.evidence_asin, d1.outcome_reason), ("Gap", "B0RED", "listing has no offers"))
		self.assertEqual((candidate.status, candidate.new_listing), ("Matched", 1))
		self.assertEqual(self.ask.call_count, 3)

	def test_a_family_with_offers_but_no_buy_box_is_matched(self):
		candidate = self.matched([ONE, PHRASES, CHOSEN, ALL_PAIRED], buy_box={}, offers={"B0RED": 0, "B0GRN": 2, "B0BLK": 0})
		self.assertEqual((candidate.designs[0].outcome, candidate.status), ("Matched", "Matched"))
		self.assertEqual(sorted(self.offers.call_args.args[0]), ["B0BLK", "B0GRN", "B0RED"])

	def test_offers_that_could_not_be_read_stop_the_card_for_retry(self):
		candidate = self.matched([ONE, PHRASES, CHOSEN], buy_box={}, offers={"B0RED": 0, "B0GRN": None, "B0BLK": 0})
		self.assertEqual((candidate.status, candidate.retry), ("Stopped", 1))
		self.assertIn("could not read the Amazon offers", candidate.stop_reason)
		self.assertIn("could not read the Amazon offers", self.run_doc.errors)

	def test_an_amazon_error_stops_the_card_for_retry_and_is_logged(self):
		candidate = self.matched([ONE, PHRASES, CHOSEN], search_error=RuntimeError("Client authentication failed"))
		self.assertEqual((candidate.status, candidate.retry), ("Stopped", 1))
		self.assertIn("Client authentication failed", candidate.stop_reason)
		self.assertIn("Client authentication failed", self.run_doc.errors)
		self.assertEqual(self.ask.call_count, 2)

	def test_a_same_product_result_that_was_not_chosen_is_rejected(self):
		candidate = self.matched([ONE, PHRASES, {**CHOSEN, "chosen": None}])
		self.assertIn("match reply rejected", candidate.stop_reason)

	def test_a_bundle_is_gap_evidence(self):
		candidate = self.matched([ONE, PHRASES, judge("B0RED", same=False, kind="bundle")])
		d1 = candidate.designs[0]
		self.assertEqual((d1.outcome, d1.evidence_asin, d1.outcome_reason), ("Gap", "B0RED", "the item is sold only inside a bundle"))

	def test_no_same_product_is_a_plain_gap(self):
		candidate = self.matched([ONE, PHRASES, NOT_SAME])
		d1 = candidate.designs[0]
		self.assertEqual((d1.outcome, d1.evidence_asin, d1.outcome_reason), ("Gap", None, "no Amazon listing is the same product"))
		self.assertTrue(all(not row.asin and row.passed for row in candidate.variants))

	def test_another_brand_stops_only_that_design(self):
		candidate = self.matched([TWO, PHRASES, judge("B0RED", same=False, other_brand="Acme"), PHRASES, NOT_SAME])
		self.assertEqual([(d.outcome, d.outcome_reason) for d in candidate.designs], [("Stopped", "another brand on the product: Acme"), ("Gap", "no Amazon listing is the same product")])
		self.assertEqual(candidate.status, "Matched")
		self.assertEqual({r.variant_id for r in candidate.variants if r.passed}, {"63"})

	def test_another_brand_on_the_only_design_stops_the_card_for_good(self):
		candidate = self.matched([ONE, PHRASES, {**CHOSEN, "other_brand": "Disney logo on the ball"}])
		self.assertEqual((candidate.status, candidate.retry, candidate.stopped_step), ("Stopped", 0, "match"))
		self.assertIn("Disney", candidate.stop_reason)
		self.assertEqual([c.result for c in candidate.checks if c.check == "Brand on product"], ["fail"])

	def test_designs_past_the_cap_are_not_searched(self):
		set_single("Sales Engine Settings", {"match_max_designs": 1})
		candidate = self.matched([TWO, PHRASES, CHOSEN, pairs(("61", "B0RED"), ("62", "B0GRN"))])
		d2 = candidate.designs[1]
		self.assertEqual((d2.outcome, d2.outcome_reason), ("Not searched", "not searched: beyond the design cap of 1"))
		self.assertEqual(self.search.call_count, 3)
		self.assertEqual([r.passed for r in candidate.variants if r.variant_id == "63"], [0])
		self.assertIn("not searched: beyond the design cap of 1", [c.reason for c in candidate.checks if c.variant_id == "63"])

	def test_no_results_for_any_phrase_stops_the_card_for_retry(self):
		candidate = self.matched([ONE, PHRASES], results=[])
		self.assertEqual((candidate.designs[0].outcome, candidate.status, candidate.retry), ("Stopped", "Stopped", 1))
		self.assertIn("D1 Cat ball: no Amazon results for any phrase", candidate.stop_reason)

	def test_a_rejected_judge_reply_stops_only_that_design(self):
		candidate = self.matched([TWO, PHRASES, {"results": "nonsense"}, PHRASES, NOT_SAME])
		self.assertEqual([d.outcome for d in candidate.designs], ["Stopped", "Gap"])
		self.assertIn("match reply rejected", candidate.designs[0].outcome_reason)
		self.assertEqual(candidate.status, "Matched")
		self.assertIn("design D1: match reply rejected", self.run_doc.errors)

	def test_a_rejected_grouping_reply_stops_the_card_for_retry(self):
		candidate = self.matched([{"designs": [{"label": "All", "variant_ids": ["61"]}]}])
		self.assertEqual((candidate.status, candidate.retry), ("Stopped", 1))
		self.assertIn("match reply rejected", candidate.stop_reason)

	def test_matching_again_replaces_old_designs(self):
		self.matched([ONE, PHRASES], results=[])
		retry_stopped(new_run())
		candidate = self.matched([ONE, PHRASES, CHOSEN, ALL_PAIRED])
		self.assertEqual([(d.design, d.outcome) for d in candidate.designs], [("D1", "Matched")])
		self.assertEqual(len(candidate.matches), 1)
		self.assertEqual(candidate.status, "Matched")

	def test_variants_pair_with_their_child_asins(self):
		candidate = self.matched([ONE, PHRASES, CHOSEN, ALL_PAIRED])
		rows = {row.variant_id: row for row in candidate.variants}
		self.assertEqual((rows["61"].asin, rows["61"].buy_box), ("B0RED", 693.0))
		self.assertEqual(rows["63"].asin, "B0GRN")
		self.assertEqual(rows["62"].passed, 0)
		self.assertIn("no matching Amazon variant", [row.reason for row in candidate.checks if row.variant_id == "62"])

	def test_an_already_sold_child_is_dropped(self):
		frappe.get_doc({"doctype": "Amazon Product Listing", "name": "_T-SOLD", "sku": "_T-SOLD", "connection": STORE, "asin": "B0RED", "title": "Mine"}).db_insert()
		candidate = self.matched([ONE, PHRASES, CHOSEN, ALL_PAIRED])
		rows = {row.variant_id: row for row in candidate.variants}
		self.assertEqual(rows["61"].passed, 0)
		self.assertIn("already sold", [row.reason for row in candidate.checks if row.variant_id == "61"])
		self.assertEqual(rows["63"].passed, 1)

	def test_a_reply_pairing_one_asin_twice_is_rejected(self):
		candidate = self.matched([ONE, PHRASES, CHOSEN, pairs(("61", "B0RED"), ("62", "B0RED"), ("63", "B0GRN"))])
		self.assertEqual((candidate.status, candidate.retry), ("Stopped", 1))
		self.assertIn("match reply rejected", candidate.stop_reason)

	def test_a_reply_naming_an_unknown_asin_is_rejected(self):
		candidate = self.matched([ONE, PHRASES, {"results": [{"asin": "B0RED", "same_product": True, "kind": "same", "reason": "x"}], "chosen": "B0NOPE", "other_brand": None}])
		self.assertIn("match reply rejected", candidate.stop_reason)

	def test_a_chosen_asin_that_is_only_a_bundle_is_rejected(self):
		candidate = self.matched([ONE, PHRASES, {"results": [{"asin": "B0RED", "same_product": True, "kind": "bundle", "reason": "x"}], "chosen": "B0RED", "other_brand": None}])
		self.assertIn("match reply rejected", candidate.stop_reason)

	def test_a_result_without_a_kind_is_rejected(self):
		candidate = self.matched([ONE, PHRASES, {"results": [{"asin": "B0RED", "same_product": False, "reason": "x"}], "chosen": None, "other_brand": None}])
		self.assertIn("match reply rejected", candidate.stop_reason)

	def test_match_spends_no_keepa(self):
		with patch("alaiy_os_connector_keepa.keepa.product.get_products") as keepa:
			self.matched([ONE, PHRASES, CHOSEN, ALL_PAIRED])
		keepa.assert_not_called()

	def test_a_reply_with_a_null_asin_is_rejected(self):
		candidate = self.matched([ONE, PHRASES, {"results": [{"asin": None, "same_product": True, "kind": "same", "reason": "x"}], "chosen": None, "other_brand": None}])
		self.assertIn("match reply rejected", candidate.stop_reason)

	def test_a_missing_buy_box_is_named(self):
		candidate = self.matched([ONE, PHRASES, CHOSEN, ALL_PAIRED], buy_box={"B0RED": None, "B0GRN": 649.0})
		rows = {row.variant_id: row for row in candidate.variants}
		self.assertIn("buy_box", frappe.parse_json(rows["61"].missing))
		self.assertNotIn("buy_box", frappe.parse_json(rows["63"].missing or "[]"))

	def test_a_long_amazon_title_is_kept(self):
		long_title = "BLUETAILS Pet Vocal Dog Plush Toy for Chewing & Play | Bite Resistant Molar Pet Toy for Dogs & Cats | Footprint Chicken Legs Design - 0.03 kg"
		candidate = self.matched([ONE, PHRASES, CHOSEN, ALL_PAIRED], results=[dict(RESULTS[0], title=long_title)])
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
		replies = [ONE, PHRASES, CHOSEN, ALL_PAIRED]

		def ask(system, user, images=(), **kwargs):
			calls.append(list(images))
			return replies[len(calls) - 1]

		self.matched(ask)
		self.assertEqual([label for label, _ in calls[1]], ["Design photo"])
		self.assertEqual([label for label, _ in calls[2]], ["NayaGlobal design", "Amazon result B0RED"])
		self.assertIn("Amazon variant B0GRN", [label for label, _ in calls[3]])

	def test_the_family_call_sends_no_more_images_than_the_limit(self):
		set_single("Sales Engine Settings", {"match_max_images": 2})
		results = [dict(RESULTS[0], asin=f"B0R{n}", image_url=f"https://x/{n}.jpg") for n in range(3)]
		reply = {"results": [{"asin": r["asin"], "same_product": False, "kind": "other", "reason": "no"} for r in results], "chosen": None, "other_brand": None}
		calls = []

		def ask(system, user, images=(), **kwargs):
			calls.append((user, list(images)))
			return [ONE, PHRASES, reply][len(calls) - 1]

		self.matched(ask, results=results)
		user, images = calls[2]
		self.assertEqual(len(images), 2)
		self.assertIn("B0R2", user)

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
		candidate = self.matched([ONE, PHRASES, CHOSEN, ALL_PAIRED], branded({"B0RED": "Petco", "B0GRN": "Generic"}))
		rows = {row.variant_id: row for row in candidate.variants}
		self.assertEqual((rows["61"].passed, rows["63"].passed), (0, 1))
		fail = [c for c in candidate.checks if c.check == "Brand on Amazon" and c.variant_id == "61"][0]
		self.assertEqual(fail.result, "fail")
		self.assertIn("Petco", fail.reason)

	def test_generic_in_any_case_and_our_own_brand_pass(self):
		set_single("Sales Engine Settings", {"listing_brand": "Naya Pets"})
		candidate = self.matched([ONE, PHRASES, CHOSEN, ALL_PAIRED], branded({"B0RED": " GENERIC ", "B0GRN": "naya pets"}))
		rows = {row.variant_id: row for row in candidate.variants}
		self.assertEqual((rows["61"].passed, rows["63"].passed), (1, 1))

	def test_no_listing_brand_setting_allows_only_unbranded_or_generic(self):
		set_single("Sales Engine Settings", {"listing_brand": None})
		candidate = self.matched([ONE, PHRASES, CHOSEN, ALL_PAIRED], branded({"B0RED": None, "B0GRN": "Acme"}))
		rows = {row.variant_id: row for row in candidate.variants}
		self.assertEqual((rows["61"].passed, rows["63"].passed), (1, 0))

	def test_offer_counts_reads_each_asin_and_leaves_failures_unknown(self):
		reply = {"responses": [
			{"status": {"statusCode": 200}, "request": {"Asin": "B0A"}, "body": {"payload": {"ASIN": "B0A", "Summary": {"TotalOfferCount": 3}}}},
			{"status": {"statusCode": 429}, "request": {"Asin": "B0B"}, "body": {}},
		]}
		from sales_engine.tests.test_listing_draft import store_connection

		store_connection()
		with patch("sales_engine.sourcing.amazon.SpApiClient") as client:
			client.return_value.post.return_value = reply
			self.assertEqual(amazon.offer_counts(["B0A", "B0B", "B0C"]), {"B0A": 3, "B0B": None, "B0C": None})
		body = client.return_value.post.call_args.kwargs["body"]
		self.assertEqual([r["uri"] for r in body["requests"]], [f"/products/pricing/v0/items/{a}/offers" for a in ("B0A", "B0B", "B0C")])

	def test_describe_reads_the_brand(self):
		item = {"asin": "B0X", "summaries": [{"itemName": "Ball", "brand": "Acme"}]}
		self.assertEqual(amazon.describe(item)["brand"], "Acme")

	def test_a_blank_other_brand_is_no_brand(self):
		candidate = self.matched([ONE, PHRASES, {**CHOSEN, "other_brand": "  "}, ALL_PAIRED])
		self.assertEqual(candidate.status, "Matched")
		self.assertEqual([c.result for c in candidate.checks if c.check == "Brand on product"], ["pass"])

	def test_an_other_brand_that_is_not_text_is_rejected(self):
		candidate = self.matched([ONE, PHRASES, {**CHOSEN, "other_brand": True}])
		self.assertIn("match reply rejected", candidate.stop_reason)

	def test_a_reply_without_other_brand_is_rejected(self):
		reply = {key: value for key, value in CHOSEN.items() if key != "other_brand"}
		candidate = self.matched([ONE, PHRASES, reply])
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
