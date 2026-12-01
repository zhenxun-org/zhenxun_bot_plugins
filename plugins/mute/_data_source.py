import math
import time
from typing import TypedDict

import ujson as json
from pydantic import BaseModel, Field
from zhenxun.configs.config import Config
from zhenxun.configs.path_config import DATA_PATH
from zhenxun.services.log import logger

base_config = Config.get("mute_setting")


def _normalize_timestamp(value: float | None) -> float | None:
    if (
        isinstance(value, int | float)
        and not isinstance(value, bool)
        and math.isfinite(value)
        and value > 0
    ):
        return float(value)
    return None


class GroupData(BaseModel):
    count: int
    """次数"""
    time: int
    """检测时长"""
    duration: int
    """禁言时长"""
    message_data: dict = Field(default_factory=dict)
    """消息存储"""


class UserMessageData(TypedDict):
    time: float
    count: int
    message: str


class MuteManager:
    file = DATA_PATH / "group_mute_data.json"

    def __init__(self) -> None:
        self._group_data: dict[str, GroupData] = {}
        if self.file.exists():
            try:
                with open(self.file, encoding="utf-8") as f:
                    _data = json.load(f)
                for gid, gdata in _data.items():
                    self._group_data[gid] = GroupData(
                        count=gdata["count"],
                        time=gdata["time"],
                        duration=gdata["duration"],
                    )
            except Exception as e:
                logger.warning(f"加载禁言配置失败，已使用默认配置: {e}", "mute")

    def get_group_data(self, group_id: str) -> GroupData:
        """获取群组数据

        参数:
            group_id: 群组id

        返回:
            GroupData: GroupData
        """
        if group_id not in self._group_data:
            self._group_data[group_id] = GroupData(
                count=base_config.get("MUTE_DEFAULT_COUNT", 10) or 10,
                time=base_config.get("MUTE_DEFAULT_TIME", 7) or 7,
                duration=base_config.get("MUTE_DEFAULT_DURATION", 10) or 10,
            )
            self.save_data()
        return self._group_data[group_id]

    def reset(self, user_id: str, group_id: str):
        """重置用户检查次数

        参数:
            user_id: 用户id
            group_id: 群组id
        """
        if group_data := self._group_data.get(group_id):
            if user_id in group_data.message_data:
                group_data.message_data[user_id]["count"] = 0

    def save_data(self):
        """保存数据"""
        data = {
            gid: {
                "count": gdata.count,
                "time": gdata.time,
                "duration": gdata.duration,
            }
            for gid, gdata in self._group_data.items()
        }
        with open(self.file, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=4, ensure_ascii=False)

    def add_message(
        self,
        user_id: str,
        group_id: str,
        message: str,
        *,
        event_time: float | None = None,
        received_time: float | None = None,
    ) -> int:
        """添加消息

        参数:
            user_id: 用户id
            group_id: 群组id
            message: 消息内容
            event_time: 平台事件携带的原始时间戳
            received_time: Bot 收到事件的时间戳

        返回:
            int: 禁言时长
        """
        group_data = self.get_group_data(group_id)
        if group_data.duration == 0:
            return 0
        if not message:
            return 0

        received_at = _normalize_timestamp(received_time)
        if received_at is None:
            received_at = time.time()
        occurred_at = _normalize_timestamp(event_time)
        if occurred_at is None:
            occurred_at = received_at

        # 跳过协议端断线重连后补发的过期旧消息，避免集中到达触发误禁言
        if received_at - occurred_at > group_data.time:
            return 0

        message_data: dict[str, UserMessageData] = group_data.message_data

        # 清理长时间未活跃的用户缓存，避免内存持续增长
        stale_threshold = max(group_data.time * 3, 60)
        stale_users = [
            uid
            for uid, data in message_data.items()
            if received_at - data["time"] > stale_threshold
        ]
        for uid in stale_users:
            del message_data[uid]

        user_data = message_data.get(user_id)

        if not user_data:
            message_data[user_id] = {
                "time": occurred_at,
                "count": 1,
                "message": message,
            }
            return 0

        # 超过检测时间窗口或事件时间倒流，重置计数
        if (
            occurred_at < user_data["time"]
            or occurred_at - user_data["time"] > group_data.time
        ):
            user_data["time"] = occurred_at
            user_data["count"] = 1
            user_data["message"] = message
            return 0

        # 消息内容一致，累加计数
        if user_data["message"] == message:
            user_data["count"] += 1
        else:
            user_data["time"] = occurred_at
            user_data["count"] = 1

        user_data["message"] = message

        # 检测是否触发刷屏
        return group_data.duration if user_data["count"] > group_data.count else 0


mute_manager = MuteManager()
