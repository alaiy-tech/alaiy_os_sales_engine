from unittest.mock import Mock, patch

from frappe.tests import UnitTestCase

from sales_engine.listing import copy

IDS = ["31", "32"]
PRODUCT = {"title": "Cat ball", "variants": [{"variant_id": "31", "options": {"Color": "Red"}}, {"variant_id": "32", "options": {"Color": "Blue"}}]}
PHOTOS = [("Photo 1 (variant 31)", "u1"), ("Photo 2 (variant 32)", "u2"), ("Photo 3", "u3")]


def good():
	return {
		"title_per_variant": {"31": "Cat Ball | Red", "32": "Cat Ball | Blue"},
		"bullets": ["MATERIAL - Silicone"] * 5,
		"description": "A ball that rolls.",
		"hazardous": "no",
		"keywords": "kitten toy rolling",
		"photos": [
			{"photo": 1, "use": "variant_main", "action": "keep", "remove": ""},
			{"photo": 2, "use": "variant_main", "action": "clean", "remove": "the Chinese text"},
			{"photo": 3, "use": "gallery", "action": "keep", "remove": ""},
		],
		"needs_review": [],
		"notes": [],
	}


class TestListingCopy(UnitTestCase):
	def test_good_reply_has_no_problems(self):
		self.assertEqual(copy.problems(good(), IDS, 3), [])

	def test_every_reviewer_comment_needs_a_reply(self):
		reply = good()
		self.assertEqual(len(copy.problems(reply, IDS, 3, feedback_ids=["c1", "c2"])), 1)
		reply["feedback_replies"] = [{"id": "c1", "reply": "Done."}, {"id": "c2", "reply": " "}]
		self.assertIn("c2", copy.problems(reply, IDS, 3, feedback_ids=["c1", "c2"])[0])
		reply["feedback_replies"][1]["reply"] = "Kept: the rules forbid it."
		self.assertEqual(copy.problems(reply, IDS, 3, feedback_ids=["c1", "c2"]), [])
		# No comments, no replies needed.
		self.assertEqual(copy.problems(good(), IDS, 3), [])

	def test_long_title_is_a_problem(self):
		reply = good()
		reply["title_per_variant"]["31"] = "x" * 151
		self.assertEqual(len(copy.problems(reply, IDS, 3)), 1)
		reply["title_per_variant"]["31"] = "x" * 150
		self.assertEqual(copy.problems(reply, IDS, 3), [])

	def test_four_bullets_is_a_problem(self):
		reply = good()
		reply["bullets"] = reply["bullets"][:4]
		self.assertEqual(len(copy.problems(reply, IDS, 3)), 1)

	def test_long_bullet_is_a_problem(self):
		reply = good()
		reply["bullets"][2] = "x" * 501
		self.assertEqual(len(copy.problems(reply, IDS, 3)), 1)

	def test_keywords_over_250_bytes_is_a_problem(self):
		reply = good()
		reply["keywords"] = "é" * 200
		self.assertEqual(len(copy.problems(reply, IDS, 3)), 1)

	def test_missing_variant_title_is_a_problem(self):
		reply = good()
		del reply["title_per_variant"]["32"]
		self.assertIn("32", copy.problems(reply, IDS, 3)[0])

	def test_unknown_photo_index_is_a_problem(self):
		reply = good()
		reply["photos"][2]["photo"] = 7
		self.assertTrue(copy.problems(reply, IDS, 3))

	def test_missing_photo_entry_is_a_problem(self):
		reply = good()
		reply["photos"].pop()
		self.assertTrue(copy.problems(reply, IDS, 3))

	def test_clean_without_remove_is_a_problem(self):
		reply = good()
		reply["photos"][1]["remove"] = ""
		self.assertEqual(len(copy.problems(reply, IDS, 3)), 1)

	def test_reply_with_wrong_types_is_a_problem_not_a_crash(self):
		self.assertTrue(copy.problems({"title_per_variant": [], "bullets": "x", "photos": None}, IDS, 3))

	def test_write_retries_once_then_returns_remaining_problems(self):
		bad = good()
		bad["bullets"] = []
		with patch("sales_engine.sourcing.claude.ask", side_effect=[bad, bad]) as ask:
			reply, problems = copy.write(PRODUCT, PHOTOS, Mock())
		self.assertEqual(ask.call_count, 2)
		self.assertIn("Your last reply had these problems", ask.call_args_list[1].args[1])
		self.assertEqual(ask.call_args_list[0].kwargs["model_field"], "listing_model")
		self.assertTrue(problems)
		self.assertEqual(reply["bullets"], [])

	def test_write_retries_a_reply_that_is_not_json(self):
		with patch("sales_engine.sourcing.claude.ask", side_effect=[ValueError("listing reply rejected: not JSON"), good()]) as ask:
			reply, problems = copy.write(PRODUCT, PHOTOS, Mock())
		self.assertEqual((ask.call_count, problems), (2, []))

	def test_write_stops_after_a_good_reply(self):
		with patch("sales_engine.sourcing.claude.ask", return_value=good()) as ask:
			reply, problems = copy.write(PRODUCT, PHOTOS, Mock())
		self.assertEqual((ask.call_count, problems), (1, []))

	def test_write_keeps_a_parsed_reply_when_the_retry_fails(self):
		bad = good()
		bad["bullets"] = []
		with patch("sales_engine.sourcing.claude.ask", side_effect=[bad, ValueError("listing reply rejected: not JSON")]):
			reply, problems = copy.write(PRODUCT, PHOTOS, Mock())
		self.assertEqual(reply, bad)
		self.assertIn("There must be exactly 5 bullets.", problems)
		self.assertIn("listing reply rejected: not JSON", problems)

	def test_copy_refuses_a_missing_hazardous_answer(self):
		reply = good()
		del reply["hazardous"]
		self.assertEqual(len(copy.problems(reply, IDS, 3)), 1)
		reply["hazardous"] = "maybe"
		self.assertEqual(len(copy.problems(reply, IDS, 3)), 1)


BRANDS = [{"brand": "BLUETAILS", "covers": "Pet items"}, {"brand": "BlueSailor", "covers": "Home improvement"}]


class TestBrandPick(UnitTestCase):
	def test_a_reply_must_pick_one_of_the_brands_when_they_are_offered(self):
		reply = good()
		self.assertIn("`brand` must be one of BLUETAILS, BlueSailor or none.", copy.problems(reply, IDS, 3, ["BLUETAILS", "BlueSailor"]))
		reply["brand"] = "Naya"
		self.assertTrue(copy.problems(reply, IDS, 3, ["BLUETAILS", "BlueSailor"]))
		reply["brand"] = "BLUETAILS"
		self.assertEqual(copy.problems(reply, IDS, 3, ["BLUETAILS", "BlueSailor"]), [])

	def test_no_brand_is_asked_for_when_none_are_offered(self):
		self.assertEqual(copy.problems(good(), IDS, 3), [])

	def test_none_fits_ends_the_call_without_the_other_checks(self):
		with patch("sales_engine.sourcing.claude.ask", return_value={"brand": "none"}) as ask:
			reply, problems = copy.write({**PRODUCT, "brand": None, "brands": BRANDS}, PHOTOS, Mock())
		self.assertEqual((ask.call_count, reply, problems), (1, {"brand": "none"}, []))

	def test_a_picked_brand_is_returned_with_the_copy(self):
		with patch("sales_engine.sourcing.claude.ask", return_value={**good(), "brand": "BLUETAILS"}) as ask:
			reply, problems = copy.write({**PRODUCT, "brand": None, "brands": BRANDS}, PHOTOS, Mock())
		self.assertEqual((ask.call_count, reply["brand"], problems), (1, "BLUETAILS", []))
