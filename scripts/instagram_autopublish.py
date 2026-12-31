#!/usr/bin/env python3
"""Evidence-gated Instagram promotion preview and append-only publisher.

The default mode is a deterministic dry run. This module deliberately does not
change the existing detector's review-only contract. Production writes require
the CLI flag, a reviewed policy version, an enabled policy, and an explicit
repository-side kill-switch configuration.
"""

from __future__ import annotations

import argparse
import copy
import hashlib
import json
import math
import os
import re
import sys
from datetime import date, datetime, time, timedelta
from difflib import SequenceMatcher
from pathlib import Path
from typing import Callable
from urllib.parse import urlparse
from urllib.request import Request, urlopen

import detect_instagram_menu as detector
import update_menu

REPO_ROOT = Path(__file__).resolve().parents[1]
CANDIDATES_PATH = REPO_ROOT / "data" / "instagram_candidates.json"
POLICY_PATH = REPO_ROOT / "data" / "instagram_autopublish_policy.json"
PROMOTIONS_PATH = REPO_ROOT / "data" / "promotions.json"
MENU_PATH = REPO_ROOT / "menu.json"
PREVIEW_PATH = REPO_ROOT / "data" / "autopublish_preview.json"
DIFF_PATH = REPO_ROOT / "data" / "autopublish_diff.json"
OCR_SCHEMA_VERSION = 1
PRICE_EVIDENCE_RE = re.compile(r"(?:HK\s*\$|HKD)\s*(\d+(?:\.\d+)?)", re.IGNORECASE)
AMBIGUOUS_PRICE_RE = re.compile(r"(?:^|[^A-Za-z])\$\s*(\d+(?:\.\d+)?)")
RESTRICTION_RE = re.compile(r"只限|僅限|仅限|指定分店|分店限定|限定店舖|限定店铺|除外|不適用|不包括|不包含|不含|恕不供應|恕不適用")
UNSUPPORTED_PACKAGE_RE = re.compile(r"套裝|套组|套餐|加購|加购|贈品|赠品|消費滿|消费满|即可加購|即可加购|set meal|bundle", re.IGNORECASE)
UNTIL_SOLD_RE = re.compile(r"售完即止|售罄|數量有限|数量有限")
OPEN_ENDED_RE = re.compile(r"長期供應|长期供应|不限期|不設期限|不设期限")
MAX_OCR_IMAGE_BYTES = 12 * 1024 * 1024


def allowed_public_image_url(url: str) -> bool:
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    return parsed.scheme == "https" and (
        host == "instagram.com"
        or host.endswith(".instagram.com")
        or host == "cdninstagram.com"
        or host.endswith(".cdninstagram.com")
        or host == "fbcdn.net"
        or host.endswith(".fbcdn.net")
    )


def fetch_public_image_bytes(url: str) -> bytes:
    if not allowed_public_image_url(url):
        raise ValueError("OCR image URL is outside the public Instagram media host allowlist")
    request = Request(
        url,
        headers={
            "User-Agent": "Mozilla/5.0 (compatible; sushiro-counter-menu-evidence/1.0)",
            "Accept": "image/avif,image/webp,image/apng,image/*,*/*;q=0.8",
        },
    )
    with urlopen(request, timeout=20) as response:
        if not allowed_public_image_url(response.geturl()):
            raise ValueError("Public Instagram media redirected outside the allowed host list")
        content_type = response.headers.get("Content-Type", "").split(";", 1)[0].lower()
        if not content_type.startswith("image/"):
            raise ValueError("Public media URL did not return an image")
        payload = response.read(MAX_OCR_IMAGE_BYTES + 1)
    if not payload or len(payload) > MAX_OCR_IMAGE_BYTES:
        raise ValueError("Public Instagram image is empty or exceeds the size limit")
    return payload


def normalize_name(value: str) -> str:
    value = detector.normalize(value).casefold()
    return re.sub(r"[\s\-‐‑–—_·•・,，。:：()（）\[\]【】]+", "", value)


def json_digest(value: object) -> str:
    payload = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def file_digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def read_json(path: Path) -> dict[str, object]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"Cannot read JSON file {path}: {exc}") from exc
    if not isinstance(value, dict):
        raise ValueError(f"JSON root must be an object: {path}")
    return value


def write_json(path: Path, value: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def parse_timestamp(value: object) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        result = datetime.fromisoformat(value)
    except ValueError:
        return None
    if result.tzinfo is None:
        result = result.replace(tzinfo=detector.HONG_KONG_TZ)
    return result.astimezone(detector.HONG_KONG_TZ)


def validate_policy(policy: dict[str, object]) -> None:
    if policy.get("schemaVersion") != 1:
        raise ValueError("Unsupported auto-publish policy schema")
    if not isinstance(policy.get("policyVersion"), str) or not policy["policyVersion"].strip():
        raise ValueError("Policy version is required")
    for flag in ("productionEnabled", "killSwitch", "requireCompleteCarouselOcr", "allowOfficialHkDollarContext"):
        if not isinstance(policy.get(flag), bool):
            raise ValueError(f"Policy flag must be boolean: {flag}")
    if policy.get("sourceAccount") != "sushiro.hk":
        raise ValueError("Only the configured Sushiro HK account is supported")
    bounds = policy.get("priceBoundsHKD")
    if not isinstance(bounds, dict):
        raise ValueError("priceBoundsHKD must be an object")
    minimum, maximum = bounds.get("minimum"), bounds.get("maximum")
    if any(isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) for value in (minimum, maximum)):
        raise ValueError("Price bounds must be finite numbers")
    if minimum <= 0 or maximum < minimum:
        raise ValueError("Price bounds are invalid")
    for key in ("minimumOcrConfidence", "fuzzyNameMatchThreshold"):
        value = policy.get(key)
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 < value <= 1:
            raise ValueError(f"Policy threshold must be between zero and one: {key}")
    for key in ("maximumEvidenceAgeHours", "maximumItemsPerRun", "maximumItemsPerCampaign", "maximumPromotionsPerRun"):
        value = policy.get(key)
        if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
            raise ValueError(f"Policy limit must be a positive integer: {key}")
    for key in ("protectedPostIds", "protectedPromotionIds", "protectedItemIds", "protectedItemNames"):
        value = policy.get(key)
        if not isinstance(value, list) or any(not isinstance(entry, str) or not entry.strip() for entry in value):
            raise ValueError(f"Policy protection list is invalid: {key}")
    providers = policy.get("trustedOcrProviders")
    if not isinstance(providers, list) or any(not isinstance(entry, str) or not entry.strip() for entry in providers):
        raise ValueError("trustedOcrProviders must be a list of non-empty provider identifiers")
    listing = policy.get("captionListing")
    if listing is not None and (
        not isinstance(listing, dict) or not isinstance(listing.get("enabled"), bool)
        or isinstance(listing.get("displayDays"), bool) or not isinstance(listing.get("displayDays"), int)
        or not 1 <= listing["displayDays"] <= 90
    ):
        raise ValueError("captionListing needs a boolean enabled flag and 1-90 displayDays")
    unattended = policy.get("unattended")
    if (not isinstance(unattended, dict) or not isinstance(unattended.get("enabled"), bool)
            or not isinstance(unattended.get("policyVersion"), str)
            or not unattended["policyVersion"].strip()
            or (unattended.get("approvedPolicyVersion") is not None
                and unattended.get("approvedPolicyVersion") != unattended["policyVersion"])
            or not isinstance(unattended.get("allowNewPromotions", False), bool)
            or isinstance(unattended.get("maximumItemsPerRun"), bool)
            or not isinstance(unattended.get("maximumItemsPerRun"), int)
            or not 1 <= unattended["maximumItemsPerRun"] <= 3):
        raise ValueError("Unattended policy must be versioned, disabled by default, and limited to 1-3 items")


def validate_candidate_document(document: dict[str, object]) -> None:
    if document.get("schemaVersion") != 1 or not isinstance(document.get("posts"), list) or len(document["posts"]) > 200:
        raise ValueError("Invalid Instagram candidate document")
    if document.get("account") != "sushiro.hk":
        raise ValueError("Candidate document is not for the configured Sushiro HK account")
    seen: set[str] = set()
    for post in document["posts"]:
        if not isinstance(post, dict):
            raise ValueError("Candidate post must be an object")
        if post.get("reviewStatus") != "review-only" or post.get("requiresReview") is False:
            raise ValueError("Instagram source candidates must remain review-only")
        if post.get("verificationStatus") not in {None, "unverified"}:
            raise ValueError("The auto-publish engine cannot accept pre-verified detector candidates")
        url = post.get("url")
        post_id = post.get("postId")
        canonical = detector.canonical_post_url(url) if isinstance(url, str) else None
        if not canonical or canonical != url:
            raise ValueError(f"Candidate has a non-canonical public source URL: {url}")
        expected_id = detector.canonical_post_id(canonical)
        if post_id is not None and post_id != expected_id:
            raise ValueError(f"Candidate post ID does not match source URL: {url}")
        if canonical in seen:
            raise ValueError(f"Duplicate candidate source URL: {canonical}")
        seen.add(canonical)
        items = post.get("items", [])
        if not isinstance(items, list):
            raise ValueError(f"Candidate items must be a list: {canonical}")
        for item in items:
            if not isinstance(item, dict) or not isinstance(item.get("name"), str) or not item["name"].strip():
                raise ValueError(f"Candidate item has no reliable name: {canonical}")
            if item.get("verificationStatus") not in {None, "unverified"}:
                raise ValueError(f"Detector item must remain unverified: {canonical}")


def validate_ocr_document(document: dict[str, object] | None) -> dict[str, dict[str, object]]:
    if document is None:
        return {}
    if document.get("schemaVersion") != OCR_SCHEMA_VERSION or not isinstance(document.get("posts"), list):
        raise ValueError("Invalid OCR evidence sidecar schema")
    by_id: dict[str, dict[str, object]] = {}
    for post in document["posts"]:
        if not isinstance(post, dict) or not isinstance(post.get("postId"), str):
            raise ValueError("OCR evidence post must include a postId")
        if post["postId"] in by_id:
            raise ValueError(f"Duplicate OCR evidence for post {post['postId']}")
        if not isinstance(post.get("images"), list) or not isinstance(post.get("items", []), list):
            raise ValueError(f"OCR evidence images/items must be lists: {post['postId']}")
        by_id[post["postId"]] = post
    return by_id


def attach_ocr_items(
    post: dict[str, object],
    ocr_post: dict[str, object] | None,
    policy: dict[str, object],
) -> tuple[list[dict[str, object]], list[str]]:
    raw_items = post.get("items") if isinstance(post.get("items"), list) else []
    items = [dict(item) for item in raw_items if isinstance(item, dict)]
    if not ocr_post:
        return items, []
    reasons: list[str] = []
    if ocr_post.get("provider") not in policy.get("trustedOcrProviders", []):
        reasons.append("ocr_provider_not_trusted")
    if ocr_post.get("fingerprint") != post.get("contentFingerprint"):
        reasons.append("ocr_source_fingerprint_mismatch")
    if ocr_post.get("coverageComplete") is not True:
        reasons.append("carousel_ocr_coverage_incomplete")
    candidate_images = post.get("imageUrls") if isinstance(post.get("imageUrls"), list) else []
    image_entries = ocr_post.get("images") if isinstance(ocr_post.get("images"), list) else []
    ocr_images: dict[str, dict[str, object]] = {}
    for image in image_entries:
        if not isinstance(image, dict) or not isinstance(image.get("url"), str):
            reasons.append("ocr_image_record_invalid")
            continue
        url = image["url"]
        if url in ocr_images:
            reasons.append("ocr_image_duplicate")
            continue
        ocr_images[url] = image
        if image.get("status") != "complete":
            reasons.append("carousel_ocr_image_failed")
        confidence = image.get("confidence")
        if (
            isinstance(confidence, bool)
            or not isinstance(confidence, (int, float))
            or not math.isfinite(confidence)
            or not policy["minimumOcrConfidence"] <= confidence <= 1
        ):
            reasons.append("carousel_ocr_confidence_ambiguous")
        if not isinstance(image.get("sha256"), str) or not re.fullmatch(r"[0-9a-f]{64}", image["sha256"]):
            reasons.append("ocr_image_hash_missing")
    if set(candidate_images) != set(ocr_images):
        reasons.append("carousel_ocr_did_not_cover_all_exposed_images")

    by_name = {normalize_name(str(item.get("name", ""))): item for item in items}
    for raw_ocr_item in ocr_post.get("items", []):
        if not isinstance(raw_ocr_item, dict):
            reasons.append("ocr_item_record_invalid")
            continue
        name = raw_ocr_item.get("name")
        if not isinstance(name, str) or not detector.reliable_item_name(name):
            reasons.append("ocr_item_name_unreliable")
            continue
        confidence = raw_ocr_item.get("confidence")
        if (
            isinstance(confidence, bool)
            or not isinstance(confidence, (int, float))
            or not math.isfinite(confidence)
            or not policy["minimumOcrConfidence"] <= confidence <= 1
        ):
            reasons.append("ocr_item_confidence_ambiguous")
            continue
        image_url = raw_ocr_item.get("imageUrl")
        image = ocr_images.get(image_url) if isinstance(image_url, str) else None
        if not image or raw_ocr_item.get("imageSha256") != image.get("sha256"):
            reasons.append("ocr_item_image_provenance_mismatch")
            continue
        quote = raw_ocr_item.get("priceEvidenceText")
        price_match = PRICE_EVIDENCE_RE.search(quote) if isinstance(quote, str) else None
        price = raw_ocr_item.get("price")
        if not price_match or isinstance(price, bool) or not isinstance(price, (int, float)) or not math.isfinite(price):
            reasons.append("ocr_price_not_explicit_hkd")
            continue
        if float(price_match.group(1)) != float(price):
            reasons.append("ocr_price_evidence_mismatch")
            continue
        item = by_name.get(normalize_name(name))
        caption_price = _numeric_price(item) if item else None
        if item and item.get("priceConfidence") == "explicit-hkd" and caption_price is not None and caption_price != float(price):
            reasons.append("caption_ocr_price_conflict")
            continue
        if item is None:
            item = {
                "id": detector.candidate_item_id(str(post["url"]), name),
                "name": name,
                "itemType": raw_ocr_item.get("itemType", detector.classify_item_type(name)),
                "foodCategory": raw_ocr_item.get("foodCategory", "drink" if detector.classify_item_type(name) == "drink" else "food"),
                "purchaseCondition": raw_ocr_item.get("purchaseCondition", "standard"),
            }
            items.append(item)
            by_name[normalize_name(name)] = item
        evidence = dict(raw_ocr_item)
        evidence["source"] = "ocr"
        evidence["provider"] = ocr_post.get("provider")
        item["ocrEvidence"] = evidence
        if "price" not in item:
            item["price"] = price
            item["currency"] = "HKD"
            item["priceConfidence"] = "explicit-hkd"
            item["priceEvidenceSource"] = "ocr"
            item["priceEvidenceQuote"] = quote
            item["priceEvidenceText"] = quote
        for field in (
            "startDate", "endDate", "dateEvidenceText", "dateConfidence", "supplyCondition",
            "availabilityEvidenceText", "branchScope", "branchEvidenceText", "branchExclusions",
        ):
            if field in raw_ocr_item and field not in item:
                item[field] = raw_ocr_item[field]
    return items, sorted(set(reasons))


def verify_ocr_image_bytes(
    post: dict[str, object],
    ocr_post: dict[str, object] | None,
    *,
    image_fetcher: Callable[[str], bytes],
) -> list[str]:
    if not ocr_post:
        return []
    reasons: list[str] = []
    candidate_images = post.get("imageUrls") if isinstance(post.get("imageUrls"), list) else []
    for image in ocr_post.get("images", []):
        if not isinstance(image, dict):
            continue
        url = image.get("url")
        expected = image.get("sha256")
        if not isinstance(url, str) or url not in candidate_images:
            continue
        try:
            actual = hashlib.sha256(image_fetcher(url)).hexdigest()
        except Exception as exc:
            reasons.append(f"ocr_source_image_unavailable:{type(exc).__name__}")
            continue
        if actual != expected:
            reasons.append("ocr_source_image_hash_mismatch")
    return sorted(set(reasons))


def build_live_snapshot(
    post: dict[str, object],
    *,
    as_of: datetime,
    instagram_fetcher: Callable[[str], str],
) -> tuple[dict[str, object] | None, str | None]:
    url = str(post.get("url") or "")
    try:
        page = instagram_fetcher(url)
    except Exception as exc:
        return None, f"live_source_unavailable:{type(exc).__name__}"
    parsed = detector.parse_public_page(page, url)
    if not detector.has_usable_post_metadata(url, parsed):
        return None, "live_source_metadata_unusable"
    metadata = parsed.get("metadata") if isinstance(parsed.get("metadata"), dict) else {}
    fresh = detector.make_candidate(
        url,
        metadata,
        parsed.get("imageUrls") if isinstance(parsed.get("imageUrls"), list) else [],
        today=as_of.date(),
    )
    return fresh, None


def evidence_age_reason(post: dict[str, object], as_of: datetime, maximum_hours: int) -> str | None:
    observed = parse_timestamp(post.get("observedAt"))
    if observed is None:
        return "candidate_observation_time_missing"
    age = as_of - observed
    if age < timedelta(0) and as_of.time() == time.min and observed.date() == as_of.date():
        # --as-of is day-precision; same-day scan timestamps remain current.
        age = timedelta(0)
    if age < timedelta(minutes=-5):
        return "candidate_observation_time_in_future"
    if age > timedelta(hours=maximum_hours):
        return "candidate_evidence_stale"
    return None


def _live_item_by_name(fresh_post: dict[str, object] | None, name: str) -> dict[str, object] | None:
    if not fresh_post:
        return None
    for item in fresh_post.get("items", []):
        if isinstance(item, dict) and normalize_name(str(item.get("name", ""))) == normalize_name(name):
            return item
    return None


def _numeric_price(item: dict[str, object]) -> float | None:
    value = item.get("price")
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return None
    return float(value)


def _date_evidence_matches(item: dict[str, object], published: date | None, as_of: date) -> bool:
    evidence = item.get("dateEvidenceText")
    start = item.get("startDate")
    end = item.get("endDate")
    if not isinstance(evidence, str) or not evidence.strip() or not isinstance(start, str):
        return False
    parsed_start, parsed_end = detector.parse_date_window(evidence, published_date=published, today=as_of)
    return parsed_start == start and parsed_end == end


def _verified_catalog(menu: dict[str, object], promotions: dict[str, object]) -> tuple[dict[str, dict[str, object]], dict[str, dict[str, object]]]:
    by_name: dict[str, dict[str, object]] = {}
    by_id: dict[str, dict[str, object]] = {}
    categories = menu.get("categories") if isinstance(menu.get("categories"), dict) else {}
    for category, items in categories.items():
        if not isinstance(items, list):
            continue
        for item in items:
            if not isinstance(item, dict):
                continue
            indexed = {**item, "_source": "menu", "_category": category}
            name_key = normalize_name(str(item.get("name", "")))
            item_id = item.get("id")
            if name_key:
                by_name[name_key] = indexed
            if isinstance(item_id, str):
                by_id[item_id] = indexed
    for promotion in promotions.get("promotions", []):
        if not isinstance(promotion, dict):
            continue
        if promotion.get("verificationStatus") != "verified":
            continue
        for item in promotion.get("items", []):
            if not isinstance(item, dict) or item.get("verificationStatus") != "verified":
                continue
            indexed = {**item, "_source": "promotion", "_promotion": promotion}
            name_key = normalize_name(str(item.get("name", "")))
            item_id = item.get("id")
            if name_key:
                by_name[name_key] = indexed
            if isinstance(item_id, str):
                by_id[item_id] = indexed
    return by_name, by_id


def _catalog_conflict(
    item: dict[str, object],
    *,
    catalog_by_name: dict[str, dict[str, object]],
    catalog_by_id: dict[str, dict[str, object]],
    threshold: float,
    allowed_promotion_id: str | None = None,
) -> list[str]:
    reasons: list[str] = []
    name = str(item.get("name", ""))
    name_key = normalize_name(name)
    item_id = item.get("id")
    existing_id = item.get("existingMenuId")
    if isinstance(existing_id, str) and existing_id:
        existing_by_id = catalog_by_id.get(existing_id)
        same_campaign = bool(
            allowed_promotion_id
            and existing_by_id
            and existing_by_id.get("_source") == "promotion"
            and isinstance(existing_by_id.get("_promotion"), dict)
            and existing_by_id["_promotion"].get("id") == allowed_promotion_id
            and _numeric_price(existing_by_id) == _numeric_price(item)
        )
        if not same_campaign:
            reasons.append("already_matches_live_menu")
    if isinstance(item_id, str) and item_id in catalog_by_id:
        existing = catalog_by_id[item_id]
        if normalize_name(str(existing.get("name", ""))) != name_key:
            reasons.append("menu_item_id_collision")
        else:
            reasons.append("already_verified_item_id")
    existing = catalog_by_name.get(name_key)
    if existing:
        old_price, new_price = _numeric_price(existing), _numeric_price(item)
        same_campaign = bool(
            allowed_promotion_id
            and existing.get("_source") == "promotion"
            and isinstance(existing.get("_promotion"), dict)
            and existing["_promotion"].get("id") == allowed_promotion_id
        )
        if old_price is not None and new_price is not None and old_price != new_price:
            reasons.append("verified_price_conflict")
        elif not same_campaign:
            reasons.append("duplicate_verified_item")
    elif name_key:
        closest = max(
            ((SequenceMatcher(None, name_key, old_name).ratio(), old) for old_name, old in catalog_by_name.items()),
            default=(0.0, None),
            key=lambda pair: pair[0],
        )
        if closest[0] >= threshold and closest[1] is not None:
            reasons.append("possible_duplicate_name")
    return sorted(set(reasons))


def _verify_official_price(
    item: dict[str, object],
    *,
    official_fetcher: Callable[[str], str],
) -> tuple[bool, str | None, str | None]:
    evidence = item.get("officialPriceEvidence")
    if not isinstance(evidence, dict):
        return False, None, "official_price_evidence_missing"
    source_url = evidence.get("sourceUrl")
    parsed_url = urlparse(source_url) if isinstance(source_url, str) else None
    if not parsed_url or parsed_url.scheme != "https" or parsed_url.hostname not in {"sushirohk.com.hk", "www.sushirohk.com.hk"}:
        return False, None, "official_price_source_not_allowlisted"
    try:
        page = official_fetcher(source_url)
        official_items = update_menu.parse_items(page)
    except Exception as exc:
        return False, source_url, f"official_price_source_unavailable:{type(exc).__name__}"
    name_key = normalize_name(str(item.get("name", "")))
    price = _numeric_price(item)
    matches = [
        found for found in official_items
        if normalize_name(str(found.get("name", ""))) == name_key
        and _numeric_price(found) == price
    ]
    if len(matches) != 1:
        return False, source_url, "official_price_not_exactly_confirmed"
    return True, source_url, None


def _evaluate_item(
    post: dict[str, object],
    item: dict[str, object],
    *,
    post_reasons: list[str],
    fresh_post: dict[str, object] | None,
    live_error: str | None,
    ocr_post: dict[str, object] | None,
    ocr_reasons: list[str],
    policy: dict[str, object],
    catalog_by_name: dict[str, dict[str, object]],
    catalog_by_id: dict[str, dict[str, object]],
    as_of: datetime,
    official_fetcher: Callable[[str], str],
) -> tuple[dict[str, object], dict[str, object] | None]:
    reasons = list(post_reasons) + list(ocr_reasons)
    name = str(item.get("name", "")).strip()
    item_type = item.get("itemType") if item.get("itemType") in detector.ITEM_TYPES else detector.classify_item_type(name)
    purchase = item.get("purchaseCondition", "standard")
    if not detector.reliable_item_name(name):
        reasons.append("item_name_unreliable")
    if item_type not in {"dish", "drink"}:
        reasons.append("merchandise_or_unsupported_item_type")
    if purchase != "standard":
        reasons.append("conditional_add_on_or_unknown_purchase_condition")
    if UNSUPPORTED_PACKAGE_RE.search(name):
        reasons.append("bundle_threshold_or_gift_not_a_standalone_menu_item")

    post_id = str(post.get("postId") or detector.canonical_post_id(str(post.get("url", ""))))
    protected_ids = {value.casefold() for value in policy["protectedItemIds"]}
    protected_names = {normalize_name(value) for value in policy["protectedItemNames"]}
    protected_posts = {value.casefold() for value in policy["protectedPostIds"]}
    if post_id.casefold() in protected_posts or str(item.get("id", "")).casefold() in protected_ids or normalize_name(name) in protected_names:
        reasons.append("protected_pr_10_candidate")

    price_source = item.get("priceEvidenceSource")
    price_confidence = item.get("priceConfidence")
    price = _numeric_price(item)
    price_quote = item.get("priceEvidenceQuote") or item.get("priceEvidenceText") or item.get("priceText")
    price_match = PRICE_EVIDENCE_RE.search(price_quote) if isinstance(price_quote, str) else None
    # Experimental HK-context pilot. The "$" marker on its own is NOT proof
    # of HKD; require the actual Instagram post to reproduce the exact
    # candidate item name + price and prove the author via a structured
    # metadata field, not just a mention in someone else's caption.
    context_text = item.get("priceText")
    context_match = re.fullmatch(r"\$\s*(\d+(?:\.\d+)?)", context_text.strip()) if isinstance(context_text, str) else None
    live_item_for_context = _live_item_by_name(fresh_post, name)
    campaign_label = item.get("campaignLabel")
    campaign_caption_confirmed = bool(
        campaign_label and live_item_for_context
        and live_item_for_context.get("campaignLabel") == campaign_label
        and fresh_post is not None
        and detector.caption_body(str(post.get("caption", ""))) == detector.caption_body(str(fresh_post["caption"]))
        and item.get("priceEvidenceQuote") == live_item_for_context.get("priceEvidenceQuote")
        and item.get("dateEvidenceText") == live_item_for_context.get("dateEvidenceText")
        and item.get("availabilityEvidenceText") == live_item_for_context.get("availabilityEvidenceText")
        and not live_error
    )
    if campaign_label and not campaign_caption_confirmed:
        reasons.append("campaign_caption_evidence_mismatch")
    live_author = fresh_post.get("authorEvidence") if isinstance(fresh_post, dict) else None
    # Public Instagram metadata may encode its author as
    # "sushiro.hk 建立於" in og:description. Accept ONLY that exact author
    # attribution shape, not an arbitrary @mention in a caption.
    verified_author_field = bool(
        isinstance(live_author, dict)
        and (
            live_author.get("sourceField") in {"article:author", "author", "og:title"}
            or (
                live_author.get("sourceField") == "og:description"
                and isinstance(live_author.get("evidenceText"), str)
                and re.fullmatch(
                    r"@?sushiro\.hk\s+(?:建立於|created|on\s+instagram)",
                    str(live_author["evidenceText"]).strip(),
                    re.IGNORECASE,
                ) is not None
            )
        )
    )
    official_hk_context = bool(
        policy.get("allowOfficialHkDollarContext") is True
        and price_source == "caption"
        and price_confidence == "ambiguous-currency"
        and context_match is not None
        and live_item_for_context is not None
        and live_item_for_context.get("priceConfidence") == "ambiguous-currency"
        and live_item_for_context.get("priceText") == context_text
        and isinstance(live_author, dict)
        and live_author.get("account") == "sushiro.hk"
        and verified_author_field
        and fresh_post is not None
        and (campaign_caption_confirmed or fresh_post.get("contentFingerprint") == post.get("contentFingerprint"))
        and not live_error
    )
    if official_hk_context:
        price = float(context_match.group(1))
        price_source = "official-hk-context"
        price_confidence = "inferred-hkd-from-official-account"
        price_quote = context_text
    listing = policy.get("captionListing") or {}
    live_caption = detector.caption_body(str(fresh_post.get("caption", ""))) if fresh_post else ""
    # Owner-approved rule: a literal "name｜price" row in the official caption may
    # list without carousel OCR or an end date. Any purchase condition or branch
    # restriction anywhere in the caption disqualifies the whole post.
    caption_listing = bool(
        listing.get("enabled") is True
        and not campaign_label
        and price_source in {"caption", "official-hk-context"}
        and live_item_for_context is not None
        and verified_author_field
        and not live_error
        and re.search(
            re.escape(name) + r"\s*[｜|]\s*" + re.escape(str(item.get("priceEvidenceQuote") or "")) + r"$",
            detector.normalize(str(live_item_for_context.get("priceEvidenceText", ""))),
        )
        and item.get("priceEvidenceQuote")
        and not RESTRICTION_RE.search(live_caption)
        and not UNSUPPORTED_PACKAGE_RE.search(live_caption)
    )
    verified_source_url: str | None = None
    if not official_hk_context and (
        price_confidence == "ambiguous-currency" or (
            isinstance(item.get("priceText"), str) and AMBIGUOUS_PRICE_RE.search(str(item["priceText"]))
        )
    ):
        reasons.append("ambiguous_price_currency")
    if price_source == "caption":
        if price_confidence != "explicit-hkd" or not price_match:
            if isinstance(item.get("priceText"), str) and AMBIGUOUS_PRICE_RE.search(str(item["priceText"])):
                reasons.append("ambiguous_price_currency")
            else:
                reasons.append("caption_price_not_explicit_hkd")
        elif price is None or float(price_match.group(1)) != price or item.get("currency") != "HKD":
            reasons.append("caption_price_evidence_mismatch")
        live_item = _live_item_by_name(fresh_post, name)
        caption_verification_required = price_confidence == "explicit-hkd" or price is not None
        if live_error and caption_verification_required:
            reasons.append("live_source_not_verified")
        elif caption_verification_required and (fresh_post is None or live_item is None):
            reasons.append("item_not_reproduced_from_live_caption")
        elif caption_verification_required and live_item and (
            _numeric_price(live_item) != price or live_item.get("priceConfidence") != "explicit-hkd"
        ):
            reasons.append("live_caption_price_mismatch")
    elif price_source == "official-hk-context":
        if not official_hk_context:
            reasons.append("official_hk_context_not_authenticated")
        verified_source_url = str(post.get("url", ""))
    elif price_source == "ocr":
        evidence = item.get("ocrEvidence") if isinstance(item.get("ocrEvidence"), dict) else {}
        confidence = evidence.get("confidence")
        if isinstance(confidence, bool) or not isinstance(confidence, (int, float)) or confidence < policy["minimumOcrConfidence"]:
            reasons.append("ocr_price_confidence_ambiguous")
        if not price_match or price is None or float(price_match.group(1)) != price or item.get("currency") != "HKD":
            reasons.append("ocr_price_not_explicit_or_mismatched")
        if not isinstance(evidence.get("nameEvidenceText"), str) or normalize_name(name) not in normalize_name(evidence["nameEvidenceText"]):
            reasons.append("ocr_name_evidence_mismatch")
        live_item = _live_item_by_name(fresh_post, name)
        if live_error:
            reasons.append("live_source_not_verified")
        elif fresh_post is None:
            reasons.append("live_source_not_verified")
        elif live_item and _numeric_price(live_item) is not None:
            if _numeric_price(live_item) != price:
                reasons.append("caption_ocr_price_conflict")
        image_url = evidence.get("imageUrl")
        image_sha = evidence.get("imageSha256")
        if not ocr_post or not isinstance(image_url, str) or not isinstance(image_sha, str):
            reasons.append("ocr_source_image_missing")
        else:
            images = [entry for entry in ocr_post.get("images", []) if isinstance(entry, dict) and entry.get("url") == image_url]
            if not images or images[0].get("sha256") != image_sha:
                reasons.append("ocr_source_image_hash_mismatch")
        verified_source_url = str(post.get("url", ""))
        ocr_evidence = item.get("ocrEvidence") if isinstance(item.get("ocrEvidence"), dict) else {}
    elif price_source == "official-source":
        confirmed, verified_source_url, official_reason = _verify_official_price(item, official_fetcher=official_fetcher)
        if not confirmed and official_reason:
            reasons.append(official_reason)
        if price is None or price_match is None or float(price_match.group(1)) != price:
            reasons.append("official_price_evidence_mismatch")
        live_item = _live_item_by_name(fresh_post, name)
        if live_error:
            reasons.append("live_source_not_verified")
        elif fresh_post is None or live_item is None:
            reasons.append("item_not_reproduced_from_live_caption")
    else:
        reasons.append("price_evidence_source_missing_or_unsupported")

    if price is None or price <= 0:
        reasons.append("price_missing_or_not_positive")
    else:
        bounds = policy["priceBoundsHKD"]
        if price < bounds["minimum"] or price > bounds["maximum"]:
            reasons.append("price_outside_policy_bounds")

    start_value = item.get("startDate")
    end_value = item.get("endDate")
    try:
        start_date = date.fromisoformat(start_value) if isinstance(start_value, str) else None
        end_date = date.fromisoformat(end_value) if isinstance(end_value, str) else None
    except ValueError:
        start_date, end_date = None, None
        reasons.append("promotion_date_invalid")
    if start_date is None:
        reasons.append("promotion_start_date_missing")
    if item.get("dateConfidence") not in {"explicit-section", "high-confidence-ocr"}:
        reasons.append("promotion_date_not_explicit")
    published = detector.parse_published_date(post.get("publishedAt"))
    if not _date_evidence_matches(item, published, as_of.date()):
        reasons.append("promotion_date_evidence_mismatch")
    live_item = _live_item_by_name(fresh_post, name)
    if live_item and (live_item.get("startDate") != start_value or live_item.get("endDate") != end_value):
        # OCR dates may enrich a caption that did not state item dates, but any
        # explicit caption dates that disagree are a hard conflict.
        if live_item.get("startDate") or live_item.get("endDate"):
            reasons.append("caption_date_conflict")
    if end_date and start_date and end_date < start_date:
        reasons.append("promotion_end_before_start")
    if price_source == "official-hk-context" and end_date is None and not (campaign_caption_confirmed or caption_listing):
        reasons.append("pilot_context_hkd_requires_fixed_end_date")
    if end_date and end_date < as_of.date():
        reasons.append("promotion_expired")
    display_until = None
    if start_date and end_date is None and listing.get("enabled") is True:
        display_until = start_date + timedelta(days=int(listing["displayDays"]) - 1)
        if display_until < as_of.date():
            reasons.append("display_window_elapsed")
    availability_text = str(item.get("availabilityEvidenceText") or item.get("dateEvidenceText") or "")
    supply_condition = item.get("supplyCondition")
    if supply_condition == "until-sold-out":
        if not UNTIL_SOLD_RE.search(availability_text):
            reasons.append("until_sold_out_not_supported_by_evidence")
    elif end_date is None and not OPEN_ENDED_RE.search(availability_text):
        reasons.append("stock_or_end_condition_unknown")
    elif end_date is not None and not availability_text.strip():
        reasons.append("availability_evidence_missing")

    branch_scope = item.get("branchScope")
    branch_evidence = str(item.get("branchEvidenceText") or "")
    if branch_scope != "all-hk" or not branch_evidence.strip() or "*" in branch_evidence or "＊" in branch_evidence:
        reasons.append("branch_scope_unknown_or_restricted")
    if RESTRICTION_RE.search(branch_evidence):
        reasons.append("branch_restriction_detected")
    if item.get("branchExclusions"):
        reasons.append("branch_exclusions_present")
    if live_item:
        if item_type != live_item.get("itemType"):
            reasons.append("live_item_type_mismatch")
        if purchase != live_item.get("purchaseCondition"):
            reasons.append("live_purchase_condition_mismatch")
        if branch_scope != live_item.get("branchScope"):
            reasons.append("live_branch_scope_mismatch")
        if normalize_name(branch_evidence) != normalize_name(str(live_item.get("branchEvidenceText") or "")):
            reasons.append("live_branch_evidence_mismatch")
        if supply_condition != live_item.get("supplyCondition"):
            reasons.append("live_supply_condition_mismatch")

    # This narrow exception uses complete literal caption rows and footer,
    # never image contents or OCR for the named campaign.
    if post.get("imageUrls") and policy.get("requireCompleteCarouselOcr") and not (campaign_caption_confirmed or caption_listing):
        if not ocr_post or ocr_post.get("coverageComplete") is not True:
            reasons.append("carousel_media_not_fully_ocr_verified")
    campaign_key = (
        f"campaign-{json_digest([campaign_label, start_value])[:16]}" if campaign_caption_confirmed else post_id
    )
    group_label = campaign_label if campaign_caption_confirmed else None
    if caption_listing:
        # Same-start items share one menu category instead of one per post.
        campaign_key = f"new-items-to-{end_value}" if end_value else "new-items"
        group_label = f"Instagram新品・至{end_value}" if end_value else "Instagram新品・售完即止"
    expected_promotion_id = f"instagram-{campaign_key}-{start_value}" if campaign_caption_confirmed and start_value else None
    reasons.extend(_catalog_conflict(
        {**item, "price": price},
        catalog_by_name=catalog_by_name,
        catalog_by_id=catalog_by_id,
        threshold=float(policy["fuzzyNameMatchThreshold"]),
        allowed_promotion_id=expected_promotion_id,
    ))
    stable_item_id = stable_promotion_item_id(campaign_key, name)
    decision = {
        "postId": post_id,
        "sourcePostUrl": post.get("url"),
        "contentFingerprint": post.get("contentFingerprint"),
        "itemName": name,
        "campaignLabel": campaign_label,
        "itemType": item_type,
        "foodCategory": "drink" if item_type == "drink" else "food",
        "candidateItemId": item.get("id"),
        "verifiedItemId": stable_item_id,
        "price": price,
        "currency": "HKD" if official_hk_context else item.get("currency"),
        "priceEvidenceSource": price_source,
        "priceEvidenceText": price_quote,
        "priceEvidenceProvider": item.get("ocrEvidence", {}).get("provider") if isinstance(item.get("ocrEvidence"), dict) else None,
        "startDate": start_value,
        "endDate": end_value,
        "dateEvidenceText": item.get("dateEvidenceText"),
        "branchScope": branch_scope,
        "branchEvidenceText": branch_evidence,
        "supplyCondition": supply_condition,
        "availabilityEvidenceText": availability_text,
        "sourceEvidenceUrl": verified_source_url or post.get("url"),
        "decision": "eligible" if not reasons else "quarantined",
        "reasons": sorted(set(reasons)),
    }
    if reasons or start_date is None or price is None:
        return decision, None
    return decision, {
        "post": post,
        "item": item,
        "postId": post_id,
        "campaignKey": campaign_key,
        "campaignLabel": group_label,
        "displayUntil": display_until.isoformat() if display_until else None,
        "itemId": stable_item_id,
        "name": name,
        "itemType": item_type,
        "price": int(price) if price.is_integer() else price,
        "startDate": start_date.isoformat(),
        "endDate": end_date.isoformat() if end_date else None,
        "supplyCondition": supply_condition,
        "branchScope": branch_scope,
        "sourceUrl": str(post.get("url")),
        "fingerprint": str(post.get("contentFingerprint") or ""),
        "publishedAt": post.get("publishedAt"),
        "observedAt": post.get("observedAt"),
        "priceEvidence": {
            "source": price_source,
            "text": price_quote,
            "nameAndPriceEvidence": (live_item_for_context if campaign_caption_confirmed else item).get("priceEvidenceText"),
            "captionSha256": json_digest(detector.caption_body(str(fresh_post.get("caption", "")))) if fresh_post else None,
            "authorEvidence": live_author,
            "sourceUrl": verified_source_url or post.get("url"),
            **({"currencyInference": "trusted-HK-official-account-context; not-explicit-HKD"} if official_hk_context else {}),
            **({"provider": ocr_evidence.get("provider")} if price_source == "ocr" else {}),
        },
        "dateEvidenceText": item.get("dateEvidenceText"),
        "branchEvidenceText": branch_evidence,
        "availabilityEvidenceText": availability_text,
    }


def stable_promotion_item_id(post_id: str, name: str) -> str:
    digest = hashlib.sha256(normalize_name(name).encode("utf-8")).hexdigest()[:10]
    safe_post_id = re.sub(r"[^A-Za-z0-9_-]", "", post_id).lower()
    return f"ig_{safe_post_id}_{digest}"


def build_promotions(eligible: list[dict[str, object]], policy_version: str) -> list[dict[str, object]]:
    grouped: dict[tuple[str, str, str | None, str | None, str], list[dict[str, object]]] = {}
    for record in eligible:
        key = (
            str(record["campaignKey"]), str(record["startDate"]), record.get("endDate"),
            record.get("supplyCondition"), str(record["branchScope"]),
        )
        grouped.setdefault(key, []).append(record)
    promotions: list[dict[str, object]] = []
    for (post_id, start_date, end_date, supply, _branch_scope), records in sorted(grouped.items(), key=lambda entry: str(entry[0])):
        source_url = str(records[0]["sourceUrl"])
        promotion_id = f"instagram-{post_id.lower()}-{start_date}"
        label = records[0].get("campaignLabel")
        category = f"期間限定・{label or ('Instagram・' + post_id)}・{start_date}"
        if not label and len({key[1:3] for key in grouped if key[0] == post_id}) > 1:
            category += f"・{end_date or '售完即止'}"
            promotion_id += f"-{end_date or 'open'}"
        items = []
        for record in sorted(records, key=lambda entry: (normalize_name(str(entry["name"])), str(entry["itemId"]))):
            items.append({
                "id": record["itemId"],
                "name": record["name"],
                "price": record["price"],
                "verificationStatus": "verified",
                "verificationEvidence": record["priceEvidence"],
                **({"displayUntil": record["displayUntil"]} if record.get("displayUntil") else {}),
                **({"saleEvidence": {"startDateText": record["dateEvidenceText"],
                                     "branchText": record["branchEvidenceText"],
                                     "stockText": record["availabilityEvidenceText"]}} if label else {}),
            })
        published_dates = [record.get("publishedAt") for record in records if isinstance(record.get("publishedAt"), str)]
        promotion: dict[str, object] = {
            "id": promotion_id,
            "category": category,
            "verificationStatus": "verified",
            "sourceUrls": sorted({r["sourceUrl"] for r in records} | {
                url for r in records for url in r.get("equivalentSources", [])
            }),
            "announcementDate": min(published_dates) if published_dates else None,
            "startDate": start_date,
            "endDate": end_date,
            "availability": "售完即止；分店供應以官方公告為準。" if supply == "until-sold-out" else "期間限定；分店供應以官方公告為準。",
            "items": items,
            **({"supplyCondition": supply, "branchScope": "all-hk",
                "campaignKey": post_id, "campaignLabel": label,
                **({"lifecycle": {"revalidationIntervalDays": 1}} if supply == "until-sold-out" else {})}
               if label else {}),
            "verificationAudit": {
                "method": "evidence-gated-instagram-policy",
                "policyVersion": policy_version,
                "sourcePostId": records[0]["postId"],
                "sourcePostIds": sorted({r["postId"] for r in records} | {
                    detector.canonical_post_id(url) for r in records for url in r.get("equivalentSources", [])
                }),
                "sourceFingerprint": records[0]["fingerprint"],
                "observedAt": records[0].get("observedAt"),
                "dateEvidenceText": records[0].get("dateEvidenceText"),
                "branchEvidenceText": records[0].get("branchEvidenceText"),
                "availabilityEvidenceText": records[0].get("availabilityEvidenceText"),
                "sourceHistory": [{
                    "sourcePostId": records[0]["postId"],
                    "sourcePostIds": sorted({r["postId"] for r in records} | {
                        detector.canonical_post_id(url) for r in records for url in r.get("equivalentSources", [])
                    }),
                    "sourceFingerprint": records[0]["fingerprint"],
                    "observedAt": records[0].get("observedAt"),
                    "dateEvidenceText": records[0].get("dateEvidenceText"),
                    "branchEvidenceText": records[0].get("branchEvidenceText"),
                    "availabilityEvidenceText": records[0].get("availabilityEvidenceText"),
                }],
            },
        }
        promotions.append(promotion)
    return promotions


def merge_campaign_extension(existing: dict[str, object], proposed: dict[str, object]) -> tuple[dict[str, object], set[str], set[str]]:
    """Append verified products to the same campaign without replacing old evidence."""
    structural_fields = ("id", "category", "startDate", "endDate", "supplyCondition", "branchScope")
    if any(existing.get(field) != proposed.get(field) for field in structural_fields):
        return copy.deepcopy(existing), set(), {str(item.get("id")) for item in proposed.get("items", [])}
    if existing.get("verificationStatus") != "verified":
        return copy.deepcopy(existing), set(), {str(item.get("id")) for item in proposed.get("items", [])}
    merged = copy.deepcopy(existing)
    items = [copy.deepcopy(item) for item in existing.get("items", [])]
    names = {normalize_name(str(item.get("name", ""))): item for item in items}
    ids = {str(item.get("id")): item for item in items}
    added: set[str] = set()
    conflicts: set[str] = set()
    for candidate in proposed.get("items", []):
        item_id = str(candidate.get("id", ""))
        name_key = normalize_name(str(candidate.get("name", "")))
        by_id = ids.get(item_id)
        by_name = names.get(name_key)
        if by_id or by_name:
            previous = by_id or by_name
            if (normalize_name(str(previous.get("name", ""))) != name_key
                    or _numeric_price(previous) != _numeric_price(candidate)):
                conflicts.add(item_id)
            continue
        if not item_id or not name_key:
            conflicts.add(item_id)
            continue
        clone = copy.deepcopy(candidate)
        items.append(clone)
        ids[item_id] = clone
        names[name_key] = clone
        added.add(item_id)

    if conflicts:
        # A conflicting repeat cannot change any part of an existing campaign.
        return copy.deepcopy(existing), set(), conflicts
    merged["items"] = items
    merged["sourceUrls"] = sorted(set(existing.get("sourceUrls", [])) | set(proposed.get("sourceUrls", [])))
    old_date = existing.get("announcementDate")
    new_date = proposed.get("announcementDate")
    if old_date and new_date:
        merged["announcementDate"] = min(str(old_date), str(new_date))
    elif new_date:
        merged["announcementDate"] = new_date
    merged_audit = copy.deepcopy(existing.get("verificationAudit", {}))
    new_audit = proposed.get("verificationAudit", {})
    previous_post_ids = merged_audit.get("sourcePostIds")
    next_post_ids = new_audit.get("sourcePostIds")
    merged_audit["sourcePostIds"] = sorted(
        set(previous_post_ids if isinstance(previous_post_ids, list) else [])
        | set(next_post_ids if isinstance(next_post_ids, list) else [])
    )
    history = list(merged_audit.get("sourceHistory", []))
    source = {key: new_audit.get(key) for key in (
        "sourcePostId", "sourcePostIds", "sourceFingerprint", "observedAt", "dateEvidenceText",
        "branchEvidenceText", "availabilityEvidenceText",
    ) if key in new_audit}
    if source and source not in history:
        history.append(source)
    merged_audit["sourceHistory"] = history
    merged["verificationAudit"] = merged_audit
    return merged, added, conflicts


def promotion_diff(promotions: dict[str, object], next_promotions: dict[str, object], policy_version: object) -> dict[str, object]:
    return {
        "schemaVersion": 1,
        "mode": "dry-run",
        "policyVersion": policy_version,
        "promotionsPath": "data/promotions.json",
        "beforeSha256": json_digest(promotions),
        "proposedSha256": json_digest(next_promotions),
        "wouldChangePromotions": next_promotions != promotions,
        "addedPromotionIds": sorted(
            {str(p.get("id")) for p in next_promotions.get("promotions", [])}
            - {str(p.get("id")) for p in promotions.get("promotions", [])}
        ),
        "removedPromotionIds": sorted(
            {str(p.get("id")) for p in promotions.get("promotions", [])}
            - {str(p.get("id")) for p in next_promotions.get("promotions", [])}
        ),
        "updatedVerifiedPromotionIds": sorted(
            str(p.get("id")) for p in next_promotions.get("promotions", [])
            if str(p.get("id")) in {str(old.get("id")) for old in promotions.get("promotions", [])}
            and p != next((old for old in promotions.get("promotions", []) if old.get("id") == p.get("id")), None)
        ),
        "existingPromotionCount": len(promotions.get("promotions", [])),
        "proposedPromotionCount": len(next_promotions.get("promotions", [])),
    }


def evaluate_candidates(
    candidates: dict[str, object],
    promotions: dict[str, object],
    menu: dict[str, object],
    policy: dict[str, object],
    *,
    as_of: datetime,
    ocr_document: dict[str, object] | None = None,
    instagram_fetcher: Callable[[str], str] = detector.fetch_with_retries,
    image_fetcher: Callable[[str], bytes] = fetch_public_image_bytes,
    official_fetcher: Callable[[str], str] = update_menu.fetch,
) -> dict[str, object]:
    validate_policy(policy)
    validate_candidate_document(candidates)
    update_menu.validate_promotion_data(promotions)
    ocr_by_post = validate_ocr_document(ocr_document)
    catalog_by_name, catalog_by_id = _verified_catalog(menu, promotions)
    summary_status = candidates.get("postDiscoveryStatus")
    scan_is_complete = (
        candidates.get("discoveryComplete") is True
        and candidates.get("discoveryCoverage") == "public-html-best-effort-not-exhaustive"
        and summary_status == "found"
    )
    live_cache: dict[str, tuple[dict[str, object] | None, str | None]] = {}
    eligible_records: list[dict[str, object]] = []
    decisions: list[dict[str, object]] = []

    for candidate_post in sorted(candidates["posts"], key=lambda value: (str(value.get("postId") or ""), str(value.get("url") or ""))):
        post_id = str(candidate_post.get("postId") or detector.canonical_post_id(str(candidate_post.get("url", ""))))
        global_reasons: list[str] = []
        age_reason = evidence_age_reason(candidate_post, as_of, int(policy["maximumEvidenceAgeHours"]))
        if age_reason == "candidate_observation_time_in_future":
            global_reasons.append(age_reason)
        if post_id in set(policy["protectedPostIds"]):
            global_reasons.append("protected_pr_10_source_post")

        ocr_post = ocr_by_post.get(post_id)
        fresh_post: dict[str, object] | None = None
        live_error: str | None = None
        url = str(candidate_post.get("url", ""))
        if url not in live_cache:
            # Candidate reports are discovery hints only. Re-fetch the canonical
            # public post even when the profile scan was partial or the report is
            # old, then extract current caption items and prices from that response.
            live_cache[url] = build_live_snapshot(candidate_post, as_of=as_of, instagram_fetcher=instagram_fetcher)
        fresh_post, live_error = live_cache[url]
        if live_error:
            global_reasons.extend(["live_source_not_verified", live_error])
        else:
            author = fresh_post.get("authorEvidence") if isinstance(fresh_post, dict) else None
            if not isinstance(author, dict) or author.get("account") != policy["sourceAccount"]:
                global_reasons.append("public_post_author_not_verified")
                fresh_post = None

        post = fresh_post if fresh_post is not None else candidate_post
        items, ocr_reasons = attach_ocr_items(post, ocr_post, policy)
        footer = detector.campaign_footer(str(post.get("caption", "")), detector.parse_published_date(post.get("publishedAt")))
        items = [detector.apply_campaign_evidence(
            {k: v for k, v in item.items() if k != "campaignLabel"}, footer
        ) for item in items]
        ocr_reasons.extend(verify_ocr_image_bytes(post, ocr_post, image_fetcher=image_fetcher))
        ocr_reasons = sorted(set(ocr_reasons))

        if not items:
            decisions.append({
                "postId": post_id,
                "sourcePostUrl": candidate_post.get("url"),
                "decision": "no_item_candidates",
                "reasons": sorted(set(global_reasons + ocr_reasons or ["no_item_candidates"])),
            })
            continue
        for item in items:
            decision, eligible_record = _evaluate_item(
                post,
                item,
                post_reasons=global_reasons,
                fresh_post=fresh_post,
                live_error=live_error,
                ocr_post=ocr_post,
                ocr_reasons=ocr_reasons,
                policy=policy,
                catalog_by_name=catalog_by_name,
                catalog_by_id=catalog_by_id,
                as_of=as_of,
                official_fetcher=official_fetcher,
            )
            decision["candidateObservedAt"] = candidate_post.get("observedAt")
            decision["currentSourceObservedAt"] = post.get("observedAt") if fresh_post else None
            decision["candidateEvidenceRefreshed"] = fresh_post is not None
            decisions.append(decision)
            if eligible_record:
                eligible_records.append(eligible_record)

    # If a source for the same named campaign changed or became unverifiable,
    # a second source cannot silently establish an unopposed price.
    eligible_records.sort(key=lambda item: (str(item["postId"]), str(item["startDate"]), normalize_name(str(item["name"]))))
    def quarantine(record: dict, reason: str) -> None:
        for row in decisions:
            if row.get("postId") == record["postId"] and row.get("candidateItemId") == record["item"].get("id"):
                row.update(decision="quarantined", reasons=[reason])

    grouped_names: dict[str, list[dict]] = {}
    for record in eligible_records:
        grouped_names.setdefault(normalize_name(record["name"]), []).append(record)
    accepted = []
    unverifiable = {
        (row["campaignLabel"], normalize_name(row["itemName"]))
        for row in decisions if row.get("campaignLabel") and row.get("decision") == "quarantined"
        and set(row["reasons"]) & {"source_fingerprint_changed_since_scan", "campaign_caption_evidence_mismatch",
                                  "live_source_not_verified", "public_post_author_not_verified"}
    }
    for records in grouped_names.values():
        if any((r.get("campaignLabel"), normalize_name(r["name"])) in unverifiable for r in records):
            for r in records:
                quarantine(r, "campaign_product_has_unverified_parallel_evidence")
            continue
        terms = {(r["price"], r["startDate"], r["endDate"], r["supplyCondition"], r["itemType"]) for r in records}
        if len(terms) > 1:
            for r in records:
                quarantine(r, "conflicting_product_evidence")
            continue
        first = records[0]
        first["equivalentSources"] = sorted({r["sourceUrl"] for r in records[1:]})
        accepted.append(first)
        for duplicate in records[1:]:
            quarantine(duplicate, "duplicate_candidate_name")

    proposed_promotions = build_promotions(accepted, str(policy["policyVersion"]))
    existing_by_id_for_limits = {
        str(promotion.get("id")): promotion
        for promotion in promotions.get("promotions", []) if isinstance(promotion, dict)
    }

    def resulting_campaign_size(proposed: dict[str, object]) -> int:
        current = existing_by_id_for_limits.get(str(proposed.get("id")))
        if not current:
            return len(proposed.get("items", []))
        current_items = [item for item in current.get("items", []) if isinstance(item, dict)]
        known_ids = {str(item.get("id")) for item in current_items}
        known_names = {normalize_name(str(item.get("name", ""))) for item in current_items}
        additions = {
            (str(item.get("id", "")), normalize_name(str(item.get("name", ""))))
            for item in proposed.get("items", []) if isinstance(item, dict)
            if str(item.get("id", "")) not in known_ids
            and normalize_name(str(item.get("name", ""))) not in known_names
        }
        return len(current_items) + len(additions)

    limits_exceeded = (
        len(accepted) > int(policy["maximumItemsPerRun"])
        or len(proposed_promotions) > int(policy["maximumPromotionsPerRun"])
        or any(resulting_campaign_size(p) > int(policy["maximumItemsPerCampaign"])
               for p in proposed_promotions)
    )
    if limits_exceeded:
        for decision in decisions:
            if decision.get("decision") == "eligible":
                decision["decision"] = "quarantined"
                decision["reasons"] = ["batch_change_limit_exceeded"]
        accepted = []
        proposed_promotions = []

    existing_promotions = copy.deepcopy(promotions)
    existing_ids = {str(promotion.get("id")) for promotion in existing_promotions.get("promotions", []) if isinstance(promotion, dict)}
    existing_categories = {str(promotion.get("category")) for promotion in existing_promotions.get("promotions", []) if isinstance(promotion, dict)}
    conflict_ids = {str(item.get("id")) for promotion in existing_promotions.get("promotions", []) if isinstance(promotion, dict) for item in promotion.get("items", []) if isinstance(item, dict)}
    protected_promotion_ids = set(policy["protectedPromotionIds"])
    promotions_by_id = {
        str(promotion.get("id")): promotion
        for promotion in existing_promotions.get("promotions", []) if isinstance(promotion, dict)
    }
    changed_promotions: list[dict[str, object]] = []
    rejected_ids: set[str] = set()
    for proposed in proposed_promotions:
        protected = proposed["id"] in protected_promotion_ids
        current = promotions_by_id.get(str(proposed["id"]))
        category_collision = proposed["category"] in existing_categories and current is None
        item_ids = {item["id"] for item in proposed["items"]}
        current_item_ids = {
            str(item.get("id")) for item in current.get("items", []) if isinstance(item, dict)
        } if current else set()
        item_id_conflicts = item_ids & (conflict_ids - current_item_ids)
        if protected or category_collision or item_id_conflicts or (item_ids & catalog_by_id.keys() and current is None):
            reason = ("protected_promotion_id_collision" if protected else
                      "promotion_id_or_category_conflict" if category_collision or (str(proposed["id"]) in existing_ids and current is None)
                      else "promotion_item_id_conflict")
            for record in accepted:
                if record["itemId"] in item_ids:
                    quarantine(record, reason)
            rejected_ids.update(item_ids)
        elif current is not None:
            merged, added, conflicts = merge_campaign_extension(current, proposed)
            if conflicts:
                for record in accepted:
                    if record["itemId"] in conflicts:
                        quarantine(record, "existing_campaign_product_conflict")
                rejected_ids.update(conflicts)
                safe_items = [item for item in proposed["items"] if str(item.get("id")) not in conflicts]
                if safe_items:
                    safe_proposal = {**proposed, "items": safe_items}
                    merged, added, remaining = merge_campaign_extension(current, safe_proposal)
                    if remaining:
                        added = set()
            if added or merged != current:
                existing_promotions["promotions"] = [
                    merged if str(row.get("id")) == str(proposed["id"]) else row
                    for row in existing_promotions["promotions"]
                ]
                promotions_by_id[str(proposed["id"])] = merged
                changed_promotions.append(merged)
        else:
            existing_promotions["promotions"].append(proposed)
            promotions_by_id[str(proposed["id"])] = proposed
            existing_ids.add(str(proposed["id"]))
            existing_categories.add(str(proposed["category"]))
            changed_promotions.append(proposed)
    proposed_promotions = changed_promotions
    accepted = [record for record in accepted if record["itemId"] not in rejected_ids]

    next_promotions = copy.deepcopy(existing_promotions)
    if proposed_promotions:
        next_promotions["updatedAt"] = as_of.date().isoformat()
    update_menu.validate_promotion_data(next_promotions)
    counts: dict[str, int] = {}
    for decision in decisions:
        for reason in decision.get("reasons", []):
            counts[reason] = counts.get(reason, 0) + 1
    preview = {
        "schemaVersion": 1,
        "mode": "dry-run",
        "dryRunOnly": True,
        "policyVersion": policy["policyVersion"],
        "productionAutoPublishEnabled": False,
        "killSwitch": policy["killSwitch"],
        "asOfDate": as_of.date().isoformat(),
        "sourceReport": {
            "postDiscoveryStatus": candidates.get("postDiscoveryStatus"),
            "discoveryComplete": scan_is_complete,
            "discoveryCoverage": candidates.get("discoveryCoverage", "unknown"),
            "postCount": len(candidates["posts"]),
            "candidatePullRequests": candidates.get("candidatePullRequests", []),
        },
        "summary": {
            "candidateItems": sum(1 for decision in decisions if "itemName" in decision),
            "eligibleItems": len(accepted),
            "quarantinedItems": sum(decision.get("decision") == "quarantined" for decision in decisions),
            "postsWithoutItems": sum(decision.get("decision") == "no_item_candidates" for decision in decisions),
            "promotionPreviews": len(proposed_promotions),
            "batchChangeLimitExceeded": limits_exceeded,
        },
        "reasonCounts": dict(sorted(counts.items())),
        "decisions": sorted(decisions, key=lambda entry: (str(entry.get("postId", "")), str(entry.get("itemName", "")), str(entry.get("candidateItemId", "")))),
        "eligiblePromotions": proposed_promotions,
    }
    diff = promotion_diff(promotions, next_promotions, policy["policyVersion"])
    return {"preview": preview, "diff": diff, "nextPromotions": next_promotions}


def production_gate_reasons(
    policy: dict[str, object], environment: dict[str, str] | None = None, *, mode: str = "supervised",
) -> list[str]:
    if environment is None:
        environment = os.environ
    reasons: list[str] = []
    if mode not in {"supervised", "unattended"}:
        return ["release_mode_invalid"]
    if policy.get("productionEnabled") is not True:
        reasons.append("policy_production_flag_disabled")
    if policy.get("killSwitch") is not False:
        reasons.append("policy_kill_switch_active")
    if environment.get("SUSHIRO_INSTAGRAM_AUTOPUBLISH_ENABLED", "").lower() != "true":
        reasons.append("environment_feature_flag_disabled")
    if environment.get("SUSHIRO_INSTAGRAM_AUTOPUBLISH_KILL_SWITCH", "true").lower() != "false":
        reasons.append("environment_kill_switch_active")
    if environment.get("SUSHIRO_INSTAGRAM_AUTOPUBLISH_APPROVED_POLICY_VERSION") != policy.get("policyVersion"):
        reasons.append("policy_version_not_explicitly_approved")
    if policy.get("approvedPolicyVersion") != policy.get("policyVersion"):
        reasons.append("policy_file_approval_version_mismatch")
    if mode == "unattended":
        unattended = policy.get("unattended") if isinstance(policy.get("unattended"), dict) else {}
        if unattended.get("enabled") is not True:
            reasons.append("unattended_policy_disabled")
        if environment.get("SUSHIRO_INSTAGRAM_UNATTENDED_ENABLED", "").lower() != "true":
            reasons.append("unattended_environment_flag_disabled")
        if unattended.get("approvedPolicyVersion") != unattended.get("policyVersion"):
            reasons.append("unattended_policy_file_version_not_approved")
        if environment.get("SUSHIRO_INSTAGRAM_UNATTENDED_APPROVED_POLICY_VERSION") != unattended.get("policyVersion"):
            reasons.append("unattended_policy_version_not_explicitly_approved")
    return reasons


def limit_unattended_additions(result: dict[str, object], current: dict[str, object], *, maximum_items: int) -> dict[str, object]:
    """Keep at most maximum_items new items; the rest wait for the next run.

    Evidence-only refreshes of an existing campaign are dropped because they do not
    change the menu. Any other change is left in place for the safety gate to reject.
    """
    result = copy.deepcopy(result)
    old = {str(row.get("id")): row for row in current.get("promotions", [])}
    remaining = maximum_items
    rows = []
    for row in result["nextPromotions"]["promotions"]:
        before = old.get(str(row.get("id")))
        if row == before:
            rows.append(row)
            continue
        known = {str(item.get("id")) for item in before.get("items", [])} if before else set()
        kept = [item for item in row["items"] if str(item.get("id")) in known]
        added = [item for item in row["items"] if str(item.get("id")) not in known][:remaining]
        remaining -= len(added)
        if added:
            rows.append({**row, "items": kept + added})
        elif before is not None:
            rows.append(copy.deepcopy(before) if kept == before.get("items", []) else row)
    limited = {**result["nextPromotions"], "promotions": rows}
    if rows == current.get("promotions", []):
        limited = copy.deepcopy(current)
    result["nextPromotions"] = limited
    result["diff"] = promotion_diff(current, limited, result["diff"]["policyVersion"])
    result["preview"]["eligiblePromotions"] = [row for row in rows if row != old.get(str(row.get("id")))]
    return result


def unattended_addition_reasons(
    result: dict[str, object], current: dict[str, object], *, maximum_items: int = 3, allow_new: bool = False,
) -> list[str]:
    """Permit only evidence-backed additive items in verified all-HK promotions."""
    if not result.get("diff", {}).get("wouldChangePromotions"):
        return []
    old_rows = current.get("promotions", [])
    new_rows = result.get("nextPromotions", {}).get("promotions", [])
    old = {str(row.get("id")): row for row in old_rows if isinstance(row, dict)}
    new = {str(row.get("id")): row for row in new_rows if isinstance(row, dict)}
    reasons: set[str] = set()
    created = sorted(new.keys() - old.keys())
    if old.keys() - new.keys() or (created and not allow_new):
        reasons.add("unattended_new_or_withdrawn_promotion")
    changed = [key for key in old.keys() & new.keys() if old[key] != new[key]]
    if not allow_new and len(changed) != 1:
        reasons.add("unattended_requires_one_existing_campaign")
    total_additions = 0
    decisions = result.get("preview", {}).get("decisions", [])
    for promotion_id in changed + (created if allow_new else []):
        after = new[promotion_id]
        # A new promotion has no history to preserve; every item in it is an addition.
        before = old.get(promotion_id) or {**after, "items": [], "sourceUrls": []}
        if before.get("verificationStatus") != "verified" or before.get("branchScope") != "all-hk":
            reasons.add("unattended_campaign_not_verified_all_hk")
        if any(before.get(key) != after.get(key) for key in before.keys() | after.keys()
               if key not in {"items", "sourceUrls", "verificationAudit"}):
            reasons.add("unattended_existing_campaign_metadata_changed")
        old_sources, next_sources = set(before.get("sourceUrls", [])), set(after.get("sourceUrls", []))
        if not old_sources <= next_sources:
            reasons.add("unattended_source_history_removed")
        old_audit, next_audit = before.get("verificationAudit", {}), after.get("verificationAudit", {})
        for field in old_audit.keys() | next_audit.keys():
            if field not in {"sourceHistory", "sourcePostIds"} and old_audit.get(field) != next_audit.get(field):
                reasons.add("unattended_audit_history_rewritten")
        old_history = {json.dumps(row, sort_keys=True, ensure_ascii=False) for row in old_audit.get("sourceHistory", [])}
        next_history = {json.dumps(row, sort_keys=True, ensure_ascii=False) for row in next_audit.get("sourceHistory", [])}
        if not old_history <= next_history:
            reasons.add("unattended_audit_history_removed")
        if not set(old_audit.get("sourcePostIds", [])) <= set(next_audit.get("sourcePostIds", [])):
            reasons.add("unattended_source_post_ids_removed")
        before_items = {str(item.get("id")): item for item in before.get("items", []) if isinstance(item, dict)}
        after_items = {str(item.get("id")): item for item in after.get("items", []) if isinstance(item, dict)}
        for item_id, item in before_items.items():
            after_item = after_items.get(item_id)
            if after_item != item:
                reasons.add("unattended_existing_item_changed_or_removed")
                if after_item is None or (after_item.get("withdrawal") and
                                          after_item.get("withdrawal") != item.get("withdrawal")):
                    reasons.add("unattended_withdrawal_requires_supervised_approval")
        additions = [item for item_id, item in after_items.items() if item_id not in before_items]
        old_names = {normalize_name(str(item.get("name", ""))) for item in before_items.values()}
        if any(normalize_name(str(item.get("name", ""))) in old_names for item in additions):
            reasons.add("unattended_duplicate_existing_item")
        total_additions += len(additions)
        if not additions or total_additions > maximum_items:
            reasons.add("unattended_addition_batch_out_of_bounds")
        for item in additions:
            if item.get("withdrawal") or item.get("status") == "withdrawn":
                reasons.add("unattended_withdrawal_requires_supervised_approval")
            evidence = item.get("verificationEvidence") if isinstance(item.get("verificationEvidence"), dict) else {}
            author = evidence.get("authorEvidence") if isinstance(evidence.get("authorEvidence"), dict) else {}
            matches = [row for row in decisions if isinstance(row, dict)
                       and row.get("decision") == "eligible"
                       and row.get("verifiedItemId") == item.get("id")
                       and row.get("itemName") == item.get("name")
                       and row.get("price") == item.get("price")]
            if len(matches) != 1:
                reasons.add("unattended_item_missing_unique_verified_decision")
                continue
            decision = matches[0]
            quote = str(decision.get("priceEvidenceText", ""))
            source = decision.get("priceEvidenceSource")
            explicit_hkd = source == "caption" and re.search(r"(?:HK\$|HKD\s*)\s*\d", quote, re.IGNORECASE)
            inferred_hkd = (
                source == "official-hk-context" and re.fullmatch(r"\$\s*\d+(?:\.\d+)?", quote)
                and evidence.get("currencyInference") == "trusted-HK-official-account-context; not-explicit-HKD"
                and author.get("account") == "sushiro.hk" and author.get("confidence") == "high"
            )
            if not (explicit_hkd or inferred_hkd):
                reasons.add("unattended_price_evidence_ambiguous_or_ocr")
            if author.get("account") != "sushiro.hk" or author.get("confidence") != "high":
                reasons.add("unattended_author_not_independently_verified")
            if decision.get("itemType") not in {"dish", "drink"}:
                reasons.add("unattended_item_type_unsupported")
            if (decision.get("branchScope") != "all-hk"
                    or decision.get("startDate") != after.get("startDate")
                    or decision.get("endDate") != after.get("endDate")
                    or decision.get("supplyCondition") != after.get("supplyCondition")):
                reasons.add("unattended_branch_or_date_evidence_uncertain")
            sale_evidence = item.get("saleEvidence") if isinstance(item.get("saleEvidence"), dict) else {}
            if (evidence.get("source") != source or evidence.get("sourceUrl") != decision.get("sourceEvidenceUrl")
                    or not isinstance(evidence.get("nameAndPriceEvidence"), str)
                    or not sale_evidence.get("branchText") or not sale_evidence.get("startDateText")):
                reasons.add("unattended_provenance_incomplete")
    return sorted(reasons)


def run(
    *,
    candidates_path: Path = CANDIDATES_PATH,
    policy_path: Path = POLICY_PATH,
    promotions_path: Path = PROMOTIONS_PATH,
    menu_path: Path = MENU_PATH,
    preview_path: Path = PREVIEW_PATH,
    diff_path: Path = DIFF_PATH,
    ocr_path: Path | None = None,
    auto_publish: bool = False,
    as_of: datetime | None = None,
    instagram_fetcher: Callable[[str], str] = detector.fetch_with_retries,
    image_fetcher: Callable[[str], bytes] = fetch_public_image_bytes,
    official_fetcher: Callable[[str], str] = update_menu.fetch,
    environment: dict[str, str] | None = None,
) -> dict[str, object]:
    candidates = read_json(candidates_path)
    policy = read_json(policy_path)
    promotions = read_json(promotions_path)
    menu = read_json(menu_path)
    ocr_document = read_json(ocr_path) if ocr_path else None
    as_of = as_of or datetime.now(detector.HONG_KONG_TZ).replace(microsecond=0)
    result = evaluate_candidates(
        candidates,
        promotions,
        menu,
        policy,
        as_of=as_of,
        ocr_document=ocr_document,
        instagram_fetcher=instagram_fetcher,
        image_fetcher=image_fetcher,
        official_fetcher=official_fetcher,
    )
    result["preview"]["mode"] = "auto-publish" if auto_publish else "dry-run"
    result["preview"]["dryRunOnly"] = not auto_publish
    result["diff"]["mode"] = "auto-publish" if auto_publish else "dry-run"
    write_json(preview_path, result["preview"])
    write_json(diff_path, result["diff"])
    if not auto_publish:
        return result
    gate_reasons = production_gate_reasons(policy, environment)
    result["preview"]["productionAutoPublishEnabled"] = not gate_reasons
    result["preview"]["productionGateReasons"] = gate_reasons
    write_json(preview_path, result["preview"])
    if gate_reasons:
        raise PermissionError("Production auto-publish is disabled: " + ", ".join(gate_reasons))
    if result["preview"]["summary"]["batchChangeLimitExceeded"]:
        raise PermissionError("Production auto-publish stopped by the batch change limit")
    if result["diff"]["wouldChangePromotions"]:
        update_menu.validate_promotion_data(result["nextPromotions"])
        write_json(promotions_path, result["nextPromotions"])
        result["diff"]["promotionsWritten"] = True
        write_json(diff_path, result["diff"])
    return result


def validate_preview(path: Path) -> None:
    preview = read_json(path)
    if preview.get("schemaVersion") != 1 or not isinstance(preview.get("decisions"), list):
        raise ValueError("Invalid auto-publish preview schema")
    if preview.get("mode") not in {"dry-run", "auto-publish"}:
        raise ValueError("Invalid preview mode")
    promotions = preview.get("eligiblePromotions")
    if not isinstance(promotions, list):
        raise ValueError("Preview eligiblePromotions must be a list")
    update_menu.validate_promotion_data({"schemaVersion": 1, "promotions": promotions})


def main() -> int:
    parser = argparse.ArgumentParser(description="Preview evidence-gated Instagram promotion additions")
    parser.add_argument("--candidates", type=Path, default=CANDIDATES_PATH, help="Candidate JSON; accepts the local Windows scanner output path")
    parser.add_argument("--policy", type=Path, default=POLICY_PATH)
    parser.add_argument("--promotions", type=Path, default=PROMOTIONS_PATH)
    parser.add_argument("--menu", type=Path, default=MENU_PATH)
    parser.add_argument("--preview", type=Path, default=PREVIEW_PATH)
    parser.add_argument("--diff", type=Path, default=DIFF_PATH)
    parser.add_argument("--ocr-evidence", type=Path, default=None, help="Optional complete-carousel OCR evidence sidecar")
    parser.add_argument("--as-of", type=date.fromisoformat, default=None, help="Evaluation date in YYYY-MM-DD for deterministic previews")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="Write preview only (default)")
    mode.add_argument("--auto-publish", action="store_true", help="Append verified promotions only when every production gate is explicitly enabled")
    parser.add_argument("--check", action="store_true", help="Validate policy, candidate, promotion, OCR and preview inputs without fetching")
    args = parser.parse_args()

    try:
        policy = read_json(args.policy)
        validate_policy(policy)
        candidates = read_json(args.candidates)
        validate_candidate_document(candidates)
        promotions = read_json(args.promotions)
        update_menu.validate_promotion_data(promotions)
        if args.ocr_evidence:
            validate_ocr_document(read_json(args.ocr_evidence))
        if args.check:
            if args.preview.exists():
                validate_preview(args.preview)
            print("Instagram auto-publish inputs validated")
            return 0
        as_of = datetime.combine(args.as_of, datetime.min.time(), tzinfo=detector.HONG_KONG_TZ) if args.as_of else None
        result = run(
            candidates_path=args.candidates,
            policy_path=args.policy,
            promotions_path=args.promotions,
            menu_path=args.menu,
            preview_path=args.preview,
            diff_path=args.diff,
            ocr_path=args.ocr_evidence,
            auto_publish=args.auto_publish,
            as_of=as_of,
        )
    except (OSError, ValueError, PermissionError) as exc:
        print(f"Instagram auto-publish stopped: {exc}", file=sys.stderr)
        return 1
    summary = result["preview"]["summary"]
    print(
        f"Instagram promotion {result['preview']['mode']}: "
        f"{summary['candidateItems']} candidates, {summary['eligibleItems']} eligible, "
        f"{summary['quarantinedItems']} quarantined; preview={args.preview}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
