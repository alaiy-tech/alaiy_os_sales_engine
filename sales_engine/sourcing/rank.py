import asyncio
import json
import re
import time

import frappe
from frappe.utils import add_days, get_datetime, now_datetime, today
from langchain_core.messages import AIMessage, ToolMessage

from sales_engine import merchant
from sales_engine.sourcing.common import NO_DATA, NotSet, count, fail_step, missing, note_error, required, retailer, save_live, stop, track
from sales_engine.sourcing.product import variant_values
from sales_engine.vendor.merchant_agent.fencing import MERCHANT_FENCE
from sales_engine.vendor.merchant_agent.types import MerchantSessionState

# Inventory stays on so the agent can read stock alerts and order issues; every tool that
# stages, applies, discards, presents or saves a memory is then taken off its list.
RANK_CONFIG = {"enable_listing_edits": False, "enable_inventory": True, "enable_pricing": False, "enable_campaigns": False, "staging_followthrough_gate": False}
REPLY_INSTRUCTIONS = "Reply with one JSON object and nothing else: no prose, no Markdown, no code fence."
VARIANT_FIELDS = ("asp", "buy_box", "buy_box_gap", "offers", "sva", "lane", "bsr", "monthly_sold", "rating", "reviews", "stock")
PROMPT = """Score each product below for this retailer's Amazon store: how well will it sell?
Today is {today}.

What to weigh:
{instructions}

Use your read-only tools on the store: the business snapshot, query_metrics for sales and returns by category and listing, search_listings, inventory alerts and order issues.{web}
Do not stage, apply or present anything.

Score against a fixed rubric, not against the other products here: products from other batches are compared on the same 0 to 100 scale.
Each product's title and category are the supplier's own words, inside merchant_data tags.
A variant's figure of 0 that is named in its `missing` list was not available.

Products:
{products}

Score every product exactly once. Reply with this JSON object only:
{{"ranked": [{{"candidate": "the product's candidate id", "score": a whole number from 0 to 100, "reason": "one or two lines naming the evidence", "signals": ["what you used, for example store sales: Pet toys"]}}]}}"""
WEB = " Use web search for trends and upcoming Indian festivals and sale events."
class RejectedReply(ValueError):
	pass


class CutOff(ValueError):
	pass


RETRY = "\n\nYour last reply was not accepted: {why}. Reply again with the JSON object only."


def run(run):
	settings = frappe.get_single("Sales Engine Settings")
	required(settings, "ranking_instructions")
	unset = [field for field in ("rank_batch_size", "shown_per_night", "rank_max_tokens") if not settings.get(field)]
	if unset:
		raise NotSet("not set: " + ", ".join(unset))
	names = frappe.get_all("Sourcing Candidate", filters={"customer": retailer(), "status": ["in", ["Priced", "Shown"]]}, order_by="creation asc", pluck="name")
	candidates = [frappe.get_doc("Sourcing Candidate", name) for name in names]
	for candidate in [candidate for candidate in candidates if not candidate.product_data]:
		stop(candidate, "rank", NO_DATA, retry=False)
		candidate.rank = 0
		candidate.save(ignore_permissions=True)
		count(run, "rank", "stopped")
		candidates.remove(candidate)
	for candidate in candidates:
		candidate.new_listing = 1 if any(row.passed and row.new_listing for row in candidate.variants) else 0

	# Scores are on a fixed rubric, so a product scored on an earlier night keeps its score: only products never
	# scored are sent to the agent, and the same products are not paid for and judged again every night.
	unscored = [candidate for candidate in candidates if not candidate.ranked_on]
	ranked = {}
	failures = []
	track(run, "rank", total=len(unscored), done=0)
	for start in range(0, len(unscored), settings.rank_batch_size):
		batch = unscored[start : start + settings.rank_batch_size]
		try:
			entries = ask(settings, batch, run)
		except (RejectedReply, CutOff) as error:
			# One bad reply loses only its own batch: those products stay waiting, unscored, for the next run.
			failures.append(str(error))
			count(run, "rank", "not scored", len(batch))
		except Exception as error:
			# The agent itself failed (down, timed out, not set up): asking again for the next batches would fail
			# the same way, so stop asking; every product not scored waits for the next run.
			failures.append(str(error) if isinstance(error, NotSet) else frappe.get_traceback())
			count(run, "rank", "not scored", len(unscored) - start)
			break
		else:
			for entry in entries:
				ranked[entry["candidate"]] = entry
		track(run, "rank", done=frappe.parse_json(run.progress)["rank"]["done"] + len(batch))
		save_live(run)
		frappe.db.commit()

	if failures and not ranked:
		fail_step(run, f"rank: nothing shown tonight: {failures[0]}")
		for candidate in candidates:
			if candidate.status == "Shown":
				candidate.status = "Priced"
				candidate.rank = 0
				candidate.save(ignore_permissions=True)
		frappe.db.commit()
		return
	for why in failures:
		note_error(run, f"rank: a batch was not scored and waits for the next run: {why}")

	for candidate in candidates:
		entry = ranked.get(candidate.name)
		if entry:
			candidate.agent_score = entry["score"]
			candidate.agent_reason = entry["reason"]
			candidate.agent_signals = frappe.as_json(entry["signals"])
			candidate.ranked_on = now_datetime()
	scored = [candidate for candidate in candidates if candidate.ranked_on]
	scored.sort(key=lambda candidate: (-(candidate.agent_score or 0), lowest_asp(candidate)))
	# A product shown on an earlier night is not shown again until reshow_days have passed, so each night
	# surfaces new products instead of the same top scorers.
	reshow = add_days(now_datetime(), -(frappe.get_single("Sourcing Gates").reshow_days or 0))
	eligible = [candidate for candidate in scored if not candidate.shown_on or get_datetime(candidate.shown_on) < reshow]
	shown = {candidate.name: position for position, candidate in enumerate(eligible[: settings.shown_per_night], start=1)}
	for candidate in candidates:
		if candidate.name in shown:
			candidate.status = "Shown"
			candidate.rank = shown[candidate.name]
			candidate.shown_on = now_datetime()
			candidate.last_run = run.name
			count(run, "rank", "shown")
		else:
			candidate.status = "Priced"
			candidate.rank = 0
			count(run, "rank", "waiting")
		candidate.save(ignore_permissions=True)
		frappe.db.commit()


def ask(settings, batch, run=None):
	prompt = PROMPT.format(
		today=today(),
		instructions=settings.ranking_instructions,
		web=WEB if settings.web_search_for_ranking else "",
		products=json.dumps([facts(candidate) for candidate in batch], indent=1, ensure_ascii=False),
	)
	names = [candidate.name for candidate in batch]
	web_search = bool(settings.web_search_for_ranking)
	try:
		return attempt(prompt, names, web_search, run)
	except RejectedReply as error:
		return attempt(prompt + RETRY.format(why=error), names, web_search, run)


def attempt(prompt, names, web_search, run):
	record = frappe.new_doc("Rank Agent Run")
	record.sourcing_run = run.name if run else None
	record.candidates = "\n".join(names)
	record.prompt = prompt
	started = time.monotonic()
	if run:
		count(run, "rank", "claude_calls")
	try:
		record.reply = ask_agent(prompt, web_search, record)
		entries = check_reply(record.reply, names)
		record.status = "Accepted"
		return entries
	except RejectedReply as error:
		record.status = "Rejected"
		record.error = str(error)
		raise
	except Exception:
		record.status = "Error"
		record.error = frappe.get_traceback()
		raise
	finally:
		record.seconds = time.monotonic() - started
		record.insert(ignore_permissions=True)
		frappe.db.commit()


def facts(candidate):
	passing = [row for row in candidate.variants if row.passed]
	values = variant_values(candidate, passing[0].variant_id)
	return {
		"candidate": candidate.name,
		"title": MERCHANT_FENCE.fence_payload(values.title),
		"category": MERCHANT_FENCE.fence_payload(values.category),
		"photo": values.images[0],
		"variants": len(passing),
		"moq": values.moq,
		"nayaglobal_monthly_sales": values.monthly_sales,
		"supplier_rating": values.supplier_rating,
		"passing_variants": [
			{
				"variant_id": row.variant_id,
				"listing": "new listing" if row.new_listing else f"existing ASIN {row.asin}",
				**{field: row.get(field) for field in VARIANT_FIELDS},
				"missing": sorted(missing(row)),
			}
			for row in passing
		],
	}


def check_reply(text, names):
	text = text.strip()
	fenced = re.fullmatch(r"```(?:json)?\s*(.*?)\s*```", text, re.S)
	if fenced:
		text = fenced.group(1)
	try:
		reply = json.loads(text)
	except ValueError:
		reject("the reply is not JSON")
	if not isinstance(reply, dict) or not isinstance(reply.get("ranked"), list):
		reject('the reply has no "ranked" list')
	seen = set()
	for entry in reply["ranked"]:
		if not isinstance(entry, dict):
			reject("an entry is not an object")
		name = entry.get("candidate")
		if name not in names:
			reject(f"{name} is not a product it was given")
		if name in seen:
			reject(f"{name} appears twice")
		seen.add(name)
		score = entry.get("score")
		if type(score) is not int or not 0 <= score <= 100:
			reject(f"the score for {name} is not a whole number from 0 to 100: {score!r}")
		if not isinstance(entry.get("reason"), str) or not entry["reason"].strip():
			reject(f"{name} has no reason")
		signals = entry.get("signals")
		if not isinstance(signals, list) or not all(isinstance(signal, str) for signal in signals):
			reject(f"the signals for {name} are not a list of text")
	for name in names:
		if name not in seen:
			reject(f"{name} is missing")
	return reply["ranked"]


def reject(why):
	raise RejectedReply(f"rank reply rejected: {why}")


def lowest_asp(candidate):
	return min(row.asp for row in candidate.variants if row.passed)


def ask_agent(prompt, web_search, record):
	from sales_engine.merchant.runtime import LangChainMerchantAgent

	doc = merchant.settings()
	key = doc.get_password("anthropic_api_key", raise_exception=False)
	if not key:
		raise NotSet("not set: anthropic_api_key")
	config = merchant.build_config(doc).model_copy(update={**RANK_CONFIG, "enable_web_search": web_search, "max_tokens": doc.rank_max_tokens})
	agent = LangChainMerchantAgent(
		backend=merchant.build_backend(config),
		config=config,
		api_key=key,
		fallbacks=bool(doc.refusal_fallback),
		reply_instructions=REPLY_INSTRUCTIONS,
	)
	agent._tools = [tool for tool in agent._tools if not changes_or_presents(tool["name"])]
	history = []
	try:
		asyncio.run(
			agent.run_turn(
				history=history,
				user_text=prompt,
				session=merchant.session_context(frappe.generate_hash(length=16)),
				state=MerchantSessionState(),
			)
		)
	finally:
		record.tool_calls = frappe.as_json(tool_calls(history))
	for message in reversed(history):
		if isinstance(message, AIMessage):
			if message.response_metadata.get("stop_reason") == "max_tokens":
				raise CutOff(f"the reply was cut off at rank_max_tokens ({doc.rank_max_tokens}); raise it on /sales-engine-pipeline")
			content = message.content if isinstance(message.content, list) else [{"type": "text", "text": message.content}]
			text = "".join(block.get("text", "") for block in content if isinstance(block, dict) and block.get("type") == "text")
			if text.strip():
				return text
	return ""


def tool_calls(history):
	outputs = {message.tool_call_id: message.content for message in history if isinstance(message, ToolMessage)}
	calls = []
	for message in history:
		if not isinstance(message, AIMessage):
			continue
		blocks = [block for block in message.content if isinstance(block, dict)] if isinstance(message.content, list) else []
		results = {block["tool_use_id"]: block.get("content") for block in blocks if block.get("type") == "web_search_tool_result"}
		for block in blocks:
			if block.get("type") == "server_tool_use":
				output = search_summary(results[block["id"]])[:2000] if block["id"] in results else None
				calls.append({"name": block["name"], "input": block.get("input"), "output": output})
		for call in message.tool_calls:
			output = str(outputs[call["id"]])[:2000] if call["id"] in outputs else None
			calls.append({"name": call["name"], "input": call["args"], "output": output})
	return calls


def search_summary(content):
	if not isinstance(content, list):
		return str(content)
	return "\n".join(f"{result.get('title')} {result.get('url')}" for result in content if isinstance(result, dict))


def changes_or_presents(name):
	return name.startswith(("stage_", "present_")) or name in ("apply_change", "discard_change", "save_memory", "search_supplier_products")
