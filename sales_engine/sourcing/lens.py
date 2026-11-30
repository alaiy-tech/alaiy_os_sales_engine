import re
from urllib.parse import urlparse

import frappe
import requests

from sales_engine.sourcing.common import NotSet, required

SERPAPI = "https://serpapi.com/search.json"
PRODUCT_PAGE = re.compile(r"/(?:dp|gp/product)/([A-Z0-9]{10})(?:[/?]|$)")


class SearchesUsedUp(NotSet):
	pass


def search(image_url):
	settings = frappe.get_single("Sales Engine Settings")
	required(settings, "lens_country", "request_timeout_s")
	key = settings.get_password("serpapi_api_key", raise_exception=False)
	if not key:
		raise NotSet("not set: serpapi_api_key")
	params = {"engine": "google_lens", "url": image_url, "country": settings.lens_country, "hl": "en", "api_key": key}
	for attempt in (1, 2):
		answer = requests.get(SERPAPI, params=params, timeout=settings.request_timeout_s)
		try:
			body = answer.json()
		except ValueError:
			body = {}
		error = body.get("error") or ""
		if "run out of searches" in error.lower():
			raise SearchesUsedUp("SerpApi searches used up")
		if "hasn't returned any results" in error:
			return []
		if answer.status_code == 200 and not error:
			return amazon_in(body.get("visual_matches") or [], image_url)
		if attempt == 2:
			raise ValueError(f"SerpApi: {error or answer.status_code}")


def amazon_in(matches, image_url):
	found = {}
	for match in matches:
		link = match.get("link") or ""
		host = urlparse(link).netloc.lower()
		hit = PRODUCT_PAGE.search(urlparse(link).path + "/")
		if not (host == "amazon.in" or host.endswith(".amazon.in")) or not hit or hit.group(1) in found:
			continue
		found[hit.group(1)] = {"asin": hit.group(1), "title": match.get("title"), "image_url": match.get("thumbnail") or match.get("image"), "found_by": image_url}
	return list(found.values())
