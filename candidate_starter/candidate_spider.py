import json
import re
import time
from collections import defaultdict
from html import unescape
from urllib.parse import urljoin, urlparse
from xml.etree import ElementTree

from framework import BaseSpider, CrawlResult
from framework.models import money_to_cents


SITE_HOME = "https://www.katespade.com/"
PRODUCT_SITEMAP = "https://www.katespade.com/sitemap_0-product.xml"
REQUEST_RETRIES = 3
REQUEST_INTERVAL = 0.05
MAX_IMAGES_PER_RECORD = 16


class CandidateSpider(BaseSpider):
    platform = "katespade_us"

    default_headers = {
        **BaseSpider.default_headers,
        "accept-language": "en-US,en;q=0.9",
        "referer": SITE_HOME,
    }

    def fetch_seed(self, seed):
        last_response = None
        for attempt in range(REQUEST_RETRIES):
            last_response = super().fetch_seed(seed)
            if last_response.status_code == 200:
                return last_response
            time.sleep(0.5 * (attempt + 1))
        return last_response

    def iter_category_seeds(self, input_seeds):
        seeds = list(input_seeds or [])
        entry_url = seeds[0].get("category_url") if seeds else SITE_HOME
        parsed = urlparse(entry_url or SITE_HOME)
        site_root = f"{parsed.scheme or 'https'}://{parsed.netloc or 'www.katespade.com'}"
        if not site_root.endswith("katespade.com"):
            site_root = SITE_HOME.rstrip("/")

        sitemap_index_url = urljoin(site_root + "/", "sitemap_index.xml")
        sitemap_urls = []
        try:
            response = self.http.get(
                sitemap_index_url,
                headers={**self.default_headers, "accept": "application/xml,text/xml,*/*"},
                timeout=self.timeout,
                impersonate=self.impersonate,
            )
            if response.status_code == 200:
                sitemap_urls = [
                    item
                    for item in self._xml_locs(response.text)
                    if "product" in urlparse(item).path and item.endswith(".xml")
                ]
        except Exception:
            sitemap_urls = []

        if not sitemap_urls:
            sitemap_urls = [PRODUCT_SITEMAP]

        return [
            {
                "category_id": f"product-sitemap-{index + 1}",
                "category_name": "Product Sitemap",
                "category_url": sitemap_url,
            }
            for index, sitemap_url in enumerate(sitemap_urls)
        ]

    def parse_list(self, html_text, seed, final_url):
        product_seeds = []
        seen = set()

        for product_url in self._xml_locs(html_text):
            if "/products/" not in product_url or not product_url.endswith(".html"):
                continue
            product_url = product_url.split("?", 1)[0]
            path = urlparse(product_url).path
            if "/https//" in path or "/gift-certificate/" in path:
                continue
            product_id = self._product_code_from_url(product_url)
            if not product_id or product_url in seen:
                continue
            seen.add(product_url)
            product_seeds.append(
                {
                    "product_id": product_id,
                    "product_url": product_url,
                    "product_name": self._title_from_product_url(product_url),
                    "category_id": seed.get("category_id", ""),
                    "category_name": seed.get("category_name", ""),
                }
            )

        if not product_seeds:
            raise RuntimeError(f"no product URLs found in sitemap {final_url}")
        return product_seeds

    def parse_product(self, html_text, seed, final_url):
        schema = self._product_schema(html_text)
        if not schema:
            raise RuntimeError("missing product-schema JSON-LD")

        product_id = seed.get("product_id") or self._product_code_from_url(final_url)
        if not product_id:
            product_id = self._stable_id(schema.get("productGroupID") or schema.get("sku"))

        product_url = seed.get("product_url") or schema.get("url") or final_url
        title = schema.get("name") or seed.get("product_name") or product_id
        description = self._clean_text(schema.get("description") or self._meta_description(html_text))
        brand = self._brand_name(schema.get("brand")) or "Kate Spade"

        variants = schema.get("hasVariant") or []
        if isinstance(variants, dict):
            variants = [variants]
        if not variants:
            variants = [schema]

        variant_rows = [self._variant_row(product_id, variant) for variant in variants]
        variant_rows = [row for row in variant_rows if row["price"]]
        if not variant_rows:
            fallback_row = self._fallback_variant_row(product_id, schema, html_text, product_url)
            if fallback_row:
                variant_rows = [fallback_row]
        if not variant_rows:
            raise RuntimeError(f"no priced variants for {product_id}")

        currency = next((row["currency"] for row in variant_rows if row["currency"]), "USD")
        spu_images = self._dedupe(
            image
            for row in variant_rows
            for image in row["images"]
        )[:MAX_IMAGES_PER_RECORD]
        if not spu_images:
            og_image = self._meta_property(html_text, "og:image")
            if og_image:
                spu_images = [self._absolute_url(og_image)]
        if not spu_images:
            raise RuntimeError(f"no images for {product_id}")

        spu_price = min(row["price"] for row in variant_rows)
        spu_stock = self._aggregate_stock(row["stock_status"] for row in variant_rows)
        category_url = schema.get("category") or ""

        skc_groups = defaultdict(list)
        for row in variant_rows:
            skc_groups[row["skc_key"]].append(row)

        spu = [
            {
                "spu_id": product_id,
                "spu_product_title": title,
                "spu_detail_page_url": product_url,
                "spu_main_image_url": spu_images[0],
                "spu_pic_list": spu_images,
                "spu_through_price": None,
                "spu_discounted_price": spu_price,
                "spu_currency_unit": currency,
                "spu_brand_info": brand,
                "spu_detail_description": description,
                "spu_stock_status": spu_stock,
                "spu_category": category_url,
            }
        ]

        skc = []
        sku = []
        seen_sku_ids = set()
        for skc_key, rows in skc_groups.items():
            skc_id = f"{product_id}_{skc_key}"
            skc_images = self._dedupe(
                image
                for row in rows
                for image in row["images"]
            )[:MAX_IMAGES_PER_RECORD] or spu_images
            skc_price = min(row["price"] for row in rows)
            skc_stock = self._aggregate_stock(row["stock_status"] for row in rows)
            skc_title = rows[0]["name"] or title
            skc.append(
                {
                    "spu_id": product_id,
                    "skc_id": skc_id,
                    "skc_color": rows[0]["color"] or "default",
                    "skc_product_title": skc_title,
                    "skc_detail_page_url": rows[0]["url"] or product_url,
                    "skc_main_image_url": skc_images[0],
                    "skc_pic_list": skc_images,
                    "skc_through_price": None,
                    "skc_discounted_price": skc_price,
                    "skc_currency_unit": rows[0]["currency"] or currency,
                    "skc_stock_status": skc_stock,
                    "skc_detail_description": description,
                }
            )

            for row in rows:
                raw_sku_id = row["sku"] or f"{skc_id}_{row['size']}"
                sku_id = self._stable_id(f"{product_id}_{raw_sku_id}")
                if sku_id in seen_sku_ids:
                    continue
                seen_sku_ids.add(sku_id)
                sku.append(
                    {
                        "spu_id": product_id,
                        "skc_id": skc_id,
                        "sku_id": sku_id,
                        "sku_size": row["size"],
                        "sku_image_url": (row["images"] or skc_images)[0],
                        "sku_through_price": None,
                        "sku_discounted_price": row["price"],
                        "sku_currency_unit": row["currency"] or currency,
                        "sku_product_title": row["name"] or title,
                        "sku_stock_status": row["stock_status"],
                        "sku_attrs": [
                            {"name": "color", "value": row["color"] or "default"},
                        ],
                    }
                )

        time.sleep(REQUEST_INTERVAL)
        return CrawlResult(spu=spu, skc=skc, sku=sku)

    @staticmethod
    def _xml_locs(text):
        try:
            root = ElementTree.fromstring(text)
        except ElementTree.ParseError:
            return []
        return [
            (node.text or "").strip()
            for node in root.findall(".//{*}loc")
            if (node.text or "").strip()
        ]

    @staticmethod
    def _product_code_from_url(url):
        path = urlparse(url or "").path
        match = re.search(r"/([^/]+)\.html$", path)
        return match.group(1) if match else ""

    @staticmethod
    def _title_from_product_url(url):
        parts = [part for part in urlparse(url or "").path.split("/") if part]
        if len(parts) >= 2:
            return parts[-2].replace("-", " ").title()
        return ""

    @staticmethod
    def _product_schema(html_text):
        patterns = [
            r"<script\b(?=[^>]*\bid=[\"']product-schema[\"'])[^>]*>(.*?)</script>",
            r"<script\b(?=[^>]*\btype=[\"']application/ld\+json[\"'])[^>]*>(.*?)</script>",
        ]
        for pattern in patterns:
            for match in re.finditer(pattern, html_text, flags=re.IGNORECASE | re.DOTALL):
                raw = unescape(match.group(1)).strip()
                if not raw:
                    continue
                try:
                    payload = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                found = CandidateSpider._find_product_schema(payload)
                if found:
                    return found
        return {}

    @staticmethod
    def _find_product_schema(payload):
        if isinstance(payload, list):
            for item in payload:
                found = CandidateSpider._find_product_schema(item)
                if found:
                    return found
            return {}
        if not isinstance(payload, dict):
            return {}
        schema_type = payload.get("@type")
        if schema_type in ("ProductGroup", "Product") and (
            payload.get("hasVariant") or payload.get("offers") or payload.get("url")
        ):
            return payload
        for value in payload.values():
            found = CandidateSpider._find_product_schema(value)
            if found:
                return found
        return {}

    @classmethod
    def _variant_row(cls, product_id, variant):
        offer = cls._first_offer(variant.get("offers"))
        images = cls._images_from_variant(variant)
        raw_sku = str(
            variant.get("sku")
            or variant.get("productID")
            or variant.get("mpn")
            or variant.get("gtin14")
            or ""
        ).strip()
        tokens = cls._sku_tokens(raw_sku)
        style_code = tokens[0] if tokens else product_id
        color_code = tokens[1] if len(tokens) >= 2 else cls._stable_id(variant.get("color") or "default")
        skc_key = cls._stable_id(f"{style_code}_{color_code}")
        return {
            "sku": raw_sku or cls._stable_id(f"{product_id}_{color_code}"),
            "name": variant.get("name") or "",
            "color": str(variant.get("color") or "").strip(),
            "size": cls._sku_size(tokens),
            "skc_key": skc_key or "default",
            "url": offer.get("url") or variant.get("@id") or "",
            "images": images,
            "price": cls._price_to_cents(offer.get("price")),
            "currency": str(offer.get("priceCurrency") or "USD").upper(),
            "stock_status": cls._stock_status(offer.get("availability")),
        }

    @staticmethod
    def _first_offer(offers):
        if isinstance(offers, list):
            return next((item for item in offers if isinstance(item, dict)), {})
        return offers if isinstance(offers, dict) else {}

    @classmethod
    def _fallback_variant_row(cls, product_id, schema, html_text, product_url):
        decoded = (
            html_text.replace(r"\"", '"')
            .replace(r"\u003c", "<")
            .replace(r"\u003e", ">")
            .replace(r"\u0026", "&")
        )
        marker = f'"id":"{product_id}"'
        index = decoded.find(marker)
        if index < 0:
            index = decoded.lower().find(marker.lower())
        window = decoded[max(0, index - 20000): index + 80000] if index >= 0 else decoded

        price_match = re.search(
            r'"pricingInfo"\s*:\s*\[\s*\{\s*"sales"\s*:\s*\{'
            r'\s*"value"\s*:\s*([0-9.]+)\s*,\s*"currency"\s*:\s*"([A-Z]{3})"',
            window,
        )
        if not price_match:
            return None

        images = cls._dedupe(
            cls._absolute_url(match)
            for match in re.findall(r'"src"\s*:\s*"(https://katespade\.scene7\.com/is/image/[^"]+)"', window)
        )
        if not images:
            og_image = cls._meta_property(html_text, "og:image")
            if og_image:
                images = [cls._absolute_url(og_image)]
        if not images:
            return None

        color_match = re.search(r'"defaultColor"\s*:\s*\{[^{}]*"text"\s*:\s*"([^"]+)"', window)
        color = color_match.group(1) if color_match else "default"
        stock_status = "in_stock" if '"orderable":true' in window else "out_of_stock"
        return {
            "sku": product_id,
            "name": schema.get("name") or "",
            "color": color,
            "size": "no size",
            "skc_key": cls._stable_id(f"{product_id}_{color}"),
            "url": product_url,
            "images": images,
            "price": cls._price_to_cents(price_match.group(1)),
            "currency": price_match.group(2),
            "stock_status": stock_status,
        }

    @classmethod
    def _images_from_variant(cls, variant):
        raw_images = variant.get("image") or []
        if isinstance(raw_images, (str, dict)):
            raw_images = [raw_images]

        urls = []
        for item in raw_images:
            if isinstance(item, dict):
                url = item.get("url") or item.get("contentUrl")
            else:
                url = item
            url = cls._absolute_url(url)
            if url:
                urls.append(url)
        return cls._dedupe(urls)

    @staticmethod
    def _absolute_url(url):
        url = str(url or "").strip()
        if not url:
            return ""
        if url.startswith("//"):
            return "https:" + url
        return urljoin(SITE_HOME, url)

    @staticmethod
    def _sku_tokens(raw_sku):
        return [token for token in re.split(r"\s+", raw_sku.strip()) if token]

    @staticmethod
    def _sku_size(tokens):
        if len(tokens) >= 3:
            return " ".join(tokens[2:])
        return "no size"

    @staticmethod
    def _brand_name(brand):
        if isinstance(brand, dict):
            return str(brand.get("name") or "").strip()
        return str(brand or "").strip()

    @staticmethod
    def _clean_text(value):
        value = unescape(str(value or ""))
        if not value.strip():
            return ""
        value = re.sub(r"(?i)</li\s*>", "\n", value)
        value = re.sub(r"(?i)<br\s*/?>", "\n", value)
        value = re.sub(r"(?i)</p\s*>", "\n", value)
        value = re.sub(r"<[^>]+>", " ", value)
        value = re.sub(r"[ \t\r\f\v]+", " ", value)
        value = re.sub(r" *\n+ *", "\n", value)
        return re.sub(r"\n{3,}", "\n\n", value).strip()

    @staticmethod
    def _meta_description(html_text):
        return CandidateSpider._meta_content(html_text, "name", "description")

    @staticmethod
    def _meta_property(html_text, property_name):
        return CandidateSpider._meta_content(html_text, "property", property_name)

    @staticmethod
    def _meta_content(html_text, attr_name, attr_value):
        meta_pattern = re.compile(r"<meta\b[^>]*>", flags=re.IGNORECASE)
        attr_pattern = re.compile(r"([:\w-]+)\s*=\s*([\"'])(.*?)\2", flags=re.IGNORECASE | re.DOTALL)
        for meta_match in meta_pattern.finditer(html_text):
            attrs = {
                key.lower(): unescape(value)
                for key, _, value in attr_pattern.findall(meta_match.group(0))
            }
            if attrs.get(attr_name) == attr_value:
                return attrs.get("content", "")
        return ""

    @staticmethod
    def _stock_status(availability):
        text = str(availability or "").rsplit("/", 1)[-1].lower()
        if "instock" in text or text == "in_stock":
            return "in_stock"
        if "outofstock" in text or text == "out_of_stock":
            return "out_of_stock"
        if text:
            return text
        return ""

    @staticmethod
    def _aggregate_stock(statuses):
        values = [status for status in statuses if status]
        if any(status == "in_stock" for status in values):
            return "in_stock"
        if values and all(status == "out_of_stock" for status in values):
            return "out_of_stock"
        return values[0] if values else ""

    @staticmethod
    def _price_to_cents(value):
        return money_to_cents(value)

    @staticmethod
    def _stable_id(value):
        value = str(value or "").strip()
        value = re.sub(r"[^A-Za-z0-9._-]+", "_", value)
        return value.strip("_")

    @staticmethod
    def _dedupe(values):
        seen = set()
        result = []
        for value in values:
            if not value or value in seen:
                continue
            seen.add(value)
            result.append(value)
        return result
