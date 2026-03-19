#!/usr/bin/env python3
"""
WooCommerce REST API Product Uploader
Reads product data from a CSV and uploads/updates products via the WooCommerce REST API.

Usage:
    python woo_uploader.py --config config.yaml
    python woo_uploader.py --url https://mystore.com --key ck_xxx --secret cs_xxx --csv products.csv

Dependencies:
    pip install requests pyyaml tqdm
"""

import argparse
import csv
import json
import logging
import os
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional
from urllib.parse import urljoin
from dotenv import load_dotenv

import requests
from requests.auth import HTTPBasicAuth

try:
    import yaml
    HAS_YAML = True
except ImportError:
    HAS_YAML = False

try:
    from tqdm import tqdm
    HAS_TQDM = True
except ImportError:
    HAS_TQDM = False



# ─────────────────────────────────────────────
# DEFAULT CONFIGURATION
# ─────────────────────────────────────────────

DEFAULT_CONFIG = {
    # WooCommerce store settings
    "store_url": "",
    "consumer_key": "",
    "consumer_secret": "",

    # CSV settings
    "csv_file": "products.csv",
    "csv_delimiter": ",",
    "csv_encoding": "utf-8",
    "skip_header": True,

    # Upload behaviour
    "mode": "create_or_update",   # create | update | create_or_update
    "match_by": "sku",            # sku | id | slug
    "batch_size": 10,             # WooCommerce batch endpoint size (max 100)
    "use_batch_api": True,        # False = one request per product
    "dry_run": False,             # Parse & validate only, no API calls
    "pause_between_batches": 1.0, # Seconds between batch requests

    # Error handling
    "on_error": "skip",           # skip | abort
    "max_retries": 3,
    "retry_delay": 2.0,

    # Logging
    "log_level": "INFO",
    "log_file": "",               # Empty = stdout only
    "results_file": "upload_results.csv",

    # ── Field mapping ─────────────────────────────────────────────────────────
    # Map CSV column names → WooCommerce product fields.
    # Value can be:
    #   - a WC field name string  (e.g. "regular_price")
    #   - null / empty            (skip this column)
    #   - a mapping dict          (for nested structures like dimensions, meta_data)
    #
    # Special transforms are applied automatically:
    #   categories  → list of {id} or {name} objects
    #   tags        → list of {id} or {name} objects
    #   images      → list of {src} objects
    #   attributes  → see ATTRIBUTE COLUMNS section below
    # ─────────────────────────────────────────────────────────────────────────
    "field_map": {
        "id":               "id",
        "sku":              "sku",
        "name":             "name",
        "slug":             "slug",
        "type":             "type",           # simple | variable | grouped | external
        "status":           "status",         # publish | draft | pending | private
        "featured":         "featured",
        "catalog_visibility": "catalog_visibility",
        "description":      "description",
        "short_description":"short_description",
        "regular_price":    "regular_price",
        "sale_price":       "sale_price",
        "manage_stock":     "manage_stock",
        "stock_quantity":   "stock_quantity",
        "stock_status":     "stock_status",   # instock | outofstock | onbackorder
        "backorders":       "backorders",
        "weight":           "weight",
        "length":           "dimensions.length",
        "width":            "dimensions.width",
        "height":           "dimensions.height",
        "categories":       "categories",     # pipe-separated names: "Shoes|Sale"
        "tags":             "tags",           # pipe-separated names: "new|featured"
        "images":           "images",         # pipe-separated URLs
        "tax_status":       "tax_status",
        "tax_class":        "tax_class",
        "shipping_class":   "shipping_class",
        "external_url":     "external_url",
        "button_text":      "button_text",
        "upsell_ids":       "upsell_ids",
        "cross_sell_ids":   "cross_sell_ids",
        "parent_id":        "parent_id",
        "reviews_allowed":  "reviews_allowed",
        "purchase_note":    "purchase_note",
        "menu_order":       "menu_order",
        "virtual":          "virtual",
        "downloadable":     "downloadable",
    },

    # ── Attribute columns ─────────────────────────────────────────────────────
    # Columns whose names match "attr_<name>" are collected and turned into the
    # WooCommerce `attributes` list automatically.
    # Example CSV columns:  attr_Color, attr_Size
    # You can also set variation=true to mark them as used_for_variations.
    "attribute_column_prefix": "attr_",
    "attribute_visible": True,
    "attribute_variation": False,

    # ── Meta data columns ─────────────────────────────────────────────────────
    # Columns whose names match "meta_<key>" are collected into `meta_data`.
    # Example CSV columns:  meta__yoast_wpseo_title, meta_custom_field
    "meta_column_prefix": "meta_",

    # ── Category / tag resolution ─────────────────────────────────────────────
    # "name" → send {name: "..."} (WC creates if not found)
    # "id"   → send {id: N}
    "category_format": "name",
    "tag_format":      "name",
    "list_separator":  "|",         # separator used in categories/tags/images columns

    # ── Value transforms ──────────────────────────────────────────────────────
    # Map CSV truthy/falsy strings to Python booleans before sending.
    "bool_true_values":  ["1", "true", "yes", "y", "on"],
    "bool_false_values": ["0", "false", "no", "n", "off"],
    "bool_fields": [
        "featured", "manage_stock", "reviews_allowed", "virtual", "downloadable",
    ],

    # Strip these characters from price fields
    "price_strip_chars": "$€£¥,",
}


# ─────────────────────────────────────────────
# LOGGING SETUP
# ─────────────────────────────────────────────

def setup_logging(level: str, log_file: str) -> logging.Logger:
    logger = logging.getLogger("woo_uploader")
    logger.setLevel(getattr(logging, level.upper(), logging.INFO))
    fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s", "%H:%M:%S")
    ch = logging.StreamHandler(sys.stdout)
    ch.setFormatter(fmt)
    logger.addHandler(ch)
    if log_file:
        fh = logging.FileHandler(log_file, encoding="utf-8")
        fh.setFormatter(fmt)
        logger.addHandler(fh)
    return logger


# ─────────────────────────────────────────────
# CONFIG LOADER
# ─────────────────────────────────────────────

def load_config(path: str) -> dict:
    if not HAS_YAML:
        raise ImportError("pyyaml is required to use a config file: pip install pyyaml")
    with open(path, encoding="utf-8") as f:
        user_cfg = yaml.safe_load(f) or {}
    cfg = {**DEFAULT_CONFIG}
    # Deep-merge field_map
    if "field_map" in user_cfg:
        cfg["field_map"] = {**DEFAULT_CONFIG["field_map"], **user_cfg.pop("field_map")}
    cfg.update(user_cfg)
    return cfg


# ─────────────────────────────────────────────
# WOOCOMMERCE CLIENT
# ─────────────────────────────────────────────

class WooClient:
    def __init__(self, url: str, key: str, secret: str, max_retries: int = 3,
                 retry_delay: float = 2.0, logger: Optional[logging.Logger] = None):
        self.base = url.rstrip("/") + "/wp-json/wc/v3/"
        self.auth = HTTPBasicAuth(key, secret)
        self.max_retries = max_retries
        self.retry_delay = retry_delay
        self.log = logger or logging.getLogger("woo_uploader")
        self.session = requests.Session()
        self.session.auth = self.auth
        self.session.headers.update({"Content-Type": "application/json", "Accept": "application/json"})

    def _request(self, method: str, endpoint: str, **kwargs) -> dict:
        url = urljoin(self.base, endpoint)
        for attempt in range(1, self.max_retries + 1):
            try:
                resp = self.session.request(method, url, timeout=30, **kwargs)
                if resp.status_code == 429:
                    wait = float(resp.headers.get("Retry-After", self.retry_delay * attempt))
                    self.log.warning("Rate limited. Waiting %.1fs …", wait)
                    time.sleep(wait)
                    continue
                resp.raise_for_status()
                return resp.json()
            except requests.exceptions.HTTPError as exc:
                body = {}
                try:
                    body = exc.response.json()
                except Exception:
                    pass
                msg = body.get("message", str(exc))
                if attempt == self.max_retries:
                    raise RuntimeError(f"HTTP {exc.response.status_code}: {msg}") from exc
                self.log.warning("Attempt %d/%d failed: %s – retrying …", attempt, self.max_retries, msg)
                time.sleep(self.retry_delay * attempt)
            except requests.exceptions.RequestException as exc:
                if attempt == self.max_retries:
                    raise RuntimeError(str(exc)) from exc
                self.log.warning("Attempt %d/%d network error: %s – retrying …", attempt, self.max_retries, exc)
                time.sleep(self.retry_delay * attempt)
        raise RuntimeError("All retries exhausted")

    def get_product_by_sku(self, sku: str) -> Optional[dict]:
        results = self._request("GET", "products", params={"sku": sku, "per_page": 1})
        return results[0] if results else None

    def get_product_by_id(self, product_id: int) -> Optional[dict]:
        try:
            return self._request("GET", f"products/{product_id}")
        except RuntimeError:
            return None

    def get_product_by_slug(self, slug: str) -> Optional[dict]:
        results = self._request("GET", "products", params={"slug": slug, "per_page": 1})
        return results[0] if results else None

    def create_product(self, data: dict) -> dict:
        return self._request("POST", "products", json=data)

    def update_product(self, product_id: int, data: dict) -> dict:
        return self._request("PUT", f"products/{product_id}", json=data)

    def batch_products(self, create: list[dict], update: list[dict]) -> dict:
        payload = {}
        if create:
            payload["create"] = create
        if update:
            payload["update"] = update
        return self._request("POST", "products/batch", json=payload)


# ─────────────────────────────────────────────
# CSV READER
# ─────────────────────────────────────────────

def read_csv(path: str, delimiter: str = ",", encoding: str = "utf-8") -> list[dict]:
    with open(path, newline="", encoding=encoding) as f:
        reader = csv.DictReader(f, delimiter=delimiter)
        return [row for row in reader]


# ─────────────────────────────────────────────
# ROW → WooCommerce PAYLOAD TRANSFORMER
# ─────────────────────────────────────────────

def _set_nested(d: dict, dotkey: str, value: Any) -> None:
    """Set a value using dot-notation key, e.g. 'dimensions.length'."""
    parts = dotkey.split(".")
    for part in parts[:-1]:
        d = d.setdefault(part, {})
    d[parts[-1]] = value


def transform_row(row: dict, cfg: dict) -> dict:
    payload: dict = {}
    field_map: dict = cfg["field_map"]
    bool_fields: list = cfg["bool_fields"]
    bool_true: list = cfg["bool_true_values"]
    bool_false: list = cfg["bool_false_values"]
    sep: str = cfg["list_separator"]
    price_strip: str = cfg["price_strip_chars"]
    attr_prefix: str = cfg["attribute_column_prefix"]
    meta_prefix: str = cfg["meta_column_prefix"]

    attributes: dict[str, dict] = {}
    meta_data: list[dict] = []

    for col, raw_value in row.items():
        value = raw_value.strip() if isinstance(raw_value, str) else raw_value

        # ── Attribute columns ──────────────────────────────────────────────
        if col.startswith(attr_prefix) and value:
            attr_name = col[len(attr_prefix):]
            attributes[attr_name] = {
                "name": attr_name,
                "options": [v.strip() for v in value.split(sep) if v.strip()],
                "visible": cfg["attribute_visible"],
                "variation": cfg["attribute_variation"],
            }
            continue

        # ── Meta data columns ──────────────────────────────────────────────
        if col.startswith(meta_prefix) and value:
            meta_key = col[len(meta_prefix):]
            meta_data.append({"key": meta_key, "value": value})
            continue

        # ── Field map ──────────────────────────────────────────────────────
        wc_field = field_map.get(col)
        if not wc_field or not value:
            continue

        # ── Type coercions ─────────────────────────────────────────────────

        # Booleans
        if wc_field in bool_fields or col in bool_fields:
            if value.lower() in bool_true:
                value = True
            elif value.lower() in bool_false:
                value = False

        # Integers
        elif wc_field in ("id", "parent_id", "menu_order", "stock_quantity"):
            try:
                value = int(value)
            except ValueError:
                pass

        # Prices
        elif wc_field in ("regular_price", "sale_price"):
            for ch in price_strip:
                value = value.replace(ch, "")
            value = value.strip()

        # Pipe-separated ID lists
        elif wc_field in ("upsell_ids", "cross_sell_ids"):
            try:
                value = [int(v.strip()) for v in value.split(sep) if v.strip()]
            except ValueError:
                value = []

        # Categories
        elif wc_field == "categories":
            fmt = cfg["category_format"]
            items = [v.strip() for v in value.split(sep) if v.strip()]
            if fmt == "id":
                value = [{"id": int(i)} for i in items if i.isdigit()]
            else:
                value = [{"name": n} for n in items]

        # Tags
        elif wc_field == "tags":
            fmt = cfg["tag_format"]
            items = [v.strip() for v in value.split(sep) if v.strip()]
            if fmt == "id":
                value = [{"id": int(i)} for i in items if i.isdigit()]
            else:
                value = [{"name": n} for n in items]

        # Images
        elif wc_field == "images":
            value = [{"src": src.strip()} for src in value.split(sep) if src.strip()]

        # Nested fields (e.g. dimensions.length)
        if "." in wc_field:
            _set_nested(payload, wc_field, value)
        else:
            payload[wc_field] = value

    if attributes:
        payload["attributes"] = list(attributes.values())
    if meta_data:
        payload["meta_data"] = meta_data

    return payload


# ─────────────────────────────────────────────
# RESULTS WRITER
# ─────────────────────────────────────────────

def write_results(path: str, results: list[dict]) -> None:
    if not results:
        return
    keys = list(results[0].keys())
    with open(path, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=keys)
        writer.writeheader()
        writer.writerows(results)





# ─────────────────────────────────────────────
# CORE UPLOAD LOGIC
# ─────────────────────────────────────────────

def find_existing(client: WooClient, payload: dict, match_by: str) -> Optional[int]:
    """Return the WC product ID if the product already exists, else None."""
    if match_by == "sku" and payload.get("sku"):
        existing = client.get_product_by_sku(payload["sku"])
        return existing["id"] if existing else None
    elif match_by == "id" and payload.get("id"):
        existing = client.get_product_by_id(int(payload["id"]))
        return existing["id"] if existing else None
    elif match_by == "slug" and payload.get("slug"):
        existing = client.get_product_by_slug(payload["slug"])
        return existing["id"] if existing else None
    return None


def upload_products(client: WooClient, payloads: list[dict], cfg: dict,
                    log: logging.Logger) -> list[dict]:
    mode: str      = cfg["mode"]
    match_by: str  = cfg["match_by"]
    dry_run: bool  = cfg["dry_run"]
    use_batch: bool = cfg["use_batch_api"]
    batch_size: int = cfg["batch_size"]
    on_error: str  = cfg["on_error"]
    pause: float   = cfg["pause_between_batches"]

    results: list[dict] = []

    if dry_run:
        log.info("DRY RUN – no API calls will be made.")
        for i, p in enumerate(payloads, 1):
            sku = p.get("sku", "—")
            log.info("[%d/%d] Would process: sku=%s", i, len(payloads), sku)
            results.append({"row": i, "sku": sku, "action": "dry_run", "status": "ok", "wc_id": ""})
        return results

    if use_batch:
        return _upload_batch(client, payloads, cfg, log, results, mode, match_by,
                             batch_size, on_error, pause)
    else:
        return _upload_one_by_one(client, payloads, cfg, log, results, mode, match_by, on_error)


def _upload_one_by_one(client, payloads, cfg, log, results, mode, match_by, on_error):
    iterator = tqdm(enumerate(payloads, 1), total=len(payloads), desc="Uploading") \
               if HAS_TQDM else enumerate(payloads, 1)

    for i, payload in iterator:
        sku = payload.get("sku", f"row-{i}")
        try:
            existing_id = None
            if mode in ("update", "create_or_update"):
                existing_id = find_existing(client, payload, match_by)

            if mode == "update" and existing_id is None:
                log.warning("Row %d sku=%s: product not found, skipping (mode=update).", i, sku)
                results.append({"row": i, "sku": sku, "action": "skip", "status": "not_found", "wc_id": ""})
                continue

            if existing_id:
                data = {k: v for k, v in payload.items() if k not in ("id",)}
                resp = client.update_product(existing_id, data)
                action = "updated"
            else:
                resp = client.create_product(payload)
                action = "created"

            wc_id = resp.get("id", "?")
            log.info(f"[{i}/{len(payloads)}] {action}: sku={sku}  wc_id={wc_id}")
            results.append({"row": i, "sku": sku, "action": action, "status": "ok", "wc_id": wc_id})

        except Exception as exc:
            log.error(f"[{i}/{len(payloads)}] ERROR sku={sku}: {exc}")
            results.append({"row": i, "sku": sku, "action": "error", "status": str(exc), "wc_id": ""})
            if on_error == "abort":
                log.critical("Aborting due to error (on_error=abort).")
                break

    return results


def _upload_batch(client, payloads, cfg, log, results, mode, match_by,
                  batch_size, on_error, pause):
    to_create: list[dict] = []
    to_update: list[dict] = []  # list of (wc_id, payload) tuples
    row_map: dict         = {}  # payload index → row number

    log.info("Resolving existing products for %d rows …", len(payloads))
    for i, payload in enumerate(payloads, 1):
        sku = payload.get("sku", f"row-{i}")
        row_map[id(payload)] = (i, sku)
        try:
            existing_id = None
            if mode in ("update", "create_or_update"):
                existing_id = find_existing(client, payload, match_by)

            if mode == "update" and existing_id is None:
                log.warning("Row %d sku=%s: not found, skipping.", i, sku)
                results.append({"row": i, "sku": sku, "action": "skip", "status": "not_found", "wc_id": ""})
                continue

            if existing_id:
                data = {**payload, "id": existing_id}
                to_update.append(data)
            else:
                to_create.append(payload)

        except Exception as exc:
            log.error(f"Row {i} sku={sku}: lookup error: {exc}")
            results.append({"row": i, "sku": sku, "action": "error", "status": str(exc), "wc_id": ""})
            if on_error == "abort":
                log.critical("Aborting.")
                return results

    def chunks(lst, n):
        for i in range(0, len(lst), n):
            yield lst[i:i + n]

    for chunk in chunks(to_create, batch_size):
        try:
            resp = client.batch_products(create=chunk, update=[])
            for product in resp.get("create", []):
                if product.get("error"):
                    err = product["error"].get("message", "unknown")
                    log.error(f"Batch create error for sku={product.get('sku')}: {err}")
                    results.append({"row": "?", "sku": product.get("sku"), "action": "error",
                                    "status": err, "wc_id": ""})
                else:
                    wc_id = product.get("id")
                    sku   = product.get("sku", "?")
                    log.info(f"  created sku={sku}  wc_id={wc_id}")
                    results.append({"row": "?", "sku": sku, "action": "created", "status": "ok", "wc_id": wc_id})
        except Exception as exc:
            log.error(f"Batch create failed: {exc}")
            if on_error == "abort":
                return results
        time.sleep(pause)

    for chunk in chunks(to_update, batch_size):
        try:
            resp = client.batch_products(create=[], update=chunk)
            for product in resp.get("update", []):
                if product.get("error"):
                    err = product["error"].get("message", "unknown")
                    log.error(f"Batch update error for id={product.get('id')}: {err}")
                    results.append({"row": "?", "sku": product.get("sku"), "action": "error",
                                    "status": err, "wc_id": ""})
                else:
                    wc_id = product.get("id")
                    sku   = product.get("sku", "?")
                    log.info(f"  updated sku={sku}  wc_id={wc_id}")
                    results.append({"row": "?", "sku": sku, "action": "updated", "status": "ok", "wc_id": wc_id})
        except Exception as exc:
            log.error(f"Batch update failed: {exc}")
            if on_error == "abort":
                return results
        time.sleep(pause)

    return results


# ─────────────────────────────────────────────
# ARGUMENT PARSER
# ─────────────────────────────────────────────

def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="Upload WooCommerce products from CSV via REST API.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  # Using a config file (recommended):
  python woo_uploader.py --config config.yaml

  # Quick one-liner:
  python woo_uploader.py \\
      --url https://mystore.com \\
      --key ck_abc123 \\
      --secret cs_xyz789 \\
      --csv products.csv \\
      --mode create_or_update

  # Dry run to validate CSV without touching the store:
  python woo_uploader.py --config config.yaml --dry-run

  # Dump a starter config.yaml:
  python woo_uploader.py --dump-config
""",
    )
    p.add_argument("--config", metavar="FILE",
                   help="Path to YAML config file (overridden by CLI flags)")
    p.add_argument("--url",    help="WooCommerce store URL")
    p.add_argument("--key",    help="Consumer key (ck_...)")
    p.add_argument("--secret", help="Consumer secret (cs_...)")
    p.add_argument("--csv",    metavar="FILE", help="Path to CSV file")
    p.add_argument("--mode",   choices=["create", "update", "create_or_update"],
                   help="Upload mode")
    p.add_argument("--match-by", choices=["sku", "id", "slug"],
                   help="How to match existing products")
    p.add_argument("--batch-size", type=int, help="Batch API size (1-100)")
    p.add_argument("--no-batch", action="store_true",
                   help="Disable batch API (one request per product)")
    p.add_argument("--dry-run", action="store_true",
                   help="Parse CSV and show what would be sent, no API calls")
    p.add_argument("--on-error", choices=["skip", "abort"], help="Error handling")
    p.add_argument("--log-level", choices=["DEBUG", "INFO", "WARNING", "ERROR"],
                   help="Logging verbosity")
    p.add_argument("--results", metavar="FILE", help="Path to write results CSV")
    p.add_argument("--dump-config", action="store_true",
                   help="Print a starter config.yaml and exit")
    return p


def dump_config() -> None:
    if not HAS_YAML:
        print(json.dumps(DEFAULT_CONFIG, indent=2))
    else:
        print(yaml.dump(DEFAULT_CONFIG, default_flow_style=False, sort_keys=False))


# ─────────────────────────────────────────────
# MAIN
# ─────────────────────────────────────────────

def main() -> None:
    parser = build_parser()
    args   = parser.parse_args()

    if args.dump_config:
        dump_config()
        return

    # Build config (YAML base → CLI overrides)
    if args.config:
        if not HAS_YAML:
            print("ERROR: pyyaml is needed for --config. Install: pip install pyyaml")
            sys.exit(1)
        cfg = load_config(args.config)
    else:
        cfg = {**DEFAULT_CONFIG}

    # CLI overrides
    if args.url:        cfg["store_url"]      = cfg["store_"] or os.getenv("STOREURL", "")
    if args.key:        cfg["consumer_key"]   = cfg["consumer_key"] or os.getenv("KEY", "")
    if args.secret:     cfg["consumer_secret"] = cfg["consumer_secret"] or os.getenv("SECRET", "")
    if args.csv:        cfg["csv_file"]       = args.csv
    if args.mode:       cfg["mode"]           = args.mode
    if args.match_by:   cfg["match_by"]       = args.match_by
    if args.batch_size: cfg["batch_size"]     = args.batch_size
    if args.no_batch:   cfg["use_batch_api"]  = False
    if args.dry_run:    cfg["dry_run"]        = True
    if args.on_error:   cfg["on_error"]       = args.on_error
    if args.log_level:  cfg["log_level"]      = args.log_level
    if args.results:    cfg["results_file"]   = args.results

    log = setup_logging(cfg["log_level"], cfg.get("log_file", ""))

    # Validate required fields
    missing = []
    if not cfg["store_url"]:    missing.append("store_url / --url")
    if not cfg["consumer_key"]: missing.append("consumer_key / --key")
    if not cfg["consumer_secret"]: missing.append("consumer_secret / --secret")
    if not cfg["csv_file"]:     missing.append("csv_file / --csv")
    if missing:
        log.error("Missing required settings: %s", ", ".join(missing))
        parser.print_help()
        sys.exit(1)

    if not Path(cfg["csv_file"]).exists():
        log.error("CSV file not found: %s", cfg["csv_file"])
        sys.exit(1)

    # Read CSV
    log.info("Reading CSV: %s", cfg["csv_file"])
    rows = read_csv(cfg["csv_file"], cfg["csv_delimiter"], cfg["csv_encoding"])
    log.info("Loaded %d rows.", len(rows))

    # Transform
    payloads = []
    for i, row in enumerate(rows, 1):
        try:
            p = transform_row(row, cfg)
            if p:
                payloads.append(p)
            else:
                log.warning("Row %d produced empty payload – skipped.", i)
        except Exception as exc:
            log.error("Row %d transform error: %s", i, exc)
            if cfg["on_error"] == "abort":
                sys.exit(1)

    log.info("Transformed %d/%d rows into payloads.", len(payloads), len(rows))

    if not payloads:
        log.warning("Nothing to upload.")
        return

    if cfg["dry_run"]:
        log.info("=== DRY RUN – first payload preview ===")
        log.info(json.dumps(payloads[0], indent=2, default=str))

    # Upload
    client = WooClient(
        cfg["store_url"], cfg["consumer_key"], cfg["consumer_secret"],
        max_retries=cfg["max_retries"], retry_delay=cfg["retry_delay"], logger=log,
    )
    results = upload_products(client, payloads, cfg, log)

    # Summary
    ok      = sum(1 for r in results if r["status"] == "ok")
    errors  = sum(1 for r in results if r["action"] == "error")
    skipped = sum(1 for r in results if r["action"] == "skip")
    log.info("─" * 50)
    log.info(f"Done.  Created/updated: {ok}  Errors: {errors}  Skipped: {skipped}")

    # Write results CSV
    if cfg.get("results_file"):
        write_results(cfg["results_file"], results)
        log.info("Results written to: %s", cfg["results_file"])


if __name__ == "__main__":
    main()