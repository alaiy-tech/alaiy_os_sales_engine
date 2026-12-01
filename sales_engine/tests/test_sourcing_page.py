import frappe
from frappe.tests import IntegrationTestCase

from sales_engine.sourcing import page
from sales_engine.tests.sourcing_fixtures import CUSTOMER, no_commit, product, set_up_store, variant
from sales_engine.tests.test_sourcing_records import make_user


def shown(offer_id, rank):
	return frappe.get_doc({
		"doctype": "Sourcing Candidate",
		"customer": CUSTOMER,
		"offer_id": offer_id,
		"status": "Shown",
		"rank": rank,
		"parent_asin": "B0PARENT",
		"family_reason": "same shell",
		"product_data": frappe.as_json(product(offer_id, [variant(f"{offer_id}-1", "Red")])),
		"variants": [{
			"variant_id": f"{offer_id}-1",
			"passed": 1,
			"asin": "B0RED",
			"buy_box": 693,
			"nlc": 407.8,
			"sv": 507.34,
			"svc": 577.34,
			"sva": 721.68,
			"asp": 902,
			"buy_box_gap": 209,
		}],
	}).insert(ignore_permissions=True)


def show_fields(*fields):
	settings = frappe.get_single("Sales Engine Settings")
	settings.card_fields = []
	for field in fields:
		settings.append("card_fields", {"field": field})
	settings.save(ignore_permissions=True)


class TestSourcingPage(IntegrationTestCase):
	def setUp(self):
		frappe.db.savepoint("before_test")
		self.no_commit = no_commit()
		self.no_commit.start()
		set_up_store()

	def tearDown(self):
		frappe.set_user("Administrator")
		self.no_commit.stop()
		frappe.db.rollback(save_point="before_test")
		frappe.clear_document_cache("Sales Engine Settings", "Sales Engine Settings")
		frappe.clear_document_cache("Supplier Catalogue API Settings", "Supplier Catalogue API Settings")
		frappe.clear_document_cache("Sourcing Gates", "Sourcing Gates")

	def test_cards_carry_only_the_chosen_fields(self):
		shown("3001", 1)
		show_fields("variant_money")
		card = page.cards()[0]
		self.assertNotIn("amazon_family", card)
		self.assertEqual(card["variants"][0]["asp"], 902)
		self.assertNotIn("asin", card["variants"][0])

	def test_cards_show_the_formula_and_the_buy_box_gap(self):
		candidate = shown("3002", 1)
		show_fields("variant_money")
		row = page.cards()[0]["variants"][0]
		self.assertEqual([row[key] for key in ("nlc", "sv", "svc", "sva", "asp", "buy_box_gap")], [407.8, 507.34, 577.34, 721.68, 902, 209])
		self.assertEqual(row["buy_box_message"], "ASP ₹902 is ₹209 above the Buy Box ₹693")
		frappe.db.set_value("Sourcing Candidate Variant", {"parent": candidate.name}, {"buy_box": 949, "buy_box_gap": 0})
		self.assertIsNone(page.cards()[0]["variants"][0]["buy_box_message"])

	def test_operations_never_get_nlc_sv_or_svc(self):
		shown("3007", 1)
		show_fields("variant_money")
		frappe.set_user(make_user("Operations"))
		row = page.cards()[0]["variants"][0]
		self.assertFalse({"nlc", "sv", "svc"} & set(row))
		self.assertEqual((row["sva"], row["asp"], row["buy_box_gap"]), (721.68, 902, 209))
		frappe.set_user(make_user("Admin"))
		self.assertEqual(page.cards()[0]["variants"][0]["nlc"], 407.8)

	def test_cards_are_in_rank_order(self):
		shown("3003", 2)
		shown("3004", 1)
		self.assertEqual([card["offer_id"] for card in page.cards()], ["3004", "3003"])

	def test_store_agent_cannot_read_cards(self):
		frappe.set_user(make_user("Store Agent"))
		self.assertRaises(frappe.PermissionError, page.cards)

	def test_a_missing_stock_shows_as_empty_not_zero(self):
		candidate = shown("3005", 1)
		frappe.db.set_value("Sourcing Candidate Variant", {"parent": candidate.name}, {"stock": 0, "missing": '["stock"]'})
		show_fields("variant_stock")
		self.assertIsNone(page.cards()[0]["variants"][0]["stock"])

	def test_a_card_marks_new_listing_variants_and_their_evidence(self):
		candidate = shown("3006", 1)
		candidate.new_listing = 1
		candidate.variants[0].match_reason = "same ribbed shell"
		candidate.append("variants", {"variant_id": "3006-2", "passed": 1, "new_listing": 1, "evidence_asin": "B0PACK", "match_reason": "the item is sold only inside a pack", "similar_asin": "B0SIMB"})
		candidate.save(ignore_permissions=True)
		show_fields("variant_amazon")
		card = page.cards()[0]
		self.assertTrue(card["new_listing"])
		self.assertNotIn("amazon_family", card)
		matched, new = card["variants"]
		self.assertEqual((matched["new_listing"], matched["match_reason"], matched["evidence_url"]), (False, "same ribbed shell", None))
		self.assertEqual((new["new_listing"], new["evidence_asin"], new["evidence_url"], new["match_reason"]), (True, "B0PACK", "https://www.amazon.in/dp/B0PACK", "the item is sold only inside a pack"))
		self.assertEqual(new["similar_url"], "https://www.amazon.in/dp/B0SIMB")
