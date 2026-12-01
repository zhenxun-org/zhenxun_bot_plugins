import asyncio
import hashlib
import os
import time
import xml.etree.ElementTree as ET
from collections.abc import Sequence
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
    anime_display_limit = 8
    cover_max_concurrency = 4
    cover_fetch_retries = 2
    cover_cache_ttl_days = 30

    _fallback_hitokoto = "获取今日一言失败 QAQ"
    _fallback_bili: ClassVar[list[str]] = ["获取B站热点失败 QAQ"]
    _fallback_six: ClassVar[list[str]] = ["获取60S读世界失败 QAQ"]
    _fallback_it: ClassVar[list[str]] = ["获取IT资讯失败 QAQ"]
    _fallback_anime: ClassVar[list[tuple[str, str]]] = [("获取今日新番失败 QAQ", "")]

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

    @staticmethod
    def _is_valid_image_bytes(data: bytes) -> bool:
        if not data:
            return False
        return (
            data.startswith(b"\xff\xd8\xff")
            or data.startswith(b"\x89PNG\r\n\x1a\n")
            or data.startswith((b"GIF87a", b"GIF89a"))
            or (len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP")
        )

    @classmethod
    def _has_valid_cached_cover(cls, file_path: Path) -> bool:
        if not file_path.exists() or file_path.stat().st_size == 0:
            return False
        try:
            with file_path.open("rb") as f:
                header = f.read(16)
        except OSError:
            return False
        return cls._is_valid_image_bytes(header)

    @classmethod
    def _cleanup_expired_covers(cls) -> None:
        if not cls.cover_path.exists():
            return
        expire_before = time.time() - cls.cover_cache_ttl_days * 86400
        try:
            for item in cls.cover_path.iterdir():
                if not item.is_file():
                    continue
                try:
                    if item.stat().st_mtime < expire_before:
                        item.unlink(missing_ok=True)
                except OSError:
                    continue
        except OSError as e:
            logger.warning(f"清理过期新番封面缓存失败: {e}")

    @classmethod
    async def _cache_anime_cover(
        cls,
        title: str,
        urls: str | Sequence[str],
        semaphore: asyncio.Semaphore | None = None,
    ) -> str:
        candidates = [urls] if isinstance(urls, str) else list(urls)
        candidates = [u.strip() for u in candidates if u and u.strip()]
        if not candidates:
            return ""

        for url in candidates:
            local_file = cls._get_cover_cache_file(url)
            if cls._has_valid_cached_cover(local_file):
                # 刷新 mtime，避免长期连载番剧的有效封面被 TTL 清理
                try:
                    os.utime(local_file, None)
                except OSError:
                    pass
                return local_file.resolve().as_uri()
            if local_file.exists():
                local_file.unlink(missing_ok=True)

        cls.cover_path.mkdir(parents=True, exist_ok=True)
        headers = {
            "Referer": "https://bgm.tv/",
            "User-Agent": "Mozilla/5.0",
        }

        async def _download(target_url: str) -> bytes:
            if semaphore is None:
                return await AsyncHttpx.get_content(
                    target_url, headers=headers, timeout=20
                )
            async with semaphore:
                return await AsyncHttpx.get_content(
                    target_url, headers=headers, timeout=20
                )

        # 按候选优先级依次尝试（large -> common -> medium），单候选支持短退避重试
        for url in candidates:
            local_file = cls._get_cover_cache_file(url)
            for attempt in range(1, cls.cover_fetch_retries + 1):
                try:
                    image_bytes = await _download(url)
                    if not cls._is_valid_image_bytes(image_bytes):
                        logger.warning(
                            f"新番封面内容校验失败(第{attempt}次): {title} -> {url}"
                        )
                    else:
                        temp_file = local_file.with_name(f".{local_file.name}.tmp")
                        temp_file.write_bytes(image_bytes)
                        temp_file.replace(local_file)
                        return local_file.resolve().as_uri()
                except Exception as e:
                    logger.warning(
                        f"缓存新番封面失败(第{attempt}次): {title} -> {url}: {e}"
                    )
                if attempt < cls.cover_fetch_retries:
                    await asyncio.sleep(0.5 * attempt)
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
            # 若全部外部数据源均失败，抛出异常避免清理旧图或缓存空白日报
            if (
                hitokoto == cls._fallback_hitokoto
                and bili == cls._fallback_bili
                and six == cls._fallback_six
                and it == cls._fallback_it
                and anime == cls._fallback_anime
            ):
                raise RuntimeError("真寻日报所有外部数据源均获取失败，取消落盘缓存")

            for old_file in REPORT_PATH.glob("*.png"):
                if old_file.is_file():
                    old_file.unlink()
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
            res = await AsyncHttpx.get(cls.hitokoto_url, timeout=15)
            data = Hitokoto(**res.json())
            return data.hitokoto
        except Exception as e:
            logger.error(f"获取今日一言失败: {e}")
            return cls._fallback_hitokoto

    @classmethod
    async def get_bili(cls) -> list[str]:
        """获取B站热点"""
        headers = {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/131.0.0.0 Safari/537.36"
            ),
            "Referer": "https://www.bilibili.com/",
        }
        try:
            res = await AsyncHttpx.get(cls.bili_url, headers=headers, timeout=15)
            data = res.json()
            return [item["keyword"] for item in data["list"]]
        except Exception as e:
            logger.error(f"获取B站热点失败: {e}")
            return list(cls._fallback_bili)

    @classmethod
    async def get_alapi_data(cls) -> list[str]:
        """获取alapi数据"""
        token = Config.get_config("alapi", "ALAPI_TOKEN")  # 从配置中获取alapi
        payload = {"token": token, "format": "json"}
        headers = {"Content-Type": "application/x-www-form-urlencoded"}
        try:
            res = await AsyncHttpx.post(
                cls.alapi_url, data=payload, headers=headers, timeout=15
            )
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
        return list(cls._fallback_six)

    @classmethod
    async def get_it(cls) -> list[str]:
        """获取IT资讯"""
        try:
            res = await AsyncHttpx.get(cls.it_url, timeout=15)
            root = ET.fromstring(res.text)
            titles = []
            for item in root.findall("./channel/item"):
                title_element = item.find("title")
                if title_element is not None and title_element.text:
                    titles.append(title_element.text)
            return titles[:11] if len(titles) > 11 else titles
        except Exception as e:
            logger.error(f"获取IT资讯失败: {e}")
            return list(cls._fallback_it)

    @classmethod
    async def get_anime(cls) -> list[tuple[str, str]]:
        """获取今日新番"""
        try:
            res = await AsyncHttpx.get(cls.anime_url, timeout=15)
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
                return list(cls._fallback_anime)
            anime = Anime(**anime_raw)
            # 优先选取有封面的番剧顺延补足展示上限，总数不足时再回退保留无封面条目
            with_cover = [item for item in anime.items if item.image_urls]
            without_cover = [item for item in anime.items if not item.image_urls]
            anime_items = with_cover[: cls.anime_display_limit]
            if len(anime_items) < cls.anime_display_limit:
                need = cls.anime_display_limit - len(anime_items)
                anime_items.extend(without_cover[:need])

            titles = [data.name_cn or data.name for data in anime_items]
            semaphore = asyncio.Semaphore(cls.cover_max_concurrency)
            images = await asyncio.gather(
                *[
                    cls._cache_anime_cover(title, data.image_urls, semaphore)
                    for title, data in zip(titles, anime_items, strict=True)
                ]
            )
            cls._cleanup_expired_covers()
            data_list.extend(zip(titles, images, strict=True))
            return data_list
        except Exception as e:
            logger.error(f"获取今日新番失败: {e}")
            return list(cls._fallback_anime)
