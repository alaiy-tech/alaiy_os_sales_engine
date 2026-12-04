import json
from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase
from langchain_core.messages import AIMessage, ToolMessage

from sales_engine.sourcing import rank
from sales_engine.sourcing.common import NotSet
from sales_engine.tests.sourcing_fixtures import CUSTOMER, new_run, no_commit, product, set_single, set_up_store, variant


def priced(offer_id, asp, status="Priced"):
	item = product(offer_id, [variant(f"{offer_id}1", "Red")])
	return frappe.get_doc({
		"doctype": "Sourcing Candidate",
		"customer": CUSTOMER,
		"offer_id": offer_id,
		"status": status,
		"rank": 1 if status == "Shown" else 0,
		"product_data": frappe.as_json(item),
		"variants": [{"variant_id": f"{offer_id}1", "passed": 1, "asin": "B0RED", "asp": asp, "buy_box": 693, "buy_box_gap": asp - 693, "monthly_sold": 300, "nlc": 207.8, "sva": 640}],
	}).insert(ignore_permissions=True)


def reply(*scores):
	return json.dumps({"ranked": [{"candidate": candidate.name, "score": score, "reason": f"{candidate.offer_id} sells", "signals": ["store sales: Pet toys"]} for candidate, score in scores]})


def state(candidate):
	return frappe.db.get_value("Sourcing Candidate", candidate.name, ["status", "rank", "agent_score"])


def fake_turn(seen, ending):
	async def run_turn(agent, *, history, user_text, session, state, **kwargs):
		seen["tools"] = [tool["name"] for tool in agent._tools]
		history.extend(ending)

	return run_turn


class TestSourcingRank(IntegrationTestCase):
	def setUp(self):
		frappe.db.savepoint("before_test")
		self.no_commit = no_commit()
		self.no_commit.start()
		set_up_store()
		set_single("Sales Engine Settings", {"shown_per_night": 2})
		self.earlier_runs = frappe.get_all("Rank Agent Run", pluck="name")

	def agent_runs(self, **kwargs):
		return frappe.get_all("Rank Agent Run", filters={"name": ["not in", self.earlier_runs or [""]]}, **kwargs)

	def tearDown(self):
		self.no_commit.stop()
		frappe.db.rollback(save_point="before_test")
		frappe.clear_document_cache("Sales Engine Settings", "Sales Engine Settings")
		frappe.clear_document_cache("Supplier Catalogue API Settings", "Supplier Catalogue API Settings")
		frappe.clear_document_cache("Sourcing Gates", "Sourcing Gates")

	def test_top_scores_are_shown_in_order(self):
		low, top, middle = priced("5001", 800), priced("5002", 800), priced("5003", 800)
		yesterday = priced("5004", 800, status="Shown")
		with patch("sales_engine.sourcing.rank.ask_agent", return_value=reply((low, 40), (top, 90), (middle, 70), (yesterday, 10))) as ask:
			rank.run(new_run())
		self.assertEqual(state(top), ("Shown", 1, 90))
		self.assertEqual(state(middle), ("Shown", 2, 70))
		self.assertEqual(state(low), ("Priced", 0, 40))
		self.assertEqual(state(yesterday), ("Priced", 0, 10))
		saved = frappe.get_doc("Sourcing Candidate", top.name)
		self.assertEqual((saved.agent_reason, frappe.parse_json(saved.agent_signals)), ("5002 sells", ["store sales: Pet toys"]))
		self.assertTrue(saved.ranked_on)
		prompt = ask.call_args.args[0]
		self.assertIn("Weigh what this store already sells well.", prompt)
		self.assertIn("<merchant_data>\\nAuto-rotating cat ball\\n</merchant_data>", prompt)

	def test_the_prompt_carries_what_the_retailer_pays_and_never_alaiys_cost(self):
		item = priced("5101", 800)
		with patch("sales_engine.sourcing.rank.ask_agent", return_value=reply((item, 50))) as ask:
			rank.run(new_run())
		prompt = ask.call_args.args[0]
		self.assertIn('"sva": 640', prompt)
		for name in ("nlc", "sv", "svc", "207.8"):
			self.assertNotIn(f'"{name}"' if name != "207.8" else name, prompt)

	def test_a_candidate_pulled_before_live_search_is_stopped_and_the_rest_ranked(self):
		old, fresh = priced("5201", 800), priced("5202", 800)
		frappe.db.set_value("Sourcing Candidate", old.name, "product_data", None)
		with patch("sales_engine.sourcing.rank.ask_agent", return_value=reply((fresh, 70))):
			rank.run(new_run())
		self.assertEqual(state(fresh), ("Shown", 1, 70))
		stopped = frappe.db.get_value("Sourcing Candidate", old.name, ["status", "stop_reason", "stopped_step", "retry"])
		self.assertEqual(stopped, ("Stopped", "no NayaGlobal data; pulled before live search", "rank", 0))

	def test_ties_go_to_the_lower_asp(self):
		set_single("Sales Engine Settings", {"shown_per_night": 1})
		dear, cheap = priced("5101", 950), priced("5102", 700)
		with patch("sales_engine.sourcing.rank.ask_agent", return_value=reply((dear, 80), (cheap, 80))):
			rank.run(new_run())
		self.assertEqual(state(cheap), ("Shown", 1, 80))
		self.assertEqual(state(dear), ("Priced", 0, 80))

	def test_missing_product_is_rejected_then_retried(self):
		first, second = priced("5201", 800), priced("5202", 800)
		with patch("sales_engine.sourcing.rank.ask_agent", side_effect=[reply((first, 60)), reply((first, 60), (second, 75))]) as ask:
			rank.run(new_run())
		self.assertEqual(ask.call_count, 2)
		self.assertIn(f"rank reply rejected: {second.name} is missing", ask.call_args.args[0])
		self.assertEqual(state(second), ("Shown", 1, 75))
		self.assertEqual(state(first), ("Shown", 2, 60))

	def test_second_rejection_shows_nothing_and_notes_why(self):
		first, second = priced("5301", 800), priced("5302", 800)
		yesterday = priced("5303", 800, status="Shown")
		run = new_run()
		twice = reply((first, 60), (first, 60), (second, 70), (yesterday, 50))
		with patch("sales_engine.sourcing.rank.ask_agent", side_effect=[twice, twice]) as ask:
			rank.run(run)
		self.assertEqual(ask.call_count, 2)
		for candidate in (first, second, yesterday):
			self.assertEqual(state(candidate), ("Priced", 0, 0))
		self.assertIn(f"rank: nothing shown tonight: rank reply rejected: {first.name} appears twice", run.errors)

	def test_string_scores_are_rejected(self):
		names = ["SC-1", "SC-2"]
		row = {"reason": "Pet toys sell", "signals": ["store sales: Pet toys"]}
		with self.assertRaisesRegex(ValueError, "rank reply rejected: the score for SC-1 is not a whole number from 0 to 100"):
			rank.check_reply(json.dumps({"ranked": [{"candidate": "SC-1", "score": "86", **row}, {"candidate": "SC-2", "score": 50, **row}]}), names)
		with self.assertRaisesRegex(ValueError, "rank reply rejected: the score for SC-2 is not a whole number from 0 to 100"):
			rank.check_reply(json.dumps({"ranked": [{"candidate": "SC-1", "score": 50, **row}, {"candidate": "SC-2", "score": 104, **row}]}), names)
		ranked = rank.check_reply(json.dumps({"ranked": [{"candidate": "SC-1", "score": 86, **row}, {"candidate": "SC-2", "score": 0, **row}]}), names)
		self.assertEqual([entry["score"] for entry in ranked], [86, 0])

	def test_empty_instructions_stop_with_not_set(self):
		set_single("Sales Engine Settings", {"ranking_instructions": ""})
		waiting = priced("5401", 800)
		with patch("sales_engine.sourcing.rank.ask_agent") as ask, self.assertRaisesRegex(NotSet, "not set: ranking_instructions"):
			rank.run(new_run())
		ask.assert_not_called()
		self.assertEqual(state(waiting), ("Priced", 0, 0))

	def test_a_zero_batch_size_or_shown_count_stops_with_not_set(self):
		waiting = priced("5601", 800)
		for field in ("rank_batch_size", "shown_per_night", "rank_max_tokens"):
			set_single("Sales Engine Settings", {"rank_batch_size": 20, "shown_per_night": 2, "rank_max_tokens": 16000, field: 0})
			with patch("sales_engine.sourcing.rank.ask_agent") as ask, self.assertRaisesRegex(NotSet, f"^not set: {field}$"):
				rank.run(new_run())
			ask.assert_not_called()
		self.assertEqual(state(waiting), ("Priced", 0, 0))

	def test_the_rank_agent_reads_alerts_and_orders_but_changes_nothing(self):
		seen = {}
		with patch("sales_engine.merchant.build_backend"), patch("sales_engine.merchant.runtime.LangChainMerchantAgent.run_turn", fake_turn(seen, [AIMessage(content='{"ranked": []}')])):
			rank.ask_agent("Score these.", False, frappe.new_doc("Rank Agent Run"))
		self.assertIn("get_inventory_alerts", seen["tools"])
		self.assertIn("get_order_issues", seen["tools"])
		self.assertIn("query_metrics", seen["tools"])
		changing = [name for name in seen["tools"] if name.startswith(("stage_", "present_")) or name in ("apply_change", "discard_change", "save_memory")]
		self.assertEqual(changing, [])
		self.assertNotIn("search_supplier_products", seen["tools"])

	def test_the_rank_agent_replies_within_rank_max_tokens(self):
		seen = {}

		async def run_turn(agent, *, history, **kwargs):
			seen["max_tokens"] = agent._llm.max_tokens
			history.append(AIMessage(content='{"ranked": []}'))

		set_single("Sales Engine Settings", {"max_tokens": 2048, "rank_max_tokens": 12000})
		with patch("sales_engine.merchant.build_backend"), patch("sales_engine.merchant.runtime.LangChainMerchantAgent.run_turn", run_turn):
			rank.ask_agent("Score these.", False, frappe.new_doc("Rank Agent Run"))
		self.assertEqual(seen["max_tokens"], 12000)

	def test_a_reply_cut_off_at_the_token_limit_names_the_setting(self):
		cut = AIMessage(content='{"ranked": [{"candidate": "SC-1", "sco', response_metadata={"stop_reason": "max_tokens"})
		with patch("sales_engine.merchant.build_backend"), patch("sales_engine.merchant.runtime.LangChainMerchantAgent.run_turn", fake_turn({}, [cut])):
			with self.assertRaisesRegex(rank.CutOff, "rank_max_tokens"):
				rank.ask_agent("Score these.", False, frappe.new_doc("Rank Agent Run"))

	def test_a_cut_off_reply_is_not_retried_and_says_why(self):
		waiting = priced("5901", 800)
		run = new_run()
		with patch("sales_engine.sourcing.rank.ask_agent", side_effect=rank.CutOff("the reply was cut off at rank_max_tokens (16000); raise it")) as ask:
			rank.run(run)
		self.assertEqual(ask.call_count, 1)
		self.assertIn("rank: nothing shown tonight: the reply was cut off at rank_max_tokens", run.errors)
		self.assertNotIn("Traceback", run.errors)
		self.assertEqual(state(waiting), ("Priced", 0, 0))

	def test_the_reply_is_the_last_ai_text_even_after_a_chips_call(self):
		answer = '{"ranked": [{"candidate": "SC-1", "score": 70, "reason": "Sells", "signals": []}]}'
		ending = [
			AIMessage(content=[{"type": "thinking", "thinking": "Reading store sales"}, {"type": "text", "text": answer}], tool_calls=[{"name": "present_suggestions", "args": {}, "id": "chips"}]),
			ToolMessage(content="ok", tool_call_id="chips"),
		]
		with patch("sales_engine.merchant.build_backend"), patch("sales_engine.merchant.runtime.LangChainMerchantAgent.run_turn", fake_turn({}, ending)):
			self.assertEqual(rank.ask_agent("Score these.", True, frappe.new_doc("Rank Agent Run")), answer)

	def test_an_agent_error_stops_at_once_with_its_traceback(self):
		for error in (RuntimeError("Anthropic is down"), ValueError("the model stream broke")):
			waiting = priced("5701", 800)
			run = new_run()
			with patch("sales_engine.sourcing.rank.ask_agent", side_effect=error) as ask:
				rank.run(run)
			self.assertEqual(ask.call_count, 1)
			self.assertIn("rank: nothing shown tonight: Traceback", run.errors)
			self.assertIn(str(error), run.errors)
			self.assertNotIn("rank reply rejected", run.errors)
			self.assertEqual(state(waiting), ("Priced", 0, 0))
			frappe.delete_doc("Sourcing Candidate", waiting.name, force=True)

	def test_web_search_follows_the_setting(self):
		waiting = priced("5501", 800)
		with patch("sales_engine.sourcing.rank.ask_agent", return_value=reply((waiting, 50))) as ask:
			rank.run(new_run())
		self.assertIs(ask.call_args.args[1], True)
		set_single("Sales Engine Settings", {"web_search_for_ranking": 0})
		waiting = priced("5502", 800)
		with patch("sales_engine.sourcing.rank.ask_agent", return_value=reply((waiting, 50))) as ask:
			rank.run(new_run())
		self.assertIs(ask.call_args.args[1], False)

	def test_an_accepted_call_logs_prompt_reply_and_tool_calls(self):
		item = priced("5801", 800)
		answer = reply((item, 55))
		ending = [
			AIMessage(content="", tool_calls=[{"name": "query_metrics", "args": {"by": "category"}, "id": "t1"}]),
			ToolMessage(content="x" * 3000, tool_call_id="t1"),
			AIMessage(content=answer),
		]
		run = new_run()
		with patch("sales_engine.merchant.build_backend"), patch("sales_engine.merchant.runtime.LangChainMerchantAgent.run_turn", fake_turn({}, ending)):
			rank.run(run)
		rows = self.agent_runs(fields=["name", "sourcing_run", "candidates", "prompt", "reply", "status", "error", "seconds"])
		self.assertEqual(len(rows), 1)
		row = rows[0]
		self.assertEqual((row.status, row.sourcing_run, row.candidates, row.reply, row.error), ("Accepted", run.name, item.name, answer, None))
		self.assertIn("Score each product below", row.prompt)
		self.assertGreaterEqual(row.seconds, 0)
		calls = frappe.parse_json(frappe.db.get_value("Rank Agent Run", row.name, "tool_calls"))
		self.assertEqual([(call["name"], call["input"], len(call["output"])) for call in calls], [("query_metrics", {"by": "category"}, 2000)])

	def test_web_searches_are_logged_with_their_query_and_results(self):
		answer = '{"ranked": []}'
		ending = [
			AIMessage(content=[
				{"type": "server_tool_use", "id": "srv1", "name": "web_search", "input": {"query": "cat toy trends India"}},
				{"type": "web_search_tool_result", "tool_use_id": "srv1", "content": [
					{"type": "web_search_result", "title": "Cat toys sell", "url": "https://example.test/a", "encrypted_content": "x" * 5000},
					{"type": "web_search_result", "title": "Pet trends", "url": "https://example.test/b", "encrypted_content": "y"},
				]},
				{"type": "server_tool_use", "id": "srv2", "name": "web_search", "input": {"query": "Diwali gifts"}},
				{"type": "web_search_tool_result", "tool_use_id": "srv2", "content": {"type": "web_search_tool_result_error", "error_code": "max_uses_exceeded"}},
				{"type": "text", "text": answer},
			]),
		]
		record = frappe.new_doc("Rank Agent Run")
		with patch("sales_engine.merchant.build_backend"), patch("sales_engine.merchant.runtime.LangChainMerchantAgent.run_turn", fake_turn({}, ending)):
			rank.ask_agent("Score these.", True, record)
		calls = frappe.parse_json(record.tool_calls)
		self.assertEqual([(call["name"], call["input"]) for call in calls], [("web_search", {"query": "cat toy trends India"}), ("web_search", {"query": "Diwali gifts"})])
		self.assertEqual(calls[0]["output"], "Cat toys sell https://example.test/a\nPet trends https://example.test/b")
		self.assertIn("max_uses_exceeded", calls[1]["output"])

	def test_an_agent_that_fails_keeps_the_calls_made_before(self):
		async def run_turn(agent, *, history, user_text, session, state, **kwargs):
			history.append(AIMessage(content="", tool_calls=[{"name": "query_metrics", "args": {"by": "category"}, "id": "t1"}]))
			history.append(ToolMessage(content="rows", tool_call_id="t1"))
			raise RuntimeError("the model stream broke")

		record = frappe.new_doc("Rank Agent Run")
		with patch("sales_engine.merchant.build_backend"), patch("sales_engine.merchant.runtime.LangChainMerchantAgent.run_turn", run_turn):
			self.assertRaises(RuntimeError, rank.ask_agent, "Score these.", False, record)
		self.assertEqual(frappe.parse_json(record.tool_calls), [{"name": "query_metrics", "input": {"by": "category"}, "output": "rows"}])

	def test_a_rejected_then_accepted_pair_logs_two_rows(self):
		first, second = priced("5811", 800), priced("5812", 800)
		with patch("sales_engine.sourcing.rank.ask_agent", side_effect=[reply((first, 60)), reply((first, 60), (second, 75))]):
			rank.run(new_run())
		rows = self.agent_runs(fields=["status", "error"], order_by="creation asc")
		self.assertEqual([row.status for row in rows], ["Rejected", "Accepted"])
		self.assertIn(f"{second.name} is missing", rows[0].error)

	def test_an_agent_exception_logs_an_error_row_with_the_traceback(self):
		priced("5821", 800)
		with patch("sales_engine.sourcing.rank.ask_agent", side_effect=RuntimeError("Anthropic is down")):
			rank.run(new_run())
		rows = self.agent_runs(fields=["status", "error"])
		self.assertEqual([row.status for row in rows], ["Error"])
		self.assertIn("Traceback", rows[0].error)
		self.assertIn("Anthropic is down", rows[0].error)

	def test_ask_works_without_a_run(self):
		item = priced("5831", 800)
		settings = frappe.get_single("Sales Engine Settings")
		with patch("sales_engine.sourcing.rank.ask_agent", return_value=reply((item, 50))):
			rank.ask(settings, [item])
		self.assertEqual(self.agent_runs(fields=["sourcing_run"])[0].sourcing_run, None)
