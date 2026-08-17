import json
import random
import re
import time

from framework import BaseSpider, CrawlResult
from framework.http import SimpleResponse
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

    def __init__(self, project_dir: str):
        super().__init__(project_dir)
        self._slug_masters = {}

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
        if "__family__" in url:
            slug = url.split("/products/")[1].split("/")[0]
            masters = sorted(self._slug_masters.get(slug) or set())
            if not masters:
                raise RuntimeError(f"no master registered for product family: {slug}")
            seed["slug"] = slug
            seed["product_id"] = masters[0]
            return self._fetch_family(slug, masters)
        seed["slug"] = seed.get("slug") or ""
        return self._fetch_url(url, seed.get("page_url") or "https://www.katespade.com/")

    def _fetch_family(self, slug, masters):
        """Merge detail JSON of all colorways (masters) of one product family."""
        merged = None
        first_url = ""
        for master in masters:
            api_url = f"https://www.katespade.com/api/products/{slug}/{master}.html"
            page_url = f"https://www.katespade.com/products/{slug}/{master}.html"
            resp = self._fetch_url(api_url, page_url)
            page_data = json.loads(resp.text).get("pageData") or {}
            if merged is None:
                merged = {
                    key: value
                    for key, value in page_data.items()
                    if key not in ("variationGroup", "variant", "colors")
                }
                merged["variationGroup"] = list(page_data.get("variationGroup") or [])
                merged["variant"] = list(page_data.get("variant") or [])
                merged["colors"] = list(page_data.get("colors") or [])
                first_url = api_url
            else:
                for group in page_data.get("variationGroup") or []:
                    if not any(item.get("id") == group.get("id") for item in merged["variationGroup"]):
                        merged["variationGroup"].append(group)
                for variant in page_data.get("variant") or []:
                    if not any(item.get("id") == variant.get("id") for item in merged["variant"]):
                        merged["variant"].append(variant)
                for color in page_data.get("colors") or []:
                    if not any(
                        item.get("id") == color.get("id") and item.get("text") == color.get("text")
                        for item in merged["colors"]
                    ):
                        merged["colors"].append(color)
        return SimpleResponse(
            status_code=200,
            url=first_url,
            text=json.dumps({"pageData": merged}, ensure_ascii=False),
            headers={"content-type": "application/json; charset=utf-8"},
        )

    def _fetch_url(self, url, referer):
        headers = dict(self.default_headers)
        headers["user-agent"] = random.choice(self.user_agents)
        # Akamai serves JSON for /api/ detail pages only with the product page as referer
        headers["referer"] = referer or "https://www.katespade.com/"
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
        """Group list rows by product family (slug); one detail seed per family."""
        try:
            data = json.loads(html_text)
            products = (data.get("pageData") or {}).get("products") or []
        except (ValueError, AttributeError):
            return self._parse_list_html(html_text)

        by_slug = {}
        for product in products:
            master_id = product.get("masterId")
            rel = (product.get("url") or "").split("?")[0]
            if not master_id or not rel.startswith("/products/"):
                continue
            slug = rel.split("/products/")[-1].split("/")[0]
            entry = by_slug.setdefault(slug, {"masters": set(), "name": ""})
            entry["masters"].add(master_id)
            entry["name"] = entry["name"] or (product.get("name") or master_id)
            self._slug_masters.setdefault(slug, set()).add(master_id)

        results = []
        for slug, entry in sorted(by_slug.items()):
            results.append(
                {
                    "product_id": slug,
                    "slug": slug,
                    # stable family-level key; real master URL resolved at fetch time
                    "product_url": f"https://www.katespade.com/api/products/{slug}/__family__.html",
                    "product_name": entry["name"],
                    "category_id": seed.get("category_id", ""),
                    "category_name": seed.get("category_name", ""),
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
        spu_id = str(seed.get("product_id") or page.get("masterId") or "")
        title = page.get("name") or seed.get("product_name") or spu_id
        canonical = (page.get("canonicals") or {}).get("default") or ""
        detail_url = canonical or seed.get("page_url") or self._detail_url(seed.get("product_url") or "", spu_id)
        long_desc = page.get("longDescription") or ""

        groups = page.get("variationGroup") or []
        variants = page.get("variant") or []
        colors = page.get("colors") or []
        selected = page.get("selectedVariantGroupData") or {}
        allowed = self._slug_masters.get(seed.get("slug") or "")
        if allowed:
            filtered_groups = [
                g for g in groups if g.get("masterId") in allowed
            ]
            filtered_variants = [
                v for v in variants
                if str(v.get("id") or "").split(" ")[0] in allowed
            ]
            if filtered_groups or filtered_variants:
                groups = filtered_groups
                variants = filtered_variants

        skc_records = self._build_skc(spu_id, title, detail_url, long_desc, groups, colors, selected, seed)
        sku_records = self._build_sku(spu_id, variants, selected, groups, skc_records)

        images = self._family_images(groups, page, seed)
        price = min((s["skc_discounted_price"] for s in skc_records if s["skc_discounted_price"]), default=None)
        through = max(
            (s["skc_through_price"] for s in skc_records if s["skc_through_price"]),
            default=None,
        )
        if price is None:
            price = self._to_cents((page.get("prices") or {}).get("currentPrice") or seed.get("list_price"))
        stock = "InStock" if any(s["skc_stock_status"] == "InStock" for s in skc_records) else "OutOfStock"

        spu = {
            "spu_id": spu_id,
            "spu_product_title": title,
            "spu_detail_page_url": detail_url,
            "spu_main_image_url": images[0] if images else "",
            "spu_pic_list": images,
            "spu_discounted_price": price,
            "spu_currency_unit": self._currency(groups, selected),
            "spu_brand_info": page.get("brand") or "Kate Spade",
            "spu_detail_description": long_desc or (skc_records[0]["skc_detail_description"] if skc_records else ""),
            "spu_through_price": through,
            "spu_stock_status": stock,
            "spu_stock_count": "",
            "spu_category": {
                "category_id": seed.get("category_id", ""),
                "category_name": seed.get("category_name", ""),
            },
        }
        return CrawlResult(spu=[spu], skc=skc_records, sku=sku_records)

    def _build_skc(self, spu_id, title, detail_url, long_desc, groups, colors, selected, seed):
        records = []
        for group in groups:
            gid = group.get("id") or f"{spu_id}_{group.get('masterId') or ''}"
            images = self._group_images(group.get("imageGroups"))
            color_name = self._group_color_name(group, colors)
            price, through, currency = self._group_price(group)
            if price is None:
                price = self._to_cents(
                    ((selected.get("pricingInfo") or [{}])[0].get("sales") or {}).get("value")
                )
                through = self._to_cents(
                    ((selected.get("pricingInfo") or [{}])[0].get("list") or {}).get("value")
                )
            if price is None:
                price = self._to_cents(seed.get("list_price"))
            records.append(
                {
                    "spu_id": spu_id,
                    "skc_id": gid,
                    "skc_color": color_name,
                    "skc_product_title": title,
                    "skc_detail_page_url": detail_url,
                    "skc_main_image_url": images[0] if images else "",
                    "skc_pic_list": images,
                    "skc_discounted_price": price,
                    "skc_currency_unit": currency or "USD",
                    "skc_through_price": through,
                    "skc_stock_status": self._stock_status(group),
                    "skc_stock_count": "",
                    "skc_detail_description": (
                        (group.get("customAttributes") or {}).get("c_longDescription2") or long_desc
                    ),
                }
            )
        if not records:
            for color in colors:
                color_id = color.get("id") or color.get("text")
                if not color_id:
                    continue
                images = [
                    item.get("src")
                    for item in (color.get("media") or {}).get("full") or []
                    if item.get("src")
                ]
                price = self._to_cents(
                    ((selected.get("pricingInfo") or [{}])[0].get("sales") or {}).get("value")
                )
                through = self._to_cents(
                    ((selected.get("pricingInfo") or [{}])[0].get("list") or {}).get("value")
                )
                if price is None:
                    price = self._to_cents(seed.get("list_price"))
                records.append(
                    {
                        "spu_id": spu_id,
                        "skc_id": f"{spu_id}_{color_id}",
                        "skc_color": color.get("text") or str(color_id),
                        "skc_product_title": title,
                        "skc_detail_page_url": detail_url,
                        "skc_main_image_url": images[0] if images else "",
                        "skc_pic_list": images,
                        "skc_discounted_price": price,
                        "skc_currency_unit": self._currency([], selected),
                        "skc_through_price": through,
                        "skc_stock_status": self._stock_status(selected),
                        "skc_stock_count": "",
                        "skc_detail_description": long_desc,
                    }
                )
        return records

    def _build_sku(self, spu_id, variants, selected, groups, skc_records):
        if not skc_records:
            return []
        fallback_skc = skc_records[0]["skc_id"]
        groups_by_master = {}
        for group in groups:
            if group.get("masterId"):
                groups_by_master[group["masterId"]] = group
        skc_by_id = {s["skc_id"]: s for s in skc_records}
        records = []

        def add_sku(sku_id, group, size, price, through, stock):
            skc_id = fallback_skc
            if group is not None:
                skc_id = group.get("id") or fallback_skc
            skc = skc_by_id.get(skc_id, skc_records[0])
            records.append(
                {
                    "spu_id": spu_id,
                    "skc_id": skc["skc_id"],
                    "sku_id": f"{spu_id}_{sku_id}",
                    "sku_size": size,
                    "sku_image_url": skc["skc_main_image_url"],
                    "sku_discounted_price": price if price is not None else skc["skc_discounted_price"],
                    "sku_currency_unit": skc["skc_currency_unit"],
                    "sku_product_title": skc["skc_product_title"],
                    "sku_through_price": through,
                    "sku_stock_status": stock,
                    "sku_stock_count": "",
                    "sku_attrs": [{"name": "size", "value": size}],
                }
            )

        for variant in variants:
            sku_id = variant.get("id")
            if not sku_id:
                continue
            master = str(sku_id).split(" ")[0]
            group = groups_by_master.get(master)
            price, through, _ = self._variant_price(variant)
            size = self._normalize_size(((variant.get("customAttributes") or {}).get("c_size")) or "")
            add_sku(sku_id, group, size, price, through, self._stock_status(variant))

        if not records:
            for assigned in selected.get("variantsAssigned") or []:
                master = str(assigned).split(" ")[0]
                group = groups_by_master.get(master)
                skc_id = group.get("id") if group is not None else fallback_skc
                skc = skc_by_id.get(skc_id, skc_records[0])
                add_sku(
                    assigned,
                    group,
                    "no size",
                    skc["skc_discounted_price"],
                    skc["skc_through_price"],
                    self._stock_status(group if group is not None else selected),
                )
        if not records:
            add_sku(
                f"{spu_id}-default",
                None,
                "no size",
                skc_records[0]["skc_discounted_price"],
                skc_records[0]["skc_through_price"],
                self._stock_status(selected),
            )
        return records

    def _family_images(self, groups, page, seed):
        images = []
        for group in groups:
            for src in self._group_images(group.get("imageGroups")):
                if src not in images:
                    images.append(src)
        if not images:
            images = self._group_images(page.get("imageGroups"))
        if not images:
            images = list(seed.get("media") or [])
        return images

    def _group_color_name(self, group, colors):
        for image_group in group.get("imageGroups") or []:
            for image in image_group.get("images") or []:
                if image.get("title"):
                    return image["title"]
        master = group.get("masterId")
        for color in colors:
            media = (color.get("media") or {}).get("full") or []
            if master and any(f"{master}_" in (item.get("src") or "") for item in media):
                return color.get("text") or str(color.get("id") or master)
        gid = str(group.get("id") or "")
        return gid.rsplit("-", 1)[-1] if "-" in gid else gid

    def _group_price(self, group):
        for info in group.get("pricingInfo") or []:
            sales = info.get("sales") or {}
            if sales.get("value") is not None:
                return (
                    self._to_cents(sales.get("value")),
                    self._to_cents((info.get("list") or {}).get("value")),
                    sales.get("currency") or "USD",
                )
        return None, None, "USD"

    def _variant_price(self, variant):
        for info in variant.get("pricingInfo") or []:
            sales = info.get("sales") or {}
            if sales.get("value") is not None:
                return (
                    self._to_cents(sales.get("value")),
                    self._to_cents((info.get("list") or {}).get("value")),
                    sales.get("currency") or "USD",
                )
        return None, None, "USD"

    def _currency(self, groups, selected):
        for group in groups:
            for info in group.get("pricingInfo") or []:
                if (info.get("sales") or {}).get("currency"):
                    return info["sales"]["currency"]
        for info in selected.get("pricingInfo") or []:
            if (info.get("sales") or {}).get("currency"):
                return info["sales"]["currency"]
        return "USD"

    def _detail_url(self, product_url, master_id):
        if "/products/" in product_url:
            slug = product_url.split("/products/")[-1].split("/")[0]
            return f"https://www.katespade.com/products/{slug}/{master_id}.html"
        return product_url

    @staticmethod
    def _group_images(image_groups):
        images = []
        for group in image_groups or []:
            if group.get("viewType") and group.get("viewType") != "Product":
                continue
            for image in group.get("images") or []:
                src = image.get("src")
                if src and src not in images:
                    images.append(src)
        return images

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
