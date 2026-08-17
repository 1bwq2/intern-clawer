import json
import re
import time
from urllib.parse import urlencode, urlparse

from framework import BaseSpider, CrawlResult
from framework.models import money_to_cents


# kate spade 独立站采集
#
# www.katespade.com 会根据访问者 IP 做地理重定向（当前网络环境 302 到
# www.katespade.cn）。两个域名是同一品牌的商城前端（Next.js），商品数据均由
# ec-api.katespade.cn 的 JSON API 提供。本爬虫以 seeds.json 中的首页为入口，
# 拉取站内导航生成类目种子，再通过列表/详情 API 产出 SPU/SKC/SKU 三层数据。

API_HOST = "https://ec-api.katespade.cn"
APP_CODE = "694f99b0ff5911ed8c1b2984ccd44350"  # 前端 JS 中公开的 appCode，请求头 x-ma-c
SHOP_CODE = "katespade"
DEFAULT_SITE_HOST = "www.katespade.cn"

PAGE_SIZE = 100
MAX_PAGES = 200
REQUEST_INTERVAL = 0.15


class CandidateSpider(BaseSpider):
    platform = "katespade_cn"

    # 站点 API 需要 x-ma-c 请求头，否则返回 "APPCODE 不能为空"
    default_headers = {
        **BaseSpider.default_headers,
        "x-ma-c": APP_CODE,
        "referer": "https://www.katespade.cn/",
    }

    def __init__(self, project_dir: str):
        super().__init__(project_dir)
        self.site_scheme = "https"
        self.site_host = DEFAULT_SITE_HOST

    # ------------------------------------------------------------------ #
    # 入口：seeds.json 只给首页；这里跟随首页重定向确定站点 host，并从
    # 导航 API 生成真实类目种子。
    # ------------------------------------------------------------------ #
    def iter_category_seeds(self, input_seeds):
        seeds = list(input_seeds or [])
        if seeds:
            entry_url = seeds[0].get("category_url") or "https://www.katespade.com/"
            try:
                resp = self.http.get(entry_url, headers=self.default_headers, timeout=self.timeout)
                if resp.status_code == 200:
                    parsed = urlparse(resp.url)
                    if parsed.hostname:
                        self.site_host = parsed.hostname
            except Exception:
                pass

        nav_resp = self._api_get("/api/v2/navigations")
        payload = json.loads(nav_resp.text)
        nodes = (payload.get("data") or []) if payload.get("statusCode") == "100010" else []

        category_seeds = []
        seen = set()
        for node in nodes:
            category_ids = str(node.get("categoryIds") or "").strip()
            nav_id = node.get("id")
            if not category_ids or not nav_id:
                continue
            if category_ids in seen:
                continue
            seen.add(category_ids)
            category_seeds.append(
                {
                    "category_id": str(nav_id),
                    "category_name": node.get("name") or "",
                    "category_url": f"{self.site_scheme}://{self.site_host}/shop/{nav_id}",
                    "category_ids": category_ids,
                }
            )

        if category_seeds:
            return category_seeds
        return seeds

    # ------------------------------------------------------------------ #
    # 列表层：类目页 HTML 只是 Next.js 空壳，商品由搜索 API 分页返回。
    # ------------------------------------------------------------------ #
    def parse_list(self, html_text, seed, final_url):
        category_ids = seed.get("category_ids") or seed.get("category_id") or ""
        product_seeds = []

        for page in range(1, MAX_PAGES + 1):
            resp = self._api_get(
                "/api/v2/item/search",
                {
                    "shopCode": SHOP_CODE,
                    "cf": category_ids,
                    "pageNo": page,
                    "pageSize": PAGE_SIZE,
                },
            )
            payload = json.loads(resp.text)
            if payload.get("statusCode") != "100010":
                raise RuntimeError(
                    f"search api error: {payload.get('msg')} {payload.get('statusCode')}"
                )
            data = payload.get("data") or {}
            items = data.get("items") or []
            for item in items:
                code = str(item.get("code") or "").strip()
                if not code:
                    continue
                product_seeds.append(
                    {
                        "product_id": code,
                        "product_url": f"{self.site_scheme}://{self.site_host}/products/{code}",
                        "product_name": item.get("title") or "",
                        "category_id": str(seed.get("category_id", "")),
                        "category_name": seed.get("category_name", ""),
                        "item_id": item.get("id"),
                        "item_code": code,
                        "item_style": item.get("style") or "",
                    }
                )

            total_pages = int(data.get("totalPages") or 0)
            if page >= total_pages:
                break
            time.sleep(REQUEST_INTERVAL)

        if not product_seeds:
            raise RuntimeError(f"no products found for category {category_ids}")
        return product_seeds

    # ------------------------------------------------------------------ #
    # 详情层：详情页 HTML 同样是空壳，数据来自 /api/v1/item 详情接口。
    # ------------------------------------------------------------------ #
    def parse_product(self, html_text, seed, final_url):
        code = (
            seed.get("item_code")
            or self._code_from_url(seed.get("product_url") or final_url)
        )
        if not code:
            raise ValueError("missing item code")

        resp = self._api_get(
            "/api/v1/item",
            {"shopCode": SHOP_CODE, "code": code, "groupByStyle": 1},
        )
        payload = json.loads(resp.text)
        if payload.get("statusCode") != "100010" or not payload.get("data"):
            raise RuntimeError(
                f"detail api error: {payload.get('msg')} {payload.get('statusCode')}"
            )
        item = payload["data"]
        time.sleep(REQUEST_INTERVAL)

        item_id = str(item.get("id") or seed.get("item_id") or code)
        title = item.get("title") or seed.get("product_name") or code
        product_url = f"{self.site_scheme}://{self.site_host}/products/{code}"
        images = self._item_images(item)
        main_image = images[0] if images else ""
        if not main_image:
            raise ValueError(f"no images for {code}")

        sale_price = self._cents(item.get("salePrice")) or self._sku_min_price(item)
        if not sale_price:
            raise ValueError(f"no price for {code}")
        list_price = self._cents(item.get("listPrice"))
        through_price = (
            list_price if list_price and list_price > sale_price else None
        )
        currency = "CNY"

        variations = item.get("variations") or []
        color_group = next(
            (v for v in variations if str(v.get("name") or "").lower() == "color"),
            None,
        )
        size_group = next(
            (v for v in variations if str(v.get("name") or "").lower() == "size"),
            None,
        )
        color_values = (color_group.get("values") or []) if color_group else []
        size_values = (size_group.get("values") or []) if size_group else []
        size_by_prop = {}
        for value in size_values:
            prop_id = self._prop_id_for_item(value, item_id)
            if prop_id:
                size_by_prop[prop_id] = str(value.get("displayValue") or "")

        skus = item.get("skus") or []
        own_color_value = self._own_color_value(color_values, item_id)
        own_color_prop_id = self._prop_id_for_item(own_color_value, item_id)

        if own_color_prop_id:
            own_skus = [
                s
                for s in skus
                if self._first_prop(s) == own_color_prop_id
            ]
            if not own_skus:
                own_skus = skus
        else:
            own_skus = skus

        color_name = ""
        if own_color_value is not None:
            color_name = str(own_color_value.get("displayValue") or "").strip()
        if not color_name:
            color_name = "default"

        description = self._description(item)
        spu_id = code
        skc_id = f"{code}_{own_color_prop_id or 'default'}"

        spu = [
            {
                "spu_id": spu_id,
                "spu_product_title": title,
                "spu_detail_page_url": product_url,
                "spu_main_image_url": main_image,
                "spu_pic_list": images,
                "spu_through_price": through_price,
                "spu_discounted_price": sale_price,
                "spu_currency_unit": currency,
                "spu_brand_info": "kate spade new york",
                "spu_detail_description": description,
            }
        ]

        skc = [
            {
                "spu_id": spu_id,
                "skc_id": skc_id,
                "skc_color": color_name,
                "skc_product_title": title,
                "skc_detail_page_url": product_url,
                "skc_main_image_url": main_image,
                "skc_pic_list": images,
                "skc_through_price": through_price,
                "skc_discounted_price": sale_price,
                "skc_currency_unit": currency,
                "skc_detail_description": description,
            }
        ]

        sku_records = []
        if own_skus:
            for sku in own_skus:
                props = self._prop_list(sku)
                size = size_by_prop.get(props[1], "") if len(props) >= 2 else ""
                if not size:
                    size = "no size"
                sku_price = self._cents(sku.get("salePrice")) or sale_price
                sku_list = self._cents(sku.get("listPrice"))
                sku_through = (
                    sku_list
                    if sku_list and sku_price and sku_list > sku_price
                    else through_price
                )
                sku_records.append(
                    {
                        "spu_id": spu_id,
                        "skc_id": skc_id,
                        "sku_id": str(sku.get("upc") or f"{skc_id}_{size}"),
                        "sku_size": size,
                        "sku_image_url": main_image,
                        "sku_through_price": sku_through,
                        "sku_discounted_price": sku_price,
                        "sku_currency_unit": currency,
                    }
                )
        else:
            sku_records.append(
                {
                    "spu_id": spu_id,
                    "skc_id": skc_id,
                    "sku_id": f"{skc_id}_no size",
                    "sku_size": "no size",
                    "sku_image_url": main_image,
                    "sku_through_price": through_price,
                    "sku_discounted_price": sale_price,
                    "sku_currency_unit": currency,
                }
            )

        return CrawlResult(spu=spu, skc=skc, sku=sku_records)

    # ---------------------------- helpers ---------------------------- #
    def _api_get(self, path, params=None):
        url = API_HOST + path
        if params:
            query = {
                key: value
                for key, value in params.items()
                if value not in (None, "")
            }
            url += "?" + urlencode(query)
        return self.http.get(
            url,
            headers={**self.default_headers, "accept": "application/json"},
            timeout=self.timeout,
        )

    @staticmethod
    def _code_from_url(url):
        match = re.search(r"/products/([^/?#]+)", url or "")
        return match.group(1) if match else ""

    @staticmethod
    def _item_images(item):
        urls = []
        for group in item.get("images") or []:
            for image in group.get("imgs") or []:
                url = str(image.get("img") or "").strip()
                if url.startswith("http"):
                    urls.append(url)
        seen = set()
        result = []
        for url in urls:
            if url not in seen:
                seen.add(url)
                result.append(url)
        return result

    @staticmethod
    def _own_color_value(color_values, item_id):
        for value in color_values:
            props = value.get("itemProps") or []
            if any(str(p.get("itemId")) == str(item_id) for p in props):
                return value
        if len(color_values) == 1:
            return color_values[0]
        return None

    @staticmethod
    def _prop_id_for_item(value, item_id):
        if value is None:
            return ""
        # 优先取与当前商品绑定的 itemPropId（同款多色时会返回整组色号）
        props = value.get("itemProps") or []
        for prop in props:
            if str(prop.get("itemId")) == str(item_id):
                prop_id = str(prop.get("itemPropId") or "").strip()
                if prop_id and prop_id != "None":
                    return prop_id
        prop_id = str(value.get("itemPropId") or "").strip()
        if prop_id and prop_id != "None":
            return prop_id
        for prop in props:
            prop_id = str(prop.get("itemPropId") or "").strip()
            if prop_id and prop_id != "None":
                return prop_id
        return ""

    @staticmethod
    def _prop_list(sku):
        raw = str(sku.get("properties") or "")
        try:
            values = json.loads(raw)
            return [str(v) for v in values]
        except Exception:
            return [str(v) for v in re.findall(r"\d+", raw)]

    @classmethod
    def _first_prop(cls, sku):
        props = cls._prop_list(sku)
        return props[0] if props else ""

    @staticmethod
    def _description(item):
        text = ""
        raw = item.get("description") or ""
        if raw:
            try:
                blocks = json.loads(raw)
                parts = []
                for block in blocks or []:
                    data = block.get("data") or {}
                    content = str(data.get("content") or "").strip()
                    if content:
                        parts.append(content)
                text = "\n".join(parts)
            except Exception:
                text = ""
        if not text:
            text = str(item.get("sketch") or "")
        return re.sub(r"/?\s*<br\s*/?>\s*|/br", "\n", text)

    @classmethod
    def _sku_min_price(cls, item):
        prices = [
            cls._cents(sku.get("salePrice"))
            for sku in item.get("skus") or []
            if cls._cents(sku.get("salePrice"))
        ]
        return min(prices) if prices else None

    @staticmethod
    def _cents(value):
        return money_to_cents(value)
