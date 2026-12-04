from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase

from sales_engine.listing import draft, images
from sales_engine.sourcing import page, price
from sales_engine.sourcing.common import NotSet
from sales_engine.tests.sourcing_fixtures import STORE, gated, no_commit, product, set_brands, set_single, set_up_store, variant

CAT = product("3001", [variant("31", "Red"), variant("32", "Blue")])
RED, BLUE, SHARED = "https://img.example.test/31.jpg", "https://img.example.test/32.jpg", "https://img.example.test/3001.jpg"


def reply(**changes):
	value = {
		"brand": "Naya",
		"title_per_variant": {"31": "Cat Ball Red", "32": "Cat Ball Blue"},
		"bullets": [f"POINT {n} - text" for n in range(1, 6)],
		"description": "A ball that rolls.",
		"hazardous": "no",
		"keywords": "kitten toy rolling",
		"photos": [
			{"photo": 1, "use": "variant_main", "action": "keep", "remove": ""},
			{"photo": 2, "use": "variant_main", "action": "clean", "remove": "the Chinese text"},
			{"photo": 3, "use": "gallery", "action": "keep", "remove": ""},
		],
		"needs_review": ["Material not given by the supplier"],
		"notes": [],
	}
	value.update(changes)
	return value


THEMES = ["COLOR", "COLOR/SIZE", "SIZE", "SCENT", "STYLE", "SIZE_NAME"]


def schema(themes=THEMES, retired=("SIZE_NAME",)):
	return {"properties": {"variation_theme": {"items": {"properties": {"name": {"enum": list(themes), "$lifecycle": {"enumDeprecated": list(retired)}}}}}}}


def store_connection():
	from alaiy_os_connector_amazon_sp_api import connections

	connections.create(STORE, region="EU")
	frappe.db.set_value("Amazon Connection", STORE, "primary_marketplace", "A21TJRUUN4KGV")


def shown_gap():
	candidate = gated(CAT)
	candidate.status = "Shown"
	candidate.new_listing = 1
	for row in candidate.variants:
		row.update({"passed": 1, "new_listing": 1, "similar_asin": "B0SIM", "nlc": 270.3, "sva": 519.2, "asp": 649})
		price.make_item(candidate, row)
	candidate.save(ignore_permissions=True)
	return candidate


def gap_with_items():
	candidate = shown_gap()
	candidate.listing_status = "Drafted"
	candidate.save(ignore_permissions=True)
	return candidate


def set_images(candidate, variant_id, images):
	item = next(row.item for row in candidate.variants if row.variant_id == variant_id)
	frappe.db.set_value("Item", item, "supplier_images", frappe.as_json(images))


class TestListingDraft(IntegrationTestCase):
	def setUp(self):
		frappe.db.savepoint("before_test")
		self.no_commit = no_commit()
		self.no_commit.start()
		set_up_store()
		store_connection()
		self.candidate = shown_gap()
		# These tests clean the photos while drafting; test_photos_are_kept_for_the_review covers the default.
		frappe.db.set_single_value("Sales Engine Settings", "listing_edit_photos", 1)
		self.write = patch("sales_engine.listing.copy.write", return_value=(reply(), []))
		self.edit = patch("sales_engine.listing.images.edit", side_effect=lambda url, instruction, name: f"/files/e-{name}")
		self.check = patch("sales_engine.listing.images.check", return_value=(True, ""))
		self.read = patch("sales_engine.sourcing.amazon.read_items", return_value=[{"asin": "B0SIM", "productTypes": [{"productType": "PET_TOY"}]}])
		self.suggest = patch("alaiy_os_connector_amazon_sp_api.spapi.product_types.suggest_product_types", return_value=[{"product_type": "TOY_BALL"}])
		self.live = patch("alaiy_os_connector_amazon_sp_api.spapi.listings.create_asin", side_effect=AssertionError("live"))
		self.load = patch("sales_engine.sourcing.claude.image_bytes", return_value=(b"jpeg", "image/jpeg"))
		self.preview = patch("alaiy_os_connector_amazon_sp_api.spapi.listings.preview_asin_creation", return_value={"ready": True, "blockers": []})
		self.schema = patch("alaiy_os_connector_amazon_sp_api.spapi.product_types.get_definition", return_value=schema())
		self.mocks = {name: p.start() for name, p in [("write", self.write), ("edit", self.edit), ("check", self.check), ("read", self.read), ("suggest", self.suggest), ("live", self.live), ("load", self.load), ("preview", self.preview), ("schema", self.schema)]}

	def tearDown(self):
		for p in (self.write, self.edit, self.check, self.read, self.suggest, self.live, self.load, self.preview, self.schema):
			p.stop()
		self.no_commit.stop()
		frappe.db.rollback(save_point="before_test")
		frappe.clear_document_cache("Sales Engine Settings", "Sales Engine Settings")
		frappe.clear_document_cache("Supplier Catalogue API Settings", "Supplier Catalogue API Settings")
		frappe.clear_document_cache("Sourcing Gates", "Sourcing Gates")

	def rows(self):
		rows = frappe.get_doc("Sourcing Candidate", self.candidate.name).variants
		return {row.variant_id: frappe.get_doc("Amazon Product Listing", row.item) for row in rows if row.passed and frappe.db.exists("Amazon Product Listing", row.item)}

	def test_one_incomplete_row_per_passing_variant_before_approval(self):
		skus, _ = draft.draft(self.candidate)
		self.assertEqual(len(skus), 2)
		variants = {row.variant_id: row for row in frappe.get_doc("Sourcing Candidate", self.candidate.name).variants}
		self.assertEqual([variants[v].item for v in ("31", "32")], skus)
		self.assertEqual([frappe.db.get_value("Item", sku, "supplier_product_id") for sku in skus], ["31", "32"])
		for variant_id, row in self.rows().items():
			self.assertEqual((row.listing_status, row.connection), ("incomplete", STORE))
			self.assertEqual((row.price, row.quantity), (649, 0))
			self.assertEqual(row.product, variants[variant_id].item)
			self.assertEqual(len(row.bullet_points), 5)
			self.assertEqual([k.keyword for k in row.keywords], ["kitten toy rolling"])
		self.assertEqual(self.rows()["31"].title, "Cat Ball Red")
		self.assertIn("Material not given by the supplier", self.rows()["31"].review_notes)

	def test_the_draft_reads_the_item(self):
		item = next(row.item for row in self.candidate.variants if row.variant_id == "31")
		frappe.db.set_value("Item", item, "item_name", "Rolling cat ball")
		draft.draft(self.candidate)
		self.assertEqual(self.mocks["write"].call_args.args[0]["title"], "Rolling cat ball")

	def test_a_variant_without_an_item_is_not_drafted(self):
		frappe.db.set_value("Sourcing Candidate Variant", {"parent": self.candidate.name, "variant_id": "32"}, "item", None)
		self.candidate.reload()
		self.assertRaisesRegex(ValueError, "variant 32 has no Item", draft.draft, self.candidate)

	def test_photos_are_kept_for_the_review(self):
		frappe.db.set_single_value("Sales Engine Settings", "listing_edit_photos", 0)
		skus, log = draft.draft(self.candidate)
		self.mocks["edit"].assert_not_called()
		row = self.rows()["32"]
		# The supplier's photo, not an edit, with what the Listing Agent would clean.
		self.assertEqual((row.images[0].image_url, row.images[0].original_url, row.images[0].is_main), (BLUE, None, 1))
		plan = log[row.name]["photo_plan"]
		self.assertIn(images.WHITE, plan[BLUE])
		self.assertIn("Remove: the Chinese text", plan[BLUE])

	def test_each_variant_leads_with_its_own_photo(self):
		draft.draft(self.candidate)
		rows = self.rows()
		self.assertEqual((rows["31"].images[0].original_url, rows["31"].images[0].is_main), (RED, 1))
		self.assertEqual(rows["32"].images[0].original_url, BLUE)
		edits = {call.args[0]: call.args[1] for call in self.mocks["edit"].call_args_list}
		self.assertIn(images.WHITE, edits[RED])
		self.assertIn(images.WHITE, edits[BLUE])
		self.assertIn("Remove: the Chinese text", edits[BLUE])
		self.assertNotIn("Remove", edits[RED])

	def test_keep_gallery_photo_is_not_edited(self):
		draft.draft(self.candidate)
		self.assertNotIn(SHARED, [call.args[0] for call in self.mocks["edit"].call_args_list])
		gallery = self.rows()["31"].images[1]
		self.assertEqual((gallery.image_url, gallery.is_main), (SHARED, 0))
		self.assertFalse(gallery.original_url)

	def test_failed_edit_drops_photo_and_notes_it(self):
		self.mocks["write"].return_value = (reply(photos=[
			{"photo": 1, "use": "variant_main", "action": "keep", "remove": ""},
			{"photo": 2, "use": "variant_main", "action": "keep", "remove": ""},
			{"photo": 3, "use": "gallery", "action": "clean", "remove": "the watermark"},
		]), [])

		def edit(url, instruction, name):
			if url == SHARED:
				raise ValueError("image edit failed: no image")
			return f"/files/e-{name}"

		self.mocks["edit"].side_effect = edit
		draft.draft(self.candidate)
		for row in self.rows().values():
			self.assertEqual(len(row.images), 1)
			self.assertIn("Photo 3 dropped: image edit failed: no image", row.review_notes)

	def test_failed_check_drops_photo(self):
		self.mocks["check"].side_effect = lambda original, edited, asked: (False, "handle colour changed") if original == BLUE else (True, "")
		draft.draft(self.candidate)
		rows = self.rows()
		self.assertEqual([im.original_url for im in rows["32"].images], [None])
		self.assertEqual((rows["32"].images[0].image_url, rows["32"].images[0].is_main), (SHARED, 0))
		self.assertIn("Photo 2 dropped: handle colour changed", rows["32"].review_notes)
		self.assertIn("Variant 32 has no main photo", rows["32"].review_notes)

	def test_brand_on_product_marks_every_row_not_listable(self):
		self.mocks["write"].return_value = (reply(photos=[
			{"photo": 1, "use": "variant_main", "action": "keep", "remove": ""},
			{"photo": 2, "use": "variant_main", "action": "keep", "remove": ""},
			{"photo": 3, "use": "gallery", "action": "brand_on_product", "remove": ""},
		]), [])
		draft.draft(self.candidate)
		for row in self.rows().values():
			self.assertEqual(row.not_listable, 1)
			self.assertEqual(row.review_notes.splitlines()[0], "Not listable: another brand on the product (photo 3)")
		self.assertNotIn(SHARED, [call.args[0] for call in self.mocks["edit"].call_args_list])

	def test_product_type_from_similar_asin(self):
		draft.draft(self.candidate)
		row = self.rows()["31"]
		self.assertEqual(row.product_type, "PET_TOY")
		self.assertIn("Product type from similar ASIN B0SIM", row.review_notes)
		self.mocks["suggest"].assert_not_called()

	def test_product_type_suggested_without_a_similar_asin(self):
		frappe.db.set_value("Sourcing Candidate Variant", {"parent": self.candidate.name}, "similar_asin", None)
		self.candidate.reload()
		draft.draft(self.candidate)
		row = self.rows()["31"]
		self.assertEqual(row.product_type, "TOY_BALL")
		self.assertIn("Product type suggested by Amazon from the title", row.review_notes)

	def test_copy_problems_go_into_review_notes(self):
		self.mocks["write"].return_value = (reply(bullets=["ONE - x"] * 4), ["There must be exactly 5 bullets."])
		draft.draft(self.candidate)
		row = self.rows()["31"]
		self.assertIn("There must be exactly 5 bullets.", row.review_notes)
		self.assertEqual(len(row.bullet_points), 4)

	def test_redraft_updates_rows_in_place(self):
		draft.draft(self.candidate)
		self.mocks["write"].return_value = (reply(title_per_variant={"31": "Round Cat Ball Red", "32": "Round Cat Ball Blue"}), [])
		draft.draft(self.candidate)
		self.assertEqual(frappe.db.count("Amazon Product Listing", {"connection": STORE, "listing_status": "incomplete", "is_variation_parent": 0}), 2)
		self.assertEqual(frappe.db.count("Amazon Product Listing", {"connection": STORE, "listing_status": "incomplete", "is_variation_parent": 1}), 1)
		row = self.rows()["31"]
		self.assertEqual(row.title, "Round Cat Ball Red")
		self.assertEqual(len(row.images), 2)
		self.assertEqual(len(row.bullet_points), 5)

	def test_a_redraft_with_comments_asks_for_them_and_records_the_replies(self):
		feedback = {"current": {"title": "Cat Ball Red"}, "comments": [{"id": "c1", "text": "Shorter title"}]}
		self.mocks["write"].return_value = (reply(feedback_replies=[{"id": "c1", "reply": "Shortened the title."}]), [])
		draft.run(self.candidate.name, feedback)
		product = self.mocks["write"].call_args.args[0]
		self.assertEqual(product["reviewer_feedback"], {"current_draft": {"title": "Cat Ball Red"}, "comments": [{"id": "c1", "text": "Shorter title"}]})
		runs = frappe.parse_json(frappe.db.get_value("Sourcing Candidate", self.candidate.name, "listing_runs"))
		self.assertEqual((runs[-1]["feedback"], runs[-1]["replies"]), (["c1"], {"c1": "Shortened the title."}))
		# A draft with no comments sends none and records none.
		draft.run(self.candidate.name)
		self.assertNotIn("reviewer_feedback", self.mocks["write"].call_args.args[0])
		self.assertNotIn("feedback", frappe.parse_json(frappe.db.get_value("Sourcing Candidate", self.candidate.name, "listing_runs"))[-1])

	def test_a_failed_product_type_lookup_still_writes_the_copy(self):
		self.mocks["read"].side_effect = RuntimeError("no refresh token")
		self.mocks["suggest"].side_effect = RuntimeError("no refresh token")
		self.candidate.variants = [row for row in self.candidate.variants if row.variant_id == "31"] + [
			row for row in self.candidate.variants if row.variant_id != "31" and not row.passed
		]
		skus, _ = draft.draft(self.candidate)
		row = frappe.get_doc("Amazon Product Listing", skus[0])
		self.assertIsNone(row.product_type)
		self.assertEqual(len(row.bullet_points), 5)
		self.assertIn("No product type: Amazon couldn't be asked (no refresh token)", row.review_notes)

	def test_the_listing_writer_picks_the_brand_and_it_is_kept(self):
		draft.draft(self.candidate)
		product = self.mocks["write"].call_args.args[0]
		self.assertIsNone(product["brand"])
		self.assertEqual(product["brands"], [{"brand": "Naya", "covers": "Pet toys"}, {"brand": "BlueSailor", "covers": "Home improvement"}])
		self.assertEqual(self.rows()["31"].brand, "Naya")
		self.assertEqual(frappe.db.get_value("Sourcing Candidate", self.candidate.name, "listing_brand"), "Naya")

	def test_a_chosen_brand_is_used_and_no_pick_is_asked_for(self):
		self.candidate.db_set("listing_brand", "BlueSailor")
		self.mocks["write"].return_value = (reply(brand=None), [])
		draft.draft(self.candidate)
		product = self.mocks["write"].call_args.args[0]
		self.assertEqual(product["brand"], "BlueSailor")
		self.assertNotIn("brands", product)
		self.assertEqual(self.rows()["31"].brand, "BlueSailor")

	def test_no_brand_fits_stops_at_needs_brand_and_drafts_nothing(self):
		self.mocks["write"].return_value = ({"brand": "none"}, [])
		draft.run(self.candidate.name)
		status, error = frappe.db.get_value("Sourcing Candidate", self.candidate.name, ["listing_status", "listing_error"])
		self.assertEqual(status, "Needs brand")
		self.assertEqual(error, "This product fits none of your brands (Naya, BlueSailor). Pick the brand to list it under.")
		self.assertEqual(self.rows(), {})

	def test_a_reply_with_no_brand_fails_the_draft(self):
		self.mocks["write"].return_value = (reply(brand=None), ["`brand` must be one of Naya, BlueSailor or none."])
		self.assertRaisesRegex(ValueError, "no brand", draft.draft, self.candidate)

	def test_country_of_origin_is_written(self):
		draft.draft(self.candidate)
		extra = frappe.parse_json(self.rows()["31"].extra_attributes)
		self.assertEqual(extra["country_of_origin"], [{"value": "CN", "marketplace_id": "A21TJRUUN4KGV"}])

	def test_extra_attributes_a_person_added_are_kept(self):
		draft.draft(self.candidate)
		row = self.rows()["31"]
		row.extra_attributes = frappe.as_json({"material": [{"value": "silicone"}], "country_of_origin": [{"value": "IN"}]})
		row.save(ignore_permissions=True)
		draft.draft(self.candidate)
		extra = frappe.parse_json(self.rows()["31"].extra_attributes)
		self.assertEqual(extra["material"], [{"value": "silicone"}])
		self.assertEqual(extra["country_of_origin"][0]["value"], "CN")

	def test_no_hazard_writes_not_applicable(self):
		draft.draft(self.candidate)
		extra = frappe.parse_json(self.rows()["31"].extra_attributes)
		self.assertEqual(extra["supplier_declared_dg_hz_regulation"], [{"value": "not_applicable"}])

	def test_unsure_leaves_the_field_empty(self):
		for answer in ("unsure", "yes"):
			self.mocks["write"].return_value = (reply(hazardous=answer), [])
			draft.draft(self.candidate)
			self.assertNotIn("supplier_declared_dg_hz_regulation", frappe.parse_json(self.rows()["31"].extra_attributes))

	def test_a_later_unsure_draft_drops_our_not_applicable(self):
		draft.draft(self.candidate)
		self.mocks["write"].return_value = (reply(hazardous="unsure"), [])
		draft.draft(self.candidate)
		self.assertNotIn("supplier_declared_dg_hz_regulation", frappe.parse_json(self.rows()["31"].extra_attributes))

	def test_a_person_entered_dangerous_goods_value_survives_an_unsure_draft(self):
		draft.draft(self.candidate)
		row = self.rows()["31"]
		row.extra_attributes = frappe.as_json({"supplier_declared_dg_hz_regulation": [{"value": "ghs"}]})
		row.save(ignore_permissions=True)
		self.mocks["write"].return_value = (reply(hazardous="unsure"), [])
		draft.draft(self.candidate)
		self.assertEqual(frappe.parse_json(self.rows()["31"].extra_attributes)["supplier_declared_dg_hz_regulation"], [{"value": "ghs"}])

	def test_no_primary_marketplace_stops_the_draft(self):
		frappe.db.set_value("Amazon Connection", STORE, "primary_marketplace", None)
		self.assertRaisesRegex(ValueError, "primary marketplace", draft.draft, self.candidate)

	def test_empty_country_or_brands_stop_with_not_set(self):
		set_single("Sales Engine Settings", {"listing_country_of_origin": None})
		self.assertRaisesRegex(NotSet, "listing_country_of_origin", draft.draft, self.candidate)
		set_single("Sales Engine Settings", {"listing_country_of_origin": "CN"})
		set_brands()
		self.assertRaisesRegex(NotSet, "not set: listing_brands", draft.draft, self.candidate)

	def test_single_photo_product(self):
		set_images(self.candidate, "31", [RED])
		frappe.db.set_value("Sourcing Candidate Variant", {"parent": self.candidate.name, "variant_id": "32"}, "passed", 0)
		self.candidate.reload()
		self.mocks["write"].return_value = (reply(title_per_variant={"31": "Cat Ball Red"}, photos=[{"photo": 1, "use": "variant_main", "action": "clean", "remove": "the logo"}]), [])
		skus, _ = draft.draft(self.candidate)
		self.assertEqual(len(skus), 1)
		self.assertEqual(len(self.mocks["write"].call_args.args[1]), 1)
		row = frappe.get_doc("Amazon Product Listing", skus[0])
		self.assertEqual([(im.original_url, im.is_main) for im in row.images], [(RED, 1)])

	def test_run_marks_failed_with_the_error(self):
		self.mocks["write"].side_effect = NotSet("not set: listing_model")
		draft.run(self.candidate.name)
		status, error = frappe.db.get_value("Sourcing Candidate", self.candidate.name, ["listing_status", "listing_error"])
		self.assertEqual(status, "Failed")
		self.assertIn("listing_model", error)

	def test_error_logs_carry_the_traceback_without_frame_values(self):
		def leaky(*args, **kwargs):
			headers = {"Authorization": "Bearer SECRET-LWA"}
			raise RuntimeError(f"failed with {len(headers)} header")

		self.mocks["edit"].side_effect = leaky
		self.mocks["write"].return_value = (reply(photos=[{"photo": 1, "use": "variant_main", "action": "keep", "remove": ""}]), [])
		draft.draft(self.candidate)
		self.mocks["write"].side_effect = leaky
		draft.run(self.candidate.name)
		logs = frappe.get_all("Error Log", {"method": ("in", [f"Listing photo 1 failed for {self.candidate.name}", f"Listing draft failed for {self.candidate.name}"])}, pluck="error")
		self.assertEqual(len(logs), 2)
		for error in logs:
			self.assertIn("failed with 1 header", error)
			self.assertNotIn("SECRET-LWA", error)

	def test_run_marks_drafted(self):
		draft.run(self.candidate.name)
		self.assertEqual(frappe.db.get_value("Sourcing Candidate", self.candidate.name, "listing_status"), "Drafted")

	def test_only_new_listing_variants_are_drafted(self):
		frappe.db.set_value("Sourcing Candidate Variant", {"parent": self.candidate.name, "variant_id": "32"}, {"new_listing": 0, "asin": "B0BLUE"})
		skus, _ = draft.draft(frappe.get_doc("Sourcing Candidate", self.candidate.name))
		self.assertEqual(list(self.rows()), ["31"])
		self.assertEqual(len(skus), 1)

	def test_only_the_items_to_list_asked_for_are_drafted(self):
		red = next(row.item for row in self.candidate.variants if row.variant_id == "31")
		self.candidate.db_set("listing_items", red)
		skus, _ = draft.draft(frappe.get_doc("Sourcing Candidate", self.candidate.name))
		self.assertEqual(list(self.rows()), ["31"])
		self.assertEqual(skus, [red])

	def test_each_run_is_logged_on_the_candidate(self):
		draft.run(self.candidate.name)
		self.mocks["write"].side_effect = ValueError("no reply")
		draft.run(self.candidate.name)
		runs = frappe.parse_json(frappe.db.get_value("Sourcing Candidate", self.candidate.name, "listing_runs"))
		self.assertEqual(len(runs), 2)
		self.assertEqual((sorted(runs[0]["skus"]), runs[0]["error"]), (sorted(row.name for row in self.rows().values()), None))
		self.assertEqual(runs[1]["skus"], {})
		self.assertIn("no reply", runs[1]["error"])

	def test_a_drafted_family_asks_the_admin_once_on_its_parent(self):
		draft.run(self.candidate.name)
		draft.run(self.candidate.name)
		proposals = frappe.get_all("Sales Engine Proposal", {"sourcing_candidate": self.candidate.name}, ["kind", "sku", "status", "decider_role", "created_by_kind"])
		self.assertEqual(len(proposals), 1)
		self.assertEqual(
			(proposals[0].kind, proposals[0].sku, proposals[0].status, proposals[0].decider_role, proposals[0].created_by_kind),
			("publish_listing", draft.parent_sku(self.candidate), "Open", "Admin", "to_list"),
		)

	def test_a_single_draft_asks_on_its_own_sku(self):
		frappe.db.set_value("Sourcing Candidate Variant", {"parent": self.candidate.name, "variant_id": "32"}, "passed", 0)
		draft.run(self.candidate.name)
		red = next(row.item for row in self.candidate.variants if row.variant_id == "31")
		self.assertEqual(frappe.get_all("Sales Engine Proposal", {"sourcing_candidate": self.candidate.name}, pluck="sku"), [red])

	def test_the_log_has_the_model_and_the_photos_kept_and_dropped_per_sku(self):
		self.mocks["check"].side_effect = lambda original, edited, asked: (False, "text still there") if original == BLUE else (True, "")
		skus, log = draft.draft(self.candidate)
		self.assertEqual(list(log), skus)
		red = log[skus[0]]
		self.assertEqual((red["model"], red["error"]), ("claude-listing-test", None))
		self.assertEqual(red["photos_kept"], [image.image_url for image in self.rows()["31"].images])
		self.assertEqual(red["photos_dropped"], ["Photo 2 dropped: text still there"])

	def test_missing_setting_stops_the_draft(self):
		set_single("Sales Engine Settings", {"image_model": None})
		self.assertRaisesRegex(NotSet, "image_model", draft.draft, self.candidate)

	def test_variants_sharing_their_first_photo_share_the_main(self):
		set_images(self.candidate, "32", [RED, SHARED])
		self.mocks["write"].return_value = (reply(photos=[
			{"photo": 1, "use": "variant_main", "action": "keep", "remove": ""},
			{"photo": 2, "use": "gallery", "action": "keep", "remove": ""},
		]), [])
		draft.draft(self.candidate)
		self.assertEqual(self.mocks["write"].call_args.args[1][0][0], "Photo 1 (variants 31, 32)")
		for row in self.rows().values():
			self.assertEqual((row.images[0].original_url, row.images[0].is_main), (RED, 1))
			self.assertNotIn("has no main photo", row.review_notes)
		self.assertEqual([call.args[0] for call in self.mocks["edit"].call_args_list], [RED])

	def test_photo_that_cannot_be_loaded_is_left_out(self):
		self.mocks["load"].side_effect = lambda url, timeout: None if url == SHARED else (b"jpeg", "image/jpeg")
		self.mocks["write"].return_value = (reply(photos=[
			{"photo": 1, "use": "variant_main", "action": "keep", "remove": ""},
			{"photo": 2, "use": "variant_main", "action": "keep", "remove": ""},
		]), [])
		draft.draft(self.candidate)
		self.assertNotIn(SHARED, [url for _, url in self.mocks["write"].call_args.args[1]])
		row = self.rows()["31"]
		self.assertEqual(len(row.images), 1)
		self.assertIn(f"A photo could not be loaded and was left out: {SHARED}", row.review_notes)

	def test_any_error_in_an_edit_drops_only_that_photo(self):
		self.mocks["check"].side_effect = lambda original, edited, asked: (_ for _ in ()).throw(RuntimeError("overloaded")) if original == BLUE else (True, "")
		draft.draft(self.candidate)
		rows = self.rows()
		self.assertIn("Photo 2 dropped: overloaded", rows["32"].review_notes)
		self.assertEqual(rows["31"].images[0].original_url, RED)

	def test_a_missing_setting_during_an_edit_still_stops_the_draft(self):
		self.mocks["edit"].side_effect = NotSet("not set: vertex_service_account_key")
		self.assertRaises(NotSet, draft.draft, self.candidate)

	def test_long_keywords_are_split_into_rows_at_spaces(self):
		words = "kitty pussycat feline rodent rat fluffy furry fur teaser chaser hunting stalking simulation simulated mini small stuffed pet supplies animal accessories"
		self.mocks["write"].return_value = (reply(keywords=words), [])
		draft.draft(self.candidate)
		rows = [k.keyword for k in self.rows()["31"].keywords]
		self.assertEqual(len(rows), 2)
		self.assertTrue(all(len(row) <= 140 for row in rows))
		self.assertEqual(" ".join(rows), words)

	def test_two_new_variants_draft_one_family(self):
		skus, _ = draft.draft(self.candidate)
		parent = frappe.get_doc("Amazon Product Listing", draft.parent_sku(self.candidate))
		self.assertEqual(parent.name, f"3001-{frappe.db.get_value('Customer', self.candidate.customer, 'sku_tag')}")
		self.assertEqual((parent.is_variation_parent, parent.variation_theme, parent.price, parent.quantity, parent.product), (1, "COLOR", 0, 0, None))
		self.assertEqual((parent.listing_status, parent.connection, parent.title), ("incomplete", STORE, "Cat Ball Red"))
		self.assertEqual(len(skus), 2)
		for variant_id, colour in (("31", "Red"), ("32", "Blue")):
			child = self.rows()[variant_id]
			self.assertEqual((child.parent_listing, child.variation_theme, child.is_variation_parent, child.price), (parent.name, "COLOR", 0, 649))
			self.assertEqual(frappe.parse_json(child.extra_attributes)["color"], [{"value": colour, "marketplace_id": "A21TJRUUN4KGV"}])

	def test_the_family_theme_is_the_product_types_own_name(self):
		for variant_id, colour, size in (("31", "Red", "S"), ("32", "Red", "M")):
			frappe.db.set_value("Sourcing Candidate Variant", {"parent": self.candidate.name, "variant_id": variant_id}, "options", frappe.as_json({"Color": colour, "Size": size}))
		self.candidate.reload()
		draft.draft(self.candidate)
		self.assertEqual(frappe.db.get_value("Amazon Product Listing", draft.parent_sku(self.candidate), "variation_theme"), "COLOR/SIZE")
		self.assertEqual(self.rows()["31"].variation_theme, "COLOR/SIZE")

	def test_a_theme_the_product_type_lacks_drafts_separate_listings(self):
		self.mocks["schema"].return_value = schema(themes=["SIZE", "COLOR_NAME"], retired=["COLOR_NAME"])
		skus, _ = draft.draft(self.candidate)
		self.assertEqual(len(skus), 2)
		self.assertFalse(frappe.db.exists("Amazon Product Listing", draft.parent_sku(self.candidate)))
		for variant_id in ("31", "32"):
			row = self.rows()[variant_id]
			self.assertEqual((row.parent_listing, row.variation_theme, row.is_variation_parent), (None, None, 0))
			self.assertIn("Listed as separate products: Amazon product type PET_TOY has no variation theme for color", row.review_notes)
			self.assertNotIn("color", frappe.parse_json(row.extra_attributes))

	def test_separate_listings_each_wait_for_approval(self):
		self.mocks["schema"].return_value = schema(themes=["SIZE"], retired=[])
		with patch("sales_engine.listing.draft.ask_approval") as asked:
			draft.run(self.candidate.name)
		self.assertEqual(sorted(call.args[1] for call in asked.call_args_list), sorted(self.rows()[v].name for v in ("31", "32")))

	def test_a_theme_in_the_name_form_is_used_with_the_plain_attribute(self):
		self.mocks["schema"].return_value = schema(themes=["SIZE", "STYLE_NAME"], retired=[])
		for variant_id, value in (("31", "Cat"), ("32", "Dog")):
			frappe.db.set_value("Sourcing Candidate Variant", {"parent": self.candidate.name, "variant_id": variant_id}, "options", frappe.as_json({"Specifications": value}))
		self.candidate.reload()
		draft.draft(self.candidate)
		self.assertEqual(frappe.db.get_value("Amazon Product Listing", draft.parent_sku(self.candidate), "variation_theme"), "STYLE_NAME")
		self.assertEqual(frappe.parse_json(self.rows()["31"].extra_attributes)["style"], [{"value": "Cat", "marketplace_id": "A21TJRUUN4KGV"}])

	def test_more_option_names_have_their_own_theme(self):
		def rows(*options):
			return [frappe._dict(options=frappe.as_json(o)) for o in options]

		for name, theme in (("Pattern", "PATTERN"), ("Print", "PATTERN"), ("Material", "MATERIAL"), ("Number of items", "NUMBER_OF_ITEMS")):
			self.assertEqual(draft.variation_theme(rows({name: "A"}, {name: "B"})), theme, name)
		self.assertEqual(draft.amazon_theme("PATTERN", "STICKER_DECAL", schema(themes=["COLOR", "PATTERN_NAME"], retired=[])), "PATTERN_NAME")
		self.assertIsNone(draft.amazon_theme("STYLE", "STICKER_DECAL", schema(themes=["COLOR", "PATTERN_NAME"], retired=[])))

	def test_the_parent_leads_with_the_first_variants_main_photo(self):
		draft.draft(self.candidate)
		parent = frappe.get_doc("Amazon Product Listing", draft.parent_sku(self.candidate))
		mains = [image.image_url for image in parent.images if image.is_main]
		self.assertEqual(mains, [next(image.image_url for image in self.rows()["31"].images if image.is_main)])

	def test_one_new_variant_drafts_a_single_listing(self):
		frappe.db.set_value("Sourcing Candidate Variant", {"parent": self.candidate.name, "variant_id": "32"}, "passed", 0)
		self.candidate.reload()
		skus, _ = draft.draft(self.candidate)
		self.assertEqual(skus, [self.rows()["31"].name])
		self.assertFalse(frappe.db.exists("Amazon Product Listing", draft.parent_sku(self.candidate)))
		self.assertEqual((self.rows()["31"].parent_listing, self.rows()["31"].variation_theme), (None, None))
		self.assertNotIn("color", frappe.parse_json(self.rows()["31"].extra_attributes))

	def test_theme_from_options(self):
		def rows(*options):
			return [frappe._dict(options=frappe.as_json(o)) for o in options]

		for name, theme in (
			("Color", "COLOR"), ("Colour", "COLOR"),
			("Size", "SIZE"), ("Dimensions", "SIZE"),
			("Fragrance", "SCENT"), ("Fragrant type", "SCENT"), ("Scent", "SCENT"),
			("Specifications", "STYLE"), ("Net content", "STYLE"), ("Model", "STYLE"), ("Specification model", "STYLE"),
		):
			self.assertEqual(draft.variation_theme(rows({name: "A"}, {name: "B"})), theme, name)
		self.assertEqual(draft.variation_theme(rows({"Color": "Red", "Size": "S"}, {"Color": "Red", "Size": "M"})), "SIZE_COLOR")
		self.assertEqual(draft.variation_theme(rows({"Color": "Red", "Dimensions": "S"}, {"Color": "Red", "Dimensions": "M"})), "SIZE_COLOR")
		self.assertEqual(draft.variation_theme(rows({"Color": "Red", "Specifications": "Big"}, {"Color": "Blue", "Specifications": "Big"})), "STYLE")
		self.assertEqual(draft.variation_theme(rows({"Size": "S", "Scent": "Rose"}, {"Size": "M", "Scent": "Rose"})), "STYLE")
		self.assertEqual(draft.variation_theme(rows({"Color": "Red", "Size": "S", "Model": "A"}, {"Color": "Red", "Size": "M", "Model": "A"})), "STYLE")
		self.assertRaisesRegex(ValueError, "^no variation theme: the variants have no options$", draft.variation_theme, rows({}, {}))

	def test_each_child_carries_its_values_in_the_theme_attribute(self):
		self.assertEqual(draft.child_attributes("COLOR", {"Color": "Red"}), {"color": "Red"})
		self.assertEqual(draft.child_attributes("SIZE", {"Dimensions": "10*5cm"}), {"size": "10*5cm"})
		self.assertEqual(draft.child_attributes("SCENT", {"Fragrant type": "Rose"}), {"scent": "Rose"})
		self.assertEqual(draft.child_attributes("STYLE", {"Model": "A1"}), {"style": "A1"})
		self.assertEqual(draft.child_attributes("SIZE_COLOR", {"Color": "Red", "Size": "M"}), {"color": "Red", "size": "M"})
		self.assertEqual(draft.child_attributes("STYLE", {"Color": "Red", "Specifications": "Big"}), {"style": "Red / Big"})

	def test_a_family_of_other_options_is_drafted_as_style(self):
		for variant_id, value in (("31", "Small box"), ("32", "Large box")):
			frappe.db.set_value("Sourcing Candidate Variant", {"parent": self.candidate.name, "variant_id": variant_id}, "options", frappe.as_json({"Specifications": value}))
		self.candidate.reload()
		draft.draft(self.candidate)
		parent = frappe.get_doc("Amazon Product Listing", draft.parent_sku(self.candidate))
		self.assertEqual(parent.variation_theme, "STYLE")
		for variant_id, value in (("31", "Small box"), ("32", "Large box")):
			child = self.rows()[variant_id]
			self.assertEqual(child.variation_theme, "STYLE")
			self.assertEqual(frappe.parse_json(child.extra_attributes)["style"], [{"value": value, "marketplace_id": "A21TJRUUN4KGV"}])

	def test_mixed_product_family_holds_only_unmatched(self):
		colours = {"41": "Red", "42": "Blue", "43": "Green", "44": "Yellow", "45": "Purple"}
		candidate = gated(product("4001", [variant(v, colour) for v, colour in colours.items()]))
		candidate.update({"status": "Shown", "new_listing": 1})
		for row in candidate.variants:
			matched = row.variant_id in ("41", "42", "43")
			row.update({"passed": 1, "new_listing": 0 if matched else 1, "asin": f"B0{row.variant_id}" if matched else None, "nlc": 270.3, "sva": 519.2, "asp": 649})
			price.make_item(candidate, row)
		candidate.save(ignore_permissions=True)
		self.mocks["write"].return_value = (reply(title_per_variant={"44": "Cat Ball Yellow", "45": "Cat Ball Purple"}), [])
		skus, _ = draft.draft(candidate)
		rows = {row.variant_id: row for row in candidate.variants}
		self.assertEqual(skus, [rows["44"].item, rows["45"].item])
		parent = draft.parent_sku(candidate)
		self.assertEqual(frappe.get_all("Amazon Product Listing", {"parent_listing": parent}, pluck="name", order_by="name"), sorted(skus))
		self.assertFalse(any(frappe.db.exists("Amazon Product Listing", rows[v].item) for v in ("41", "42", "43")))
		self.assertEqual([page.variant(rows[v], set())["page"] for v in colours], ["existing page"] * 3 + ["new family"] * 2)
