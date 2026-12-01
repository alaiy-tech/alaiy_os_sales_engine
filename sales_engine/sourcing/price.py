import math

import frappe
from alaiy_os_commerce import catalogue_api, nayaglobal_prices, pricing, pricing_data, pricing_engine
from alaiy_os_commerce.supplier_item import make_supplier_item, set_supplier_stock
from alaiy_os_commerce.utils import as_administrator
from frappe.utils import flt

from sales_engine.sourcing.common import NotSet, check, each, missing, required, stop
from sales_engine.sourcing.product import variant_values

PRICE_LIST = nayaglobal_prices.AMAZON
FORMULA = ("nlc", "sv", "svc", "sva", "asp")


def rupees(value):
	return "₹" + f"{value:,.2f}".removesuffix(".00")


def whole_rupees(value):
	return math.floor(value + 0.5)


def buy_box_message(row):
	if not row.buy_box:
		return None
	asp, buy_box = whole_rupees(row.asp), whole_rupees(row.buy_box)
	if asp > buy_box:
		return f"ASP {rupees(asp)} is {rupees(asp - buy_box)} above the Buy Box {rupees(buy_box)}"


def set_buy_box_gap(row):
	row.buy_box_gap = row.asp - row.buy_box if row.buy_box and row.asp > row.buy_box else 0


def formula(values):
	if not frappe.db.exists("Price List Rule", {"price_list": PRICE_LIST, "enabled": 1}):
		raise NotSet(f"not set: {PRICE_LIST} rule")
	weight = pricing_data._weight(values.weight, values.length, values.width, values.height, pricing_data.SUPPLIED)
	currency = frappe.db.get_value("Price List", pricing.BUYING_PRICE_LIST, "currency")
	try:
		cost = pricing.convert(values.cost_price, "USD", currency)
	except frappe.ValidationError:
		raise NotSet(f"not set: USD to {currency} rate")
	try:
		saved = pricing_engine.price_values(PRICE_LIST, cost, currency, weight)["saved"]
	except pricing_engine.NoExchangeRateError:
		raise NotSet(f"not set: {currency} to CNY rate")
	return {key: saved[key] for key in FORMULA}


def not_enough_data(values):
	if not values.cost_price or values.currency != "USD":
		return "not enough data: price"
	if not (values.weight or (values.length and values.width and values.height)):
		return "not enough data: weight or size"


def run(run):
	gates = frappe.get_single("Sourcing Gates")
	required(gates, "price_cap")
	each(run, "price", lambda candidate: price_candidate(candidate, gates))


def price_candidate(candidate, gates):
	failures = []
	for row in candidate.variants:
		if not row.passed:
			continue
		result, reason = price_variant(candidate, row, gates)
		if result != "pass":
			row.passed = 0
			failures.append((result, f"{row.variant_id}: {reason}"))
	if any(row.passed for row in candidate.variants):
		candidate.status = "Priced"
		make_items(candidate)
	else:
		stop(candidate, "price", "; ".join(reason for _, reason in failures), retry=all(result == "not enough data" for result, _ in failures))


def price_variant(candidate, row, gates):
	def done(result, reason):
		check(candidate, "price", "Price", result, reason, row.variant_id)
		return result, reason

	values = variant_values(candidate, row.variant_id)
	if reason := not_enough_data(values):
		return done("not enough data", reason)

	row.update(formula(values))
	set_buy_box_gap(row)
	if row.asp >= gates.price_cap:
		return done("fail", f"ASP {rupees(row.asp)} is above the {rupees(gates.price_cap)} cap")
	return done("pass", buy_box_message(row) or f"ASP {rupees(row.asp)} is under the {rupees(gates.price_cap)} cap")


def make_items(candidate):
	for row in candidate.variants:
		if row.passed and not row.item:
			make_item(candidate, row)


def make_item(candidate, row):
	settings = catalogue_api.settings()
	required(settings, "supplier")
	with as_administrator():
		row.item = make_supplier_item(settings.supplier, variant_values(candidate, row.variant_id))
	frappe.db.set_value("Item", row.item, "valuation_rate", row.nlc)
	if "stock" not in missing(row):
		set_supplier_stock({row.item: flt(row.stock)}, row.stock_read_at)
