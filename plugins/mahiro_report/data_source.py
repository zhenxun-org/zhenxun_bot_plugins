import asyncio
import hashlib
import xml.etree.ElementTree as ET
from datetime import datetime
from pathlib import Path
from typing import ClassVar

from zhdate import ZhDate
from zhenxun import ui
from zhenxun.configs.config import Config
from zhenxun.services.log import logger
from zhenxun.utils.http_utils import AsyncHttpx

from .config import REPORT_PATH, Anime, Hitokoto, SixData
from .date import get_festivals_dates


class Report:
    hitokoto_url = "https://v1.hitokoto.cn/?c=a"
    alapi_url = "https://v3.alapi.cn/api/zaobao"
    six_urls: ClassVar[tuple[str, ...]] = (
        "https://60s.viki.moe/v2/60s",
        "https://60s.b23.run/v2/60s",
    )  # 主域名限流时自动回退公共实例: https://docs.60s-api.viki.moe/7306811m0
    six_url = six_urls[0]
    bili_url = "https://s.search.bilibili.com/main/hotword"
    it_url = "https://www.ithome.com/rss/"
    anime_url = "https://api.bgm.tv/calendar"
    cover_path = REPORT_PATH / "covers"

    week = {  # noqa: RUF012
        0: "一",
        1: "二",
        2: "三",
        3: "四",
        4: "五",
        5: "六",
        6: "日",
    }
    _lock = asyncio.Lock()

    @classmethod
    def _get_cover_cache_file(cls, url: str) -> Path:
        suffix = Path(url.split("?", 1)[0]).suffix.lower()
        if suffix not in {".jpg", ".jpeg", ".png", ".webp", ".gif"}:
            suffix = ".jpg"
        digest = hashlib.sha1(url.encode("utf-8")).hexdigest()
        return cls.cover_path / f"{digest}{suffix}"

    @classmethod
    async def _cache_anime_cover(cls, title: str, url: str) -> str:
        if not url:
            return ""
        local_file = cls._get_cover_cache_file(url)
        if local_file.exists() and local_file.stat().st_size > 0:
            return local_file.resolve().as_uri()
        try:
            cls.cover_path.mkdir(parents=True, exist_ok=True)
            image_bytes = await AsyncHttpx.get_content(
                url,
                headers={
                    "Referer": "https://bgm.tv/",
                    "User-Agent": "Mozilla/5.0",
                },
                timeout=20,
            )
            if not image_bytes:
                return ""
            local_file.write_bytes(image_bytes)
            return local_file.resolve().as_uri()
        except Exception as e:
            logger.warning(f"缓存新番封面失败: {title} -> {url}: {e}")
            return ""

    @classmethod
    async def get_report_image(cls) -> Path:
        """获取数据"""
        now = datetime.now()
        file = REPORT_PATH / f"{now.date()}.png"
        if file.exists():
            return file

        async with cls._lock:
            # 双检，避免并发下重复生成
            if file.exists():
                return file

            for old_file in REPORT_PATH.glob("*.png"):
                if old_file.is_file():
                    old_file.unlink()

            zhdata = ZhDate.from_datetime(now)
            hitokoto, bili, six, it, anime = await asyncio.gather(
                *[
                    cls.get_hitokoto(),
                    cls.get_bili(),
                    cls.get_six(),
                    cls.get_it(),
                    cls.get_anime(),
                ]
            )
            full_show = Config.get_config("mahiro_report", "FULL_SHOW")
            if full_show is None:
                # 兼容历史小写配置键
                full_show = Config.get_config("mahiro_report", "full_show")

            data = {
                "data_festival": get_festivals_dates(),
                "data_hitokoto": hitokoto,
                "data_bili": bili,
                "data_six": six,
                "data_anime": anime,
                "data_it": it,
                "week": cls.week[now.weekday()],
                "date": now.date(),
                "zh_date": zhdata.chinese().split()[0][5:],
                "full_show": bool(full_show),
            }
            template_path = Path(__file__).parent / "mahiro_report" / "main.html"
            component = ui.template(template_path, data=data)
            image_bytes = await ui.render(
                component, viewport={"width": 578, "height": 1885}, wait=2
            )
            temp_file = REPORT_PATH / f".{now.date()}.png.tmp"
            temp_file.write_bytes(image_bytes)
            temp_file.replace(file)
            return file

    @classmethod
    async def get_hitokoto(cls) -> str:
        """获取今日一言"""
        try:
            res = await AsyncHttpx.get(cls.hitokoto_url)
            data = Hitokoto(**res.json())
            return data.hitokoto
        except Exception as e:
            logger.error(f"获取今日一言失败: {e}")
            return "获取今日一言失败 QAQ"

    @classmethod
    async def get_bili(cls) -> list[str]:
        """获取B站热点"""
        try:
            res = await AsyncHttpx.get(cls.bili_url)
            data = res.json()
            return [item["keyword"] for item in data["list"]]
        except Exception as e:
            logger.error(f"获取B站热点失败: {e}")
            return ["获取B站热点失败 QAQ"]

    @classmethod
    async def get_alapi_data(cls) -> list[str]:
        """获取alapi数据"""
        token = Config.get_config("alapi", "ALAPI_TOKEN")  # 从配置中获取alapi
        payload = {"token": token, "format": "json"}
        headers = {"Content-Type": "application/x-www-form-urlencoded"}
        try:
            res = await AsyncHttpx.post(cls.alapi_url, data=payload, headers=headers)
            if res.status_code != 200:
                return ["Error: Unable to fetch data"]
            data = res.json()
            news_items = data.get("data", {}).get("news", [])
            return news_items[:11] if len(news_items) > 11 else news_items
        except Exception as e:
            logger.error(f"获取alapi数据失败: {e}")
            return ["获取alapi数据失败 QAQ"]

    @classmethod
    async def get_six(cls) -> list[str]:
        """获取60S读世界"""
        if Config.get_config("alapi", "ALAPI_TOKEN"):
            return await cls.get_alapi_data()
        last_err: Exception | None = None
        for url in cls.six_urls:
            try:
                res = await AsyncHttpx.get(url, timeout=15)
                if res.status_code != 200:
                    raise RuntimeError(f"状态码异常: {res.status_code}")
                data = SixData(**res.json())
                if not data.data.news:
                    raise ValueError("返回新闻列表为空")
                return (
                    data.data.news[:11] if len(data.data.news) > 11 else data.data.news
                )
            except Exception as e:
                last_err = e
                logger.warning(f"获取60S读世界数据源失败 [{url}]: {e}")
        logger.error(f"获取60S读世界失败: {last_err}")
        return ["获取60S读世界失败 QAQ"]

    @classmethod
    async def get_it(cls) -> list[str]:
        """获取IT资讯"""
        try:
            res = await AsyncHttpx.get(cls.it_url)
            root = ET.fromstring(res.text)
            titles = []
            for item in root.findall("./channel/item"):
                title_element = item.find("title")
                if title_element is not None:
                    titles.append(title_element.text)
            return titles[:11] if len(titles) > 11 else titles
        except Exception as e:
            logger.error(f"获取IT资讯失败: {e}")
            return ["获取IT资讯失败 QAQ"]

    @classmethod
    async def get_anime(cls) -> list[tuple[str, str]]:
        """获取今日新番"""
        try:
            res = await AsyncHttpx.get(cls.anime_url)
            data_list = []
            payload = res.json()
            target_weekday_id = datetime.now().weekday() + 1
            anime_raw = next(
                (
                    item
                    for item in payload
                    if item.get("weekday", {}).get("id") == target_weekday_id
                ),
                payload[-1] if payload else None,
            )
            if not anime_raw:
                return [("获取今日新番失败 QAQ", "")]
            anime = Anime(**anime_raw)
            anime_items = anime.items[:8]
            titles = [data.name_cn or data.name for data in anime_items]
            images = await asyncio.gather(
                *[
                    cls._cache_anime_cover(title, data.image)
                    for title, data in zip(titles, anime_items, strict=True)
                ]
            )
            data_list.extend(zip(titles, images, strict=True))
            return data_list
        except Exception as e:
            logger.error(f"获取今日新番失败: {e}")
            return [("获取今日新番失败 QAQ", "")]
