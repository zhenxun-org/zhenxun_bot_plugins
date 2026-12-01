from pydantic import BaseModel
from zhenxun.configs.path_config import DATA_PATH

REPORT_PATH = DATA_PATH / "mahiro_report"
REPORT_PATH.mkdir(parents=True, exist_ok=True)


def _normalize_image_url(url: str) -> str:
    normalized = url.strip()
    if normalized.startswith("http://"):
        return f"https://{normalized[7:]}"
    return normalized


class Hitokoto(BaseModel):
    id: int
    """id"""
    uuid: str
    """uuid"""
    hitokoto: str
    """一言"""
    type: str
    """类型"""
    from_who: str | None
    """作者"""
    creator: str
    """创建者"""
    creator_uid: int
    """创建者id"""
    reviewer: int
    """审核者"""
    commit_from: str
    """提交来源"""
    created_at: str
    """创建日期"""
    length: int
    """长度"""


class SixDataTo(BaseModel):
    news: list[str]
    """新闻"""
    tip: str | None = None
    """tip"""
    updated: int | str | None = None
    """更新日期"""
    link: str | None = None
    """链接"""
    cover: str | None = None
    """图片"""


class SixData(BaseModel):
    code: int | None = None
    """状态码"""
    message: str = ""
    """返回内容"""
    data: SixDataTo
    """数据"""


class WeekDay(BaseModel):
    en: str
    """英文"""
    cn: str
    """中文"""
    ja: str
    """日本称呼"""
    id: int
    """ID"""


class AnimeItem(BaseModel):
    name: str
    name_cn: str
    images: dict[str, str | None] | None = None

    @property
    def image_urls(self) -> list[str]:
        if not self.images:
            return []
        urls: list[str] = []
        for key in ("large", "common", "medium", "small", "grid"):
            raw = self.images.get(key)
            if isinstance(raw, str) and raw.strip():
                normalized = _normalize_image_url(raw)
                if normalized not in urls:
                    urls.append(normalized)
        return urls

    @property
    def image(self) -> str:
        urls = self.image_urls
        return urls[0] if urls else ""


class Anime(BaseModel):
    weekday: WeekDay
    items: list[AnimeItem]
