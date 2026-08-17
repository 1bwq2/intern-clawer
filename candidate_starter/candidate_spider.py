import json
import random
import re
import time

from framework import BaseSpider, CrawlResult
from framework.models import money_to_cents


class CandidateSpider(BaseSpider):
    platform = "katespade_us"

    default_headers = {
        **BaseSpider.default_headers,
        "referer": "https://www.katespade.com/",
        "accept": "application/json,text/html,*/*;q=0.8",
    }

    max_retries = 3
    min_delay = 1
    max_delay = 3

    user_agents = [
        (
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/131.0.0.0 Safari/537.36"
        ),
        (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/130.0.0.0 Safari/537.36"
        ),
        (
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
            "AppleWebKit/605.1.15 (KHTML, like Gecko) "
            "Version/17.4 Safari/605.1.15"
        ),
    ]

    def iter_category_seeds(self, input_seeds):
        """Expand each category API seed into page seeds using totalPages."""
        expanded = []
        for seed in input_seeds:
            if seed.get("fixture"):
                expanded.append(seed)
                continue
            try:
                resp = self.fetch_seed(seed)
                page_data = json.loads(resp.text).get("pageData") or {}
                total_pages = int(page_data.get("totalPages") or 1)
            except Exception:
                expanded.append(seed)
                continue
            base = (seed.get("category_url") or seed.get("list_url") or "").split("?")[0]
            for page_no in range(1, total_pages + 1):
                page_seed = dict(seed)
                page_seed["category_url"] = f"{base}?page={page_no}"
                expanded.append(page_seed)
        return expanded

    def fetch_seed(self, seed):
        """Random UA, delay and retry; keeps fixture support."""
        if seed.get("fixture"):
            return self.http.from_fixture(seed["fixture"], self.project_dir)
        url = seed.get("category_url") or seed.get("list_url") or seed.get("product_url")
        if not url:
            raise ValueError("seed must contain category_url, list_url, product_url, or fixture")
        headers = dict(self.default_headers)
        headers["user-agent"] = random.choice(self.user_agents)
        # Akamai serves JSON for /api/ detail pages only with the product page as referer
        headers["referer"] = seed.get("page_url") or "https://www.katespade.com/"
        last_error = None
        for attempt in range(self.max_retries):
            if attempt:
                time.sleep(random.uniform(self.min_delay, self.max_delay))
            try:
                resp = self.http.get(
                    url,
                    headers=headers,
                    timeout=self.timeout,
                    impersonate=self.impersonate,
                )
                if resp.status_code == 200:
                    return resp
                last_error = RuntimeError(f"unexpected status_code={resp.status_code}")
            except Exception as exc:
                last_error = exc
        raise last_error

    def parse_list(self, html_text, seed, final_url):
        try:
            data = json.loads(html_text)
            products = (data.get("pageData") or {}).get("products") or []
        except (ValueError, AttributeError):
            products = self._parse_list_html(html_text)

        results = []
        for product in products:
            master_id = product.get("masterId") or product.get("id")
            rel = (product.get("url") or "").split("?")[0]
            if not master_id or not rel:
                continue
            slug = rel.split("/products/")[-1].split("/")[0]
            html_url = f"https://www.katespade.com/products/{slug}/{master_id}.html"
            api_url = f"https://www.katespade.com/api/products/{slug}/{master_id}.html"
            default_variant = product.get("defaultVariant") or {}
            prices = default_variant.get("prices") or {}
            media = product.get("media") or {}
            colors = product.get("colors") or []
            media_urls = [item.get("src") for item in media.get("full") or [] if item.get("src")]
            results.append(
                {
                    "product_id": master_id,
                    "product_url": api_url,
                    "page_url": html_url,
                    "product_name": product.get("name") or master_id,
                    "category_id": seed.get("category_id", ""),
                    "category_name": seed.get("category_name", ""),
                    "list_price": prices.get("currentPrice"),
                    "media": media_urls,
                    "colors": [
                        {
                            "id": color.get("id"),
                            "text": color.get("text"),
                            "media": [
                                item.get("src")
                                for item in (color.get("media") or {}).get("full") or []
                                if item.get("src")
                            ],
                        }
                        for color in colors
                    ],
                }
            )
        return results

    def _parse_list_html(self, html_text):
        """Static HTML fallback when the JSON list API is unavailable."""
        results = []
        seen = set()
        for match in re.finditer(r'/products/([^/?#"]+)/([A-Za-z0-9-]+)\.html', html_text):
            rel = f"/products/{match.group(1)}/{match.group(2)}.html"
            if rel in seen:
                continue
            seen.add(rel)
            product_id = match.group(2)
            slug = match.group(1)
            results.append(
                {
                    "product_id": product_id,
                    "product_url": f"https://www.katespade.com/api/products/{slug}/{product_id}.html",
                    "page_url": "https://www.katespade.com" + rel,
                    "product_name": product_id,
                }
            )
        return results

    def parse_product(self, html_text, seed, final_url):
        data = json.loads(html_text)
        page = data.get("pageData") or {}
        group = page.get("selectedVariantGroupData") or {}

        master_id = page.get("masterId") or group.get("masterId") or seed.get("product_id")
        title = page.get("name") or seed.get("product_name") or str(master_id)
        canonical = (page.get("canonicals") or {}).get("default") or ""
        detail_url = canonical or seed.get("page_url") or self._detail_url(seed.get("product_url") or "", master_id)

        images = self._group_images(group.get("imageGroups"))
        if not images:
            images = list(seed.get("media") or [])

        price, through, currency = self._extract_price(group, page, seed)
        currency = currency or "USD"

        description = ((group.get("customAttributes") or {}).get("c_longDescription2")) or ""
        brand = page.get("brand") or group.get("brand") or "Kate Spade"
        stock = self._stock_status(group)

        color_specs = self._color_specs(group, seed)
        skc_records, color_to_skc = self._build_skc(
            master_id, title, detail_url, color_specs, group, page, images,
            price, through, currency, description, stock,
        )

        sku_records = self._build_sku(
            master_id, page, group, skc_records, color_to_skc,
            price, through, currency, title,
        )

        spu = {
            "spu_id": str(master_id),
            "spu_product_title": title,
            "spu_detail_page_url": detail_url,
            "spu_main_image_url": images[0] if images else "",
            "spu_pic_list": images,
            "spu_discounted_price": price,
            "spu_currency_unit": currency,
            "spu_brand_info": brand,
            "spu_detail_description": description,
            "spu_through_price": through,
            "spu_stock_status": stock,
            "spu_stock_count": "",
            "spu_category": {
                "category_id": seed.get("category_id", ""),
                "category_name": seed.get("category_name", ""),
            },
        }
        return CrawlResult(spu=[spu], skc=skc_records, sku=sku_records)

    def _detail_url(self, product_url, master_id):
        if "/products/" in product_url:
            slug = product_url.split("/products/")[-1].split("/")[0]
            return f"https://www.katespade.com/products/{slug}/{master_id}.html"
        return product_url

    @staticmethod
    def _group_images(image_groups):
        images = []
        for group in image_groups or []:
            if group.get("viewType") != "Product":
                continue
            for image in group.get("images") or []:
                src = image.get("src")
                if src and src not in images:
                    images.append(src)
        return images

    def _extract_price(self, group, page, seed):
        """Site prices are integer cents; fall back selected group -> variant -> list seed."""
        for info in group.get("pricingInfo") or []:
            sales = info.get("sales") or {}
            if sales.get("value") is not None:
                return (
                    self._to_cents(sales.get("value")),
                    self._to_cents((info.get("list") or {}).get("value")),
                    sales.get("currency") or "USD",
                )
        for variant in page.get("variant") or []:
            for info in variant.get("pricingInfo") or []:
                sales = info.get("sales") or {}
                if sales.get("value") is not None:
                    return (
                        self._to_cents(sales.get("value")),
                        self._to_cents((info.get("list") or {}).get("value")),
                        sales.get("currency") or "USD",
                    )
        if seed.get("list_price") is not None:
            return self._to_cents(seed.get("list_price")), None, "USD"
        return None, None, "USD"

    @staticmethod
    def _to_cents(value):
        if value is None or isinstance(value, bool):
            return None
        try:
            # site prices are dollars (e.g. 128 -> $128.00), convert to cents
            return int(round(float(value) * 100))
        except (TypeError, ValueError):
            return money_to_cents(value)

    @staticmethod
    def _stock_status(group):
        availability = (group.get("offers") or {}).get("availability") or ""
        if "outofstock" in availability.lower():
            return "OutOfStock"
        if "instock" in availability.lower():
            return "InStock"
        if group.get("orderable") is False:
            return "OutOfStock"
        return "InStock"

    def _color_specs(self, group, seed):
        values = []
        attributes = group.get("variationAttributes") or []
        if attributes:
            values = attributes[0].get("values") or []
        specs = []
        for value in values:
            color_id = value.get("value") or value.get("id")
            color_name = value.get("name") or value.get("text") or str(color_id)
            if not color_id:
                continue
            specs.append({"id": str(color_id), "name": str(color_name)})
        if not specs:
            for color in seed.get("colors") or []:
                color_id = color.get("id") or color.get("text")
                if not color_id:
                    continue
                specs.append({"id": str(color_id), "name": str(color.get("text") or color_id)})
        if not specs:
            specs.append({"id": "default", "name": "Default"})
        return specs

    def _build_skc(
        self, master_id, title, detail_url, color_specs, group, page, images,
        price, through, currency, description, stock,
    ):
        groups_by_color = {}
        for item in page.get("variationGroup") or []:
            groups_by_color.setdefault(str(item.get("id") or ""), item)
        records = []
        color_to_skc = {}
        for spec in color_specs:
            color_id = spec["id"]
            color_name = spec["name"]
            skc_id = f"{master_id}_{color_id}"
            color_images = []
            color_stock = stock
            matched = groups_by_color.get(f"{master_id}-{color_id}")
            if matched:
                color_images = self._group_images(matched.get("imageGroups"))
                color_stock = self._stock_status(matched)
                if not description:
                    description = (
                        ((matched.get("customAttributes") or {}).get("c_longDescription2")) or ""
                    )
            color_images = color_images or images
            records.append(
                {
                    "spu_id": str(master_id),
                    "skc_id": skc_id,
                    "skc_color": color_name,
                    "skc_product_title": title,
                    "skc_detail_page_url": detail_url,
                    "skc_main_image_url": color_images[0] if color_images else "",
                    "skc_pic_list": color_images,
                    "skc_discounted_price": price,
                    "skc_currency_unit": currency,
                    "skc_through_price": through,
                    "skc_stock_status": color_stock,
                    "skc_stock_count": "",
                    "skc_detail_description": description,
                }
            )
            color_to_skc[color_id] = skc_id
        return records, color_to_skc

    def _build_sku(
        self, master_id, page, group, skc_records, color_to_skc,
        price, through, currency, title,
    ):
        fallback_skc = skc_records[0]["skc_id"] if skc_records else ""
        records = []
        variants = page.get("variant") or []
        variants_by_id = {variant.get("id"): variant for variant in variants if variant.get("id")}
        assigned = group.get("variantsAssigned") or []
        if assigned:
            sku_ids = assigned
        else:
            group_colors = set(color_to_skc.keys())
            sku_ids = [
                variant.get("id")
                for variant in variants
                if str((variant.get("variationValues") or {}).get("color") or "") in group_colors
            ]
        for sku_id in sku_ids:
            variant = variants_by_id.get(sku_id) or {}
            if variant:
                values = variant.get("variationValues") or {}
                color_id = str(values.get("color") or "")
                skc_id = color_to_skc.get(color_id, fallback_skc)
                skc_image = next(
                    (r["skc_main_image_url"] for r in skc_records if r["skc_id"] == skc_id),
                    "",
                )
                size = self._normalize_size(
                    ((variant.get("customAttributes") or {}).get("c_size")) or ""
                )
                variant_price, variant_through, variant_currency = self._variant_price(
                    variant, price, through, currency
                )
                stock = self._stock_status(variant)
            else:
                skc_id = fallback_skc
                skc_image = skc_records[0]["skc_main_image_url"] if skc_records else ""
                size = "no size"
                variant_price, variant_through, variant_currency = price, through, currency
                stock = self._stock_status(group)
            records.append(
                {
                    "spu_id": str(master_id),
                    "skc_id": skc_id,
                    "sku_id": str(sku_id),
                    "sku_size": size,
                    "sku_image_url": skc_image,
                    "sku_discounted_price": variant_price,
                    "sku_currency_unit": variant_currency,
                    "sku_product_title": title,
                    "sku_through_price": variant_through,
                    "sku_stock_status": stock,
                    "sku_stock_count": "",
                    "sku_attrs": [
                        {"name": "size", "value": size},
                    ],
                }
            )
        if not records:
            records.append(
                {
                    "spu_id": str(master_id),
                    "skc_id": fallback_skc,
                    "sku_id": f"{master_id}-default",
                    "sku_size": "no size",
                    "sku_image_url": skc_records[0]["skc_main_image_url"] if skc_records else "",
                    "sku_discounted_price": price,
                    "sku_currency_unit": currency,
                    "sku_product_title": title,
                    "sku_through_price": through,
                    "sku_stock_status": self._stock_status(group),
                    "sku_stock_count": "",
                    "sku_attrs": [{"name": "size", "value": "no size"}],
                }
            )
        return records

    def _variant_price(self, variant, price, through, currency):
        for info in variant.get("pricingInfo") or []:
            sales = info.get("sales") or {}
            if sales.get("value") is not None:
                return (
                    self._to_cents(sales.get("value")),
                    self._to_cents((info.get("list") or {}).get("value")),
                    sales.get("currency") or "USD",
                )
        return price, through, currency

    @staticmethod
    def _normalize_size(size):
        if size is None:
            return "no size"
        size = str(size).strip()
        if size.lower() in ("u", "nd", "n/a", "na", "no size", ""):
            return "no size"
        return size

    @staticmethod
    def price_to_cents(value):
        return money_to_cents(value)
