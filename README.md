# WooCommerce Bulk Product Uploader

Bulk upload and update WooCommerce products using a CSV file and REST API.

---

## What this does

* Upload products from CSV to WooCommerce
* Update existing products automatically (via SKU, ID, or slug)
* Prevent duplicate products
* Handle large product catalogs efficiently
* Safe testing with dry-run mode (no changes made)

---

## Why use this

Managing products manually in WooCommerce is slow and error-prone.

This tool helps you:

* Save hours of manual work
* Upload hundreds or thousands of products quickly
* Avoid duplicates and data mistakes
* Automate product updates

---

## Features

* Create / Update / Create-or-Update modes
* Batch upload support (faster processing)
* Retry logic for failed API requests
* CSV → WooCommerce field mapping
* Supports categories, tags, images, attributes, and metadata
* Logging + result tracking

---

## Quick Start

### Install dependencies

```
pip install requests pyyaml tqdm
```

---

### Run the script

```
python woo_uploader.py \
  --url https://yourstore.com \
  --key ck_xxxxxxxxx \
  --secret cs_xxxxxxxxx \
  --csv products.csv
```

---

### Dry run (recommended first)

```
python woo_uploader.py --config config.yaml --dry-run
```

---

## Use Cases

* Bulk product upload for WooCommerce stores
* Migrating products from another platform
* Updating prices, stock, or descriptions in bulk
* Managing large catalogs efficiently

---

## Notes

* Works with WooCommerce REST API (v3)
* Requires API credentials (Consumer Key & Secret)
* Supports both small and large datasets

---