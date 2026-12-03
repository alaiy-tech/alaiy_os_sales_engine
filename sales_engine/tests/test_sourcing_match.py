import copy
from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase

from sales_engine.sourcing import amazon, lens, match
from sales_engine.sourcing.common import NotSet
from sales_engine.tests.sourcing_fixtures import STORE, gated, new_run, no_commit, product, set_brands, set_single, set_up_store, variant

BALL = product("7001", [variant("61", "Red"), variant("62", "Blue"), variant("63", "Green")])
P61, P62, P63, GALLERY = (f"https://img.example.test/{n}.jpg" for n in ("61", "62", "63", "7001"))


def found(asin, by=P61, title="Cat ball"):
	return {"asin": asin, "title": title, "image_url": f"https://x/{asin}.jpg", "found_by": by}


RESULTS = [found("B0RED")]
FAMILY = {
	"parent_asin": "B0PARENT",
	"children": [
		{"asin": "B0RED", "title": "Cat ball red", "image_url": "https://x/r.jpg", "product_type": "PET_TOY", "attributes": {"color": "Red"}},
		{"asin": "B0GRN", "title": "Cat ball green", "image_url": "https://x/g.jpg", "product_type": "PET_TOY", "attributes": {"color": "Green"}},
		{"asin": "B0BLK", "title": "Cat ball black", "image_url": "https://x/b.jpg", "product_type": "PET_TOY", "attributes": {"color": "Black"}},
	],
}
BUY_BOX = {"B0RED": 693.0, "B0GRN": 649.0, "B0BLK": None}


def judge(asin, same=True, kind="same", other_brand=None, reason="same ribbed shell"):
	return {"results": [{"asin": asin, "same_product": same, "kind": kind, "reason": reason}], "chosen": asin if same and kind == "same" else None, "other_brand": other_brand}


CHOSEN = judge("B0RED")
NOT_SAME = judge("B0RED", same=False, kind="other", reason="a dog toy")


def pairs(*rows):
	return {"pairs": [{"variant_id": v, "asin": a, "reason": "colour"} for v, a in rows]}


def branded(brands):
	family = copy.deepcopy(FAMILY)
	for child in family["children"]:
		child["brand"] = brands.get(child["asin"])
	return family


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
		frappe.clear_document_cache("Supplier Catalogue API Settings", "Supplier Catalogue API Settings")
		frappe.clear_document_cache("Sourcing Gates", "Sourcing Gates")

	def matched(self, by_photo, replies=(), family=FAMILY, buy_box=BUY_BOX, offers=None, items=()):
		self.run_doc = new_run()
		search = by_photo if callable(by_photo) else (lambda url: list(by_photo.get(url, [])))
		with (
			patch("sales_engine.sourcing.lens.search", side_effect=search) as self.search,
			patch("sales_engine.sourcing.amazon.family", side_effect=family if callable(family) else (lambda asin: family)) as self.family,
			patch("sales_engine.sourcing.amazon.buy_box", return_value=buy_box),
			patch("sales_engine.sourcing.amazon.offer_counts", return_value=offers or {}),
			patch("sales_engine.sourcing.amazon.read_items", return_value=list(items)),
			patch("sales_engine.sourcing.claude.ask", side_effect=list(replies)) as self.ask,
		):
			match.run(self.run_doc)
		return frappe.get_doc("Sourcing Candidate", self.candidate.name)

	def rows(self, candidate):
		return {row.variant_id: row for row in candidate.variants}

	def change_product(self, change):
		data = frappe.parse_json(self.candidate.product_data)
		change(data)
		frappe.db.set_value("Sourcing Candidate", self.candidate.name, "product_data", frappe.as_json(data))

	def test_a_crash_late_in_a_card_keeps_its_searches_and_answers_for_the_retry(self):
		results = {P61: RESULTS, P62: [found("B0BLU", by=P62)]}

		def family(asin):
			if asin == "B0BLU":
				raise RuntimeError("SP-API is down")
			return FAMILY

		candidate = self.matched(results, [CHOSEN, pairs(("61", "B0RED")), judge("B0BLU")], family=family)
		self.assertEqual((candidate.status, candidate.retry), ("Stopped", 1))
		frappe.db.set_value("Sourcing Candidate", self.candidate.name, {"status": "Shortlisted", "retry": 0})
		blue = copy.deepcopy(FAMILY)
		blue["children"].append({"asin": "B0BLU", "title": "Cat ball blue", "image_url": "https://x/u.jpg", "product_type": "PET_TOY", "attributes": {"color": "Blue"}})

		def no_search(url):
			raise AssertionError(f"searched {url} again")

		candidate = self.matched(no_search, [pairs(("62", "B0BLU"))], family=lambda asin: blue if asin == "B0BLU" else FAMILY)
		rows = self.rows(candidate)
		self.assertEqual((candidate.status, rows["61"].asin, rows["62"].asin), ("Matched", "B0RED", "B0BLU"))
		self.assertEqual(self.ask.call_count, 1)
		self.assertNotIn("lens_searches", frappe.parse_json(self.run_doc.summary)["match"])
		self.assertEqual(frappe.parse_json(self.run_doc.summary)["match"]["claude_calls"], 1)

	def test_a_saved_search_older_than_a_week_is_searched_again(self):
		self.matched({P61: RESULTS}, [CHOSEN, pairs(("61", "B0RED"))])
		frappe.db.sql("update `tabSourcing Cache` set modified = date_sub(now(), interval 8 day)")
		frappe.db.set_value("Sourcing Candidate", self.candidate.name, "status", "Shortlisted")
		frappe.db.set_value("Sourcing Candidate Variant", {"parent": self.candidate.name}, "passed", 1)
		self.matched({P61: RESULTS}, [CHOSEN, pairs(("61", "B0RED"))])
		self.assertEqual(frappe.parse_json(self.run_doc.summary)["match"]["lens_searches"], 4)

	def test_each_image_is_searched_once(self):
		self.matched({})
		self.assertEqual(sorted(call.args[0] for call in self.search.call_args_list), sorted([P61, P62, P63, GALLERY]))
		self.assertEqual(frappe.parse_json(self.run_doc.summary)["match"]["lens_searches"], 4)
		self.ask.assert_not_called()

	def test_no_lens_results_fails_for_good(self):
		candidate = self.matched({P61: RESULTS}, [NOT_SAME])
		rows = self.rows(candidate)
		self.assertEqual((rows["62"].passed, rows["62"].new_listing), (0, 0))
		self.assertIn("no similar Amazon.in item to judge demand on", [c.reason for c in candidate.checks if c.variant_id == "62"])
		self.assertEqual((rows["61"].passed, rows["61"].new_listing), (1, 1))

	def test_a_card_failing_only_for_good_reasons_stops_without_retry(self):
		candidate = self.matched({})
		self.assertEqual((candidate.status, candidate.retry), ("Stopped", 0))
		candidate = frappe.get_doc("Sourcing Candidate", self.candidate.name)
		frappe.db.set_value("Sourcing Candidate", candidate.name, "status", "Shortlisted")
		frappe.db.set_value("Sourcing Candidate Variant", {"parent": candidate.name}, "passed", 1)
		results = {P61: RESULTS, P62: [found("B0RED", by=P62)], P63: [found("B0RED", by=P63)]}
		candidate = self.matched(results, [CHOSEN, pairs(("61", "B0RED")), CHOSEN, pairs(("62", "B0RED")), CHOSEN, pairs(("63", "B0RED"))], family=branded({"B0RED": "Petco"}))
		self.assertEqual((candidate.status, candidate.retry), ("Stopped", 0))

	def test_a_rejected_reply_on_every_group_stops_for_retry(self):
		bad = {"results": "nonsense"}
		candidate = self.matched({P61: RESULTS, P62: RESULTS, P63: RESULTS}, [bad, bad, bad])
		self.assertEqual((candidate.status, candidate.retry), ("Stopped", 1))

	def test_a_groups_check_never_sees_a_siblings_first_photo_results(self):
		self.change_product(lambda data: data.update({"images": [P62, GALLERY]}))
		self.matched({P61: [found("B0RED")], P62: [found("B0SIB", by=P62)], GALLERY: [found("B0GAL", by=GALLERY)]}, [NOT_SAME, NOT_SAME])
		first_check = self.ask.call_args_list[0].args[1]
		self.assertNotIn("B0SIB", first_check)
		self.assertLess(first_check.index("B0RED"), first_check.index("B0GAL"))

	def test_a_group_matches_and_pairs_inside_its_family(self):
		candidate = self.matched({P61: RESULTS}, [CHOSEN, pairs(("61", "B0RED"))])
		rows = self.rows(candidate)
		self.assertEqual((rows["61"].asin, rows["61"].buy_box, rows["61"].new_listing, rows["61"].match_reason), ("B0RED", 693.0, 0, "same ribbed shell"))
		self.assertEqual((rows["62"].passed, rows["63"].passed), (0, 0))
		self.assertEqual([(m.asin, m.kind, m.found_by, m.group_photo, m.chosen) for m in candidate.matches], [("B0RED", "same", P61, P61, 1)])
		self.assertEqual((candidate.status, candidate.new_listing), ("Matched", 0))
		self.assertEqual(frappe.parse_json(self.run_doc.summary)["match"]["claude_calls"], 2)

	def test_gallery_results_are_judged_after_the_groups_own(self):
		self.matched({P61: [found("B0RED")], GALLERY: [found("B0GAL", by=GALLERY)]}, [NOT_SAME, NOT_SAME, NOT_SAME])
		user = self.ask.call_args_list[0].args[1]
		self.assertLess(user.index("B0RED"), user.index("B0GAL"))
		self.assertEqual(self.ask.call_count, 3)

	def test_no_same_item_makes_the_group_a_new_listing(self):
		candidate = self.matched({P61: RESULTS}, [NOT_SAME])
		row = self.rows(candidate)["61"]
		self.assertEqual((row.new_listing, row.evidence_asin, row.match_reason, row.asin), (1, None, "no Amazon.in listing is the same item", None))

	def test_a_pack_with_the_item_is_evidence(self):
		candidate = self.matched({P61: RESULTS}, [judge("B0RED", same=False, kind="bundle")])
		row = self.rows(candidate)["61"]
		self.assertEqual((row.new_listing, row.evidence_asin, row.match_reason), (1, "B0RED", "the item is sold only inside a pack"))

	def test_a_family_with_no_offers_is_a_new_listing(self):
		candidate = self.matched({P61: RESULTS}, [CHOSEN], buy_box={"B0RED": None, "B0GRN": None, "B0BLK": None}, offers={"B0RED": 0, "B0GRN": 0, "B0BLK": 0})
		row = self.rows(candidate)["61"]
		self.assertEqual((row.new_listing, row.evidence_asin, row.match_reason), (1, "B0RED", "listing has no offers"))
		self.assertEqual(self.ask.call_count, 1)

	def test_unreadable_offers_stop_the_card_for_retry(self):
		candidate = self.matched({P61: RESULTS}, [CHOSEN], buy_box={"B0RED": None, "B0GRN": None, "B0BLK": None}, offers={"B0RED": 0, "B0GRN": None, "B0BLK": 0})
		self.assertEqual((candidate.status, candidate.retry), ("Stopped", 1))
		self.assertIn("could not read the Amazon offers", candidate.stop_reason)
		self.assertIn("could not read the Amazon offers", self.run_doc.errors)

	def test_a_listing_amazon_cannot_read_falls_back_to_the_next_same_listing(self):
		reply = {"results": [{"asin": "B0GONE", "same_product": True, "kind": "same", "reason": "gone"}, {"asin": "B0RED", "same_product": True, "kind": "same", "reason": "same shell"}], "chosen": "B0GONE", "other_brand": None}
		self.matched({P61: [found("B0GONE"), found("B0RED")]}, [reply, pairs(("61", "B0RED"))], family=lambda asin: None if asin == "B0GONE" else FAMILY)
		row = self.rows(frappe.get_doc("Sourcing Candidate", self.candidate.name))["61"]
		self.assertEqual((row.asin, row.new_listing, row.match_reason), ("B0RED", 0, "same shell"))

	def test_a_listing_amazon_cannot_read_at_all_is_a_new_listing_with_evidence(self):
		candidate = self.matched({P61: RESULTS}, [CHOSEN], family=lambda asin: None)
		row = self.rows(candidate)["61"]
		self.assertEqual((row.passed, row.new_listing, row.evidence_asin, row.match_reason), (1, 1, "B0RED", "Amazon's catalogue cannot read this listing"))

	def test_a_generic_same_listing_is_joined_before_a_branded_one(self):
		reply = {"results": [{"asin": "B0ELB", "same_product": True, "kind": "same", "reason": "same"}, {"asin": "B0GEN", "same_product": True, "kind": "same", "reason": "same too"}], "chosen": "B0ELB", "other_brand": None}
		items = [{"asin": "B0ELB", "summaries": [{"brand": "ELBME"}]}, {"asin": "B0GEN", "summaries": [{"brand": "Generic"}]}]
		self.matched({P61: [found("B0ELB"), found("B0GEN")]}, [reply, pairs(("61", "B0RED"))], items=items)
		self.assertEqual(self.family.call_args.args[0], "B0GEN")

	def test_another_brand_fails_only_that_group(self):
		candidate = self.matched({P61: RESULTS, P62: RESULTS}, [judge("B0RED", other_brand="Disney logo"), NOT_SAME])
		rows = self.rows(candidate)
		self.assertEqual((rows["61"].passed, rows["62"].passed, rows["62"].new_listing), (0, 1, 1))
		self.assertIn("another brand on the product: Disney logo", [c.reason for c in candidate.checks if c.variant_id == "61"])
		self.assertEqual(candidate.status, "Matched")

	def test_another_brand_on_every_group_stops_the_card_for_good(self):
		brand = judge("B0RED", other_brand="Disney logo")
		candidate = self.matched({P61: RESULTS, P62: RESULTS, P63: RESULTS}, [brand, brand, brand])
		self.assertEqual((candidate.status, candidate.retry, candidate.stopped_step), ("Stopped", 0, "match"))
		self.assertIn("Disney", candidate.stop_reason)

	def test_a_rejected_reply_fails_only_that_group_and_is_logged(self):
		candidate = self.matched({P61: RESULTS, P62: RESULTS}, [{"results": "nonsense"}, NOT_SAME])
		rows = self.rows(candidate)
		self.assertEqual((rows["61"].passed, rows["62"].new_listing), (0, 1))
		self.assertIn("match reply rejected", self.run_doc.errors)
		self.assertEqual(candidate.status, "Matched")

	def test_used_up_searches_stop_the_step_and_leave_the_card_waiting(self):
		def used_up(url):
			raise lens.SearchesUsedUp("SerpApi searches used up")

		with self.assertRaisesRegex(NotSet, r"SerpApi searches used up; 1 cards still waiting"):
			self.matched(used_up)
		candidate = frappe.get_doc("Sourcing Candidate", self.candidate.name)
		self.assertEqual((candidate.status, len(candidate.matches)), ("Shortlisted", 0))

	def test_a_variant_without_a_photo_fails(self):
		def no_green_photo(data):
			data["images"] = []
			data["variants"][2]["image"] = None

		self.change_product(no_green_photo)
		candidate = self.matched({})
		row = self.rows(candidate)["63"]
		self.assertEqual(row.passed, 0)
		self.assertIn("no photo to search with", [c.reason for c in candidate.checks if c.variant_id == "63"])

	def test_a_child_asin_is_paired_once_per_card(self):
		candidate = self.matched({P61: RESULTS, P62: RESULTS}, [CHOSEN, pairs(("61", "B0RED")), CHOSEN, pairs(("62", "B0RED"))])
		rows = self.rows(candidate)
		self.assertEqual((rows["61"].asin, rows["62"].passed), ("B0RED", 0))
		self.assertIn("already paired with variant 61", [c.reason for c in candidate.checks if c.variant_id == "62"])

	def test_matching_again_starts_clean(self):
		self.matched({P61: RESULTS}, [NOT_SAME])
		frappe.db.delete("Sourcing Cache")
		frappe.db.set_value("Sourcing Candidate", self.candidate.name, "status", "Shortlisted")
		frappe.db.set_value("Sourcing Candidate Variant", {"parent": self.candidate.name}, "passed", 1)
		candidate = self.matched({P61: RESULTS}, [CHOSEN, pairs(("61", "B0RED"))])
		row = self.rows(candidate)["61"]
		self.assertEqual((row.new_listing, row.evidence_asin, row.match_reason, row.asin), (0, None, "same ribbed shell", "B0RED"))
		self.assertEqual(len(candidate.matches), 1)

	def test_an_already_sold_child_is_dropped(self):
		frappe.get_doc({"doctype": "Amazon Product Listing", "name": "_T-SOLD", "sku": "_T-SOLD", "connection": STORE, "asin": "B0RED", "title": "Mine"}).db_insert()
		candidate = self.matched({P61: RESULTS}, [CHOSEN, pairs(("61", "B0RED"))])
		row = self.rows(candidate)["61"]
		self.assertEqual(row.passed, 0)
		self.assertIn("already sold", [c.reason for c in candidate.checks if c.variant_id == "61"])

	def test_a_missing_buy_box_is_named(self):
		candidate = self.matched({P61: RESULTS, P63: [found("B0GRN", by=P63)]}, [CHOSEN, pairs(("61", "B0RED")), judge("B0GRN"), pairs(("63", "B0GRN"))], buy_box={"B0RED": None, "B0GRN": 649.0, "B0BLK": None})
		rows = self.rows(candidate)
		self.assertIn("buy_box", frappe.parse_json(rows["61"].missing))
		self.assertNotIn("buy_box", frappe.parse_json(rows["63"].missing or "[]"))

	def test_a_listing_with_another_brand_fails_the_variant(self):
		candidate = self.matched({P61: RESULTS}, [CHOSEN, pairs(("61", "B0RED"))], family=branded({"B0RED": "Petco"}))
		fail = [c for c in candidate.checks if c.check == "Brand on Amazon" and c.variant_id == "61"][0]
		self.assertEqual(fail.result, "fail")
		self.assertIn("Petco", fail.reason)

	def test_generic_in_any_case_and_our_own_brand_pass(self):
		set_brands(("Naya Pets", "Pet toys"))
		candidate = self.matched({P61: RESULTS, P63: [found("B0GRN", by=P63)]}, [CHOSEN, pairs(("61", "B0RED")), judge("B0GRN"), pairs(("63", "B0GRN"))], family=branded({"B0RED": " GENERIC ", "B0GRN": "naya pets"}))
		rows = self.rows(candidate)
		self.assertEqual((rows["61"].passed, rows["63"].passed), (1, 1))

	def test_match_spends_no_keepa(self):
		with patch("alaiy_os_connector_keepa.keepa.product.get_products") as keepa:
			self.matched({P61: RESULTS}, [CHOSEN, pairs(("61", "B0RED"))])
		keepa.assert_not_called()

	def test_the_photo_check_sends_labelled_images_up_to_the_limit(self):
		set_single("Sales Engine Settings", {"match_max_images": 2})
		results = [found(f"B0R{n}") for n in range(3)]
		reply = {"results": [{"asin": r["asin"], "same_product": False, "kind": "other", "reason": "no"} for r in results], "chosen": None, "other_brand": None}
		self.matched({P61: results}, [reply])
		labels = [label for label, _ in self.ask.call_args.args[2]]
		self.assertEqual(labels, ["NayaGlobal photo", "Amazon listing B0R0"])
		self.assertNotIn("B0R1", self.ask.call_args.args[1])


	def cat_ball(self):
		colours = {"71": "Red", "72": "Blue", "73": "Green", "74": "Yellow", "75": "Purple"}
		self.candidate = gated(product("7002", [{**variant(v, colour), "image": None} for v, colour in colours.items()]))
		family = {"parent_asin": "B0PARENT", "children": [
			{"asin": asin, "title": f"Cat ball {colour}", "image_url": f"https://x/{asin}.jpg", "product_type": "PET_TOY", "attributes": {"color": colour}}
			for asin, colour in (("B0RED", "Red"), ("B0BLU", "Blue"), ("B0GRN", "Green"))
		]}
		cat_photo = "https://img.example.test/7002.jpg"
		reply = pairs(("71", "B0RED"), ("72", "B0BLU"), ("73", "B0GRN"), ("74", None), ("75", None))
		return self.matched({cat_photo: [found("B0RED", by=cat_photo)]}, [CHOSEN, reply], family=family, buy_box={"B0RED": 693.0, "B0BLU": 649.0, "B0GRN": 700.0})

	def test_unpaired_variants_of_a_matched_family_become_new_listings(self):
		candidate = self.cat_ball()
		rows = self.rows(candidate)
		self.assertEqual([(rows[v].asin, rows[v].new_listing, rows[v].passed) for v in ("71", "72", "73")], [("B0RED", 0, 1), ("B0BLU", 0, 1), ("B0GRN", 0, 1)])
		for v in ("74", "75"):
			self.assertEqual((rows[v].asin, rows[v].new_listing, rows[v].passed, rows[v].evidence_asin), (None, 1, 1, "B0RED"))
			self.assertEqual(rows[v].match_reason, "no variant of the Amazon family is this one")
		self.assertEqual((candidate.status, candidate.new_listing), ("Matched", 1))
		self.assertEqual([m.asin for m in candidate.matches], ["B0RED"])
		self.assertNotIn("no matching Amazon variant", [c.reason for c in candidate.checks])

	def test_cat_ball_sells_three_on_the_family_and_drafts_a_family_of_two(self):
		from sales_engine.listing import draft
		from sales_engine.sourcing import demand, price
		from sales_engine.tests.test_listing_draft import reply, schema, store_connection
		from sales_engine.tests.test_sourcing_demand import keepa_product

		candidate = self.cat_ball()
		set_single("Keepa Connector Settings", {"keepa_default_domain": 10})
		products = {"B0RED": keepa_product(bsr=9000), "B0BLU": keepa_product(bsr=4000), "B0GRN": keepa_product(monthly_sold=50, bsr=20000)}
		with patch("sales_engine.sourcing.demand.get_products", return_value=products) as keepa:
			demand.run(new_run())
		self.assertEqual(sorted(keepa.call_args.args[0]), ["B0BLU", "B0GRN", "B0RED"])
		candidate.reload()
		rows = self.rows(candidate)
		self.assertEqual([rows[v].passed for v in ("71", "72", "73", "74", "75")], [1, 1, 0, 1, 1])
		self.assertEqual([(rows[v].similar_asin, rows[v].bsr) for v in ("74", "75")], [("B0BLU", 4000)] * 2)

		store_connection()
		candidate.status = "Shown"
		for row in candidate.variants:
			if row.passed:
				row.update({"nlc": 270.3, "sva": 519.2, "asp": 649})
				price.make_item(candidate, row)
		candidate.save(ignore_permissions=True)
		with (
			patch("sales_engine.listing.copy.write", return_value=(reply(title_per_variant={"74": "Cat Ball Yellow", "75": "Cat Ball Purple"}), [])),
			patch("sales_engine.listing.images.edit", side_effect=lambda url, instruction, name: f"/files/e-{name}"),
			patch("sales_engine.listing.images.check", return_value=(True, "")),
			patch("sales_engine.sourcing.claude.image_bytes", return_value=(b"jpeg", "image/jpeg")),
			patch("sales_engine.sourcing.amazon.read_items", return_value=[{"asin": "B0BLU", "productTypes": [{"productType": "PET_TOY"}]}]),
			patch("alaiy_os_connector_amazon_sp_api.spapi.product_types.get_definition", return_value=schema()),
		):
			skus, _ = draft.draft(candidate)
		self.assertEqual(skus, [rows["74"].item, rows["75"].item])
		children = frappe.get_all("Amazon Product Listing", {"parent_listing": draft.parent_sku(candidate)}, pluck="name", order_by="name")
		self.assertEqual(children, sorted(skus))
		self.assertFalse(any(frappe.db.exists("Amazon Product Listing", rows[v].item) for v in ("71", "72")))
		self.assertEqual(frappe.db.get_value("Amazon Product Listing", draft.parent_sku(candidate), "variation_theme"), "COLOR")

class TestChooseFamily(IntegrationTestCase):
	def chosen(self, reply, results=RESULTS):
		with patch("sales_engine.sourcing.claude.ask", return_value=reply):
			return match.choose_family({"title": "Ball", "image_url": P61}, results, 31)

	def test_a_rejected_reply_says_so(self):
		bad = [
			{"results": [{"asin": "B0RED", "same_product": True, "kind": "same", "reason": "x"}], "chosen": "B0NOPE", "other_brand": None},
			{"results": [{"asin": None, "same_product": True, "kind": "same", "reason": "x"}], "chosen": None, "other_brand": None},
			{"results": [{"asin": "B0RED", "same_product": False, "reason": "x"}], "chosen": None, "other_brand": None},
			{"results": [{"asin": "B0RED", "same_product": True, "kind": "bundle", "reason": "x"}], "chosen": "B0RED", "other_brand": None},
			{"results": [{"asin": "B0RED", "same_product": True, "kind": "same", "reason": "x"}], "chosen": None, "other_brand": None},
			{**CHOSEN, "other_brand": True},
			{key: value for key, value in CHOSEN.items() if key != "other_brand"},
		]
		for reply in bad:
			self.assertRaisesRegex(ValueError, "match reply rejected", self.chosen, reply)

	def test_a_blank_other_brand_is_no_brand(self):
		self.assertEqual(self.chosen({**CHOSEN, "other_brand": "  "})[2], None)


class TestAmazonHelpers(IntegrationTestCase):
	def setUp(self):
		frappe.db.savepoint("before_test")
		self.no_commit = no_commit()
		self.no_commit.start()
		set_up_store()

	def tearDown(self):
		self.no_commit.stop()
		frappe.db.rollback(save_point="before_test")

	def test_offer_counts_reads_each_asin_and_leaves_failures_unknown(self):
		from sales_engine.tests.test_listing_draft import store_connection

		store_connection()
		reply = {"responses": [
			{"status": {"statusCode": 200}, "request": {"Asin": "B0A"}, "body": {"payload": {"ASIN": "B0A", "Summary": {"TotalOfferCount": 3}}}},
			{"status": {"statusCode": 429}, "request": {"Asin": "B0B"}, "body": {}},
		]}
		with patch("sales_engine.sourcing.amazon.SpApiClient") as client:
			client.return_value.post.return_value = reply
			self.assertEqual(amazon.offer_counts(["B0A", "B0B", "B0C"]), {"B0A": 3, "B0B": None, "B0C": None})

	def test_family_is_none_when_amazon_returns_no_item(self):
		with patch("sales_engine.sourcing.amazon.read_items", return_value=[]):
			self.assertIsNone(amazon.family("B0GONE"))

	def test_a_reply_with_text_around_the_json_is_read(self):
		from types import SimpleNamespace

		from sales_engine.sourcing import claude

		wrapped = SimpleNamespace(stop_reason="end_turn", content=[SimpleNamespace(type="text", text='Here is my answer:\n{"results": [], "note": "a {brace} inside"}\nHope this helps.')])
		with patch("sales_engine.sourcing.claude.anthropic.Anthropic") as client:
			client.return_value.messages.create.return_value = wrapped
			self.assertEqual(claude.ask("system", "user"), {"results": [], "note": "a {brace} inside"})

	def test_describe_reads_the_brand(self):
		self.assertEqual(amazon.describe({"asin": "B0X", "summaries": [{"itemName": "Ball", "brand": "Acme"}]})["brand"], "Acme")

	def test_a_reply_cut_off_at_the_token_limit_says_so(self):
		from types import SimpleNamespace

		from sales_engine.sourcing import claude

		cut = SimpleNamespace(stop_reason="max_tokens", content=[SimpleNamespace(type="text", text='{"pairs": [')])
		with patch("sales_engine.sourcing.claude.anthropic.Anthropic") as client:
			client.return_value.messages.create.return_value = cut
			with self.assertRaises(ValueError) as caught:
				claude.ask("system", "user")
		self.assertIn("token limit", str(caught.exception))
