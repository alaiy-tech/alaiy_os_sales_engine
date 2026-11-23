"""Vendored from github.com/anthropics/commerce-agents at commit fd4d592 (Apache-2.0, see
LICENSE-commerce-agents).

Copied from the commerce-common and merchant-agent/core packages on 2026-11-19. The only
edits: absolute imports rewritten to ``sales_engine.vendor.*``; the Agent SDK, MCP
server, manifest and testing modules left out; and ``merchant_agent/serialization.py``'s
``listing_record`` drops an empty ``attributes`` map (marked ``sales_engine:``). Do not
change these files otherwise; the LangChain runtime that drives them lives in
``sales_engine.merchant``.
"""
