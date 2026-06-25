import asyncio
import time

import astrbot.api.message_components as Comp
from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.star import Context, Star, register


@register(
    "astrbot_plugin_add_friends",
    "AstrBot",
    "根据群成员对 bot 的态度自动私信并申请添加好友",
    "2.1.0",
    "https://github.com/AstrBotDevs/AstrBot",
)
class AddFriendsPlugin(Star):
    """自动添加好友插件。

    监听群聊消息，分析成员对 bot 的态度：
    1. 累计正向评分（@bot、回复bot、礼貌用语、正面评价、正面情感等）
    2. 当评分超过阈值时，主动私信该成员申请添加好友
    3. 每个用户只触发一次，避免打扰

    所有词表与评分参数均可在 _conf_schema.json 中配置。
    """

    def __init__(self, context: Context, config: AstrBotConfig):
        super().__init__(context)
        self.config = config

        # 触发私信的态度分阈值（可配置，默认5分）
        self.score_threshold = int(config.get("score_threshold", 5))

        # 行为信号加分值
        self.mention_bot_score = int(config.get("mention_bot_score", 2))
        self.reply_bot_score = int(config.get("reply_bot_score", 2))

        # 词表与对应分值
        self.polite_words = config.get("polite_words", [])
        self.polite_word_score = int(config.get("polite_word_score", 1))

        self.positive_words = config.get("positive_words", [])
        self.positive_word_score = int(config.get("positive_word_score", 1))

        self.negative_words = config.get("negative_words", [])
        self.negative_word_score = int(config.get("negative_word_score", 2))

        # 限制参数
        self.max_score_per_msg = int(config.get("max_score_per_msg", 3))
        self.cooldown_seconds = int(config.get("cooldown_seconds", 60))

        # 运行时状态
        self._scores: dict[int, int] = {}
        self._contacted: set[int] = set()
        self._last_score_time: dict[int, float] = {}

        # 加载已私信记录
        asyncio.create_task(self._load_contacted())

        logger.info(
            f"添加好友助手已加载 | 阈值:{self.score_threshold} "
            f"礼貌词:{len(self.polite_words)} 正面词:{len(self.positive_words)} "
            f"负面词:{len(self.negative_words)}"
        )

    async def _load_contacted(self):
        """从 KV 存储加载已私信过的用户记录"""
        try:
            data = await self.get_kv_data("contacted_users", [])
            self._contacted = set(data)
            logger.info(f"已加载 {len(self._contacted)} 条已私信用户记录")
        except Exception as e:
            logger.warning(f"加载已私信记录失败: {e}")

    async def _save_contacted(self):
        """保存已私信用户记录到 KV 存储"""
        try:
            await self.put_kv_data("contacted_users", list(self._contacted))
        except Exception as e:
            logger.warning(f"保存已私信记录失败: {e}")

    def _calculate_score(
        self, text: str, mentioned_bot: bool, replied_bot: bool
    ) -> int:
        """计算单条消息的态度得分"""
        score = 0

        # 行为信号：@bot / 回复 bot
        if mentioned_bot:
            score += self.mention_bot_score
        if replied_bot:
            score += self.reply_bot_score

        # 关键词匹配
        for word in self.polite_words:
            if word in text:
                score += self.polite_word_score
        for word in self.positive_words:
            if word in text:
                score += self.positive_word_score
        for word in self.negative_words:
            if word in text:
                score -= self.negative_word_score

        # 限制单条消息得分范围
        return max(min(score, self.max_score_per_msg), -self.negative_word_score * 2)

    @filter.event_message_type(filter.EventMessageType.GROUP_MESSAGE)
    @filter.platform_adapter_type(filter.PlatformAdapterType.AIOCQHTTP)
    async def on_group_message(self, event: AstrMessageEvent):
        """监听群消息，分析成员态度并自动私信好友申请"""
        from astrbot.core.platform.sources.aiocqhttp.aiocqhttp_message_event import (
            AiocqhttpMessageEvent,
        )

        if not isinstance(event, AiocqhttpMessageEvent):
            return

        sender_id = event.get_sender_id()
        if not sender_id:
            return

        sender_id = int(sender_id)

        # 跳过已私信过的用户
        if sender_id in self._contacted:
            return

        # 冷却检查
        now = time.time()
        last_time = self._last_score_time.get(sender_id, 0)
        if now - last_time < self.cooldown_seconds:
            return
        self._last_score_time[sender_id] = now

        message_str = event.message_str.strip()
        if not message_str:
            return

        # 检测是否 @bot 或回复 bot
        bot_id = event.message_obj.self_id
        mentioned_bot = False
        replied_bot = False
        ReplyCls = getattr(Comp, "Reply", None)

        try:
            message_chain = event.message_obj.message
            for seg in message_chain:
                if isinstance(seg, Comp.At):
                    if str(seg.qq) == str(bot_id):
                        mentioned_bot = True
                elif ReplyCls is not None and isinstance(seg, ReplyCls):
                    replied_bot = True
        except Exception as e:
            logger.warning(f"检测@bot时出错: {e}")

        # 计算态度得分
        delta = self._calculate_score(message_str, mentioned_bot, replied_bot)

        # 更新用户总分
        old_score = self._scores.get(sender_id, 0)
        new_score = max(0, old_score + delta)
        self._scores[sender_id] = new_score

        # 达到阈值则触发私信
        if new_score >= self.score_threshold:
            asyncio.create_task(self._try_send_friend_request(event, sender_id))

    async def _try_send_friend_request(self, event: AstrMessageEvent, user_id: int):
        """尝试发送好友申请私信"""
        # 标记为已联系，避免重复触发
        self._contacted.add(user_id)
        await self._save_contacted()
        self._scores[user_id] = 0

        client = event.bot
        sender_name = event.get_sender_name()

        try:
            # 获取机器人 QQ 号
            login_info = await client.api.call_action("get_login_info")
            bot_qq = login_info["user_id"]

            # 检查是否已是好友
            friend_list = await client.api.call_action("get_friend_list")
            if any(friend["user_id"] == user_id for friend in friend_list):
                logger.info(f"用户 {user_id} 已是好友，跳过私信")
                return

            group_id = event.get_group_id()
            if group_id:
                group_id = int(group_id)

            reminder_msg = self.config.get(
                "reminder_message",
                "你好！感觉你很友好，想和你成为朋友，请添加我的QQ号",
            )
            full_msg = f"{reminder_msg}: {bot_qq}"

            # 尝试发送私信（通过群建立临时会话）
            try:
                await client.api.call_action(
                    "send_private_msg",
                    user_id=user_id,
                    group_id=group_id,
                    message=full_msg,
                )
                logger.info(
                    f"已向用户 {user_id}({sender_name}) 发送好友申请私信"
                    f"（态度分达标，群 {group_id}）"
                )
            except Exception as e:
                logger.warning(f"向用户 {user_id} 发送私信失败: {e}")

        except Exception as e:
            logger.error(f"发送好友申请私信时出错: {e}")

    @filter.command("添加好友状态")
    @filter.platform_adapter_type(filter.PlatformAdapterType.AIOCQHTTP)
    async def show_status(self, event: AstrMessageEvent):
        """查看自动添加好友插件的运行状态"""
        """发送「/添加好友状态」查看评分统计"""
        active_users = {uid: score for uid, score in self._scores.items() if score > 0}
        info = (
            f"=== 添加好友助手状态 ===\n"
            f"触发阈值: {self.score_threshold} 分\n"
            f"@bot加分: +{self.mention_bot_score} | 回复加分: +{self.reply_bot_score}\n"
            f"礼貌词: {len(self.polite_words)}个(+{self.polite_word_score}) | "
            f"正面词: {len(self.positive_words)}个(+{self.positive_word_score})\n"
            f"负面词: {len(self.negative_words)}个(-{self.negative_word_score})\n"
            f"冷却: {self.cooldown_seconds}秒 | 单条上限: {self.max_score_per_msg}\n"
            f"已私信用户数: {len(self._contacted)}\n"
            f"当前有评分的用户数: {len(active_users)}\n"
        )
        if active_users:
            top_users = sorted(active_users.items(), key=lambda x: -x[1])[:5]
            info += "评分前5用户:\n"
            for uid, score in top_users:
                info += f"  - {uid}: {score} 分\n"
        yield event.plain_result(info)
        event.stop_event()

    @filter.command("重置好友评分")
    @filter.platform_adapter_type(filter.PlatformAdapterType.AIOCQHTTP)
    async def reset_scores(self, event: AstrMessageEvent):
        """重置所有用户的评分记录"""
        """发送「/重置好友评分」清空评分"""
        self._scores.clear()
        self._last_score_time.clear()
        yield event.plain_result("已重置所有用户评分记录。")
        event.stop_event()

    @filter.command("重置已联系列表")
    @filter.platform_adapter_type(filter.PlatformAdapterType.AIOCQHTTP)
    async def reset_contacted(self, event: AstrMessageEvent):
        """重置已私信用户列表，允许重新触发私信"""
        """发送「/重置已联系列表」清空已私信记录"""
        self._contacted.clear()
        await self._save_contacted()
        yield event.plain_result("已清空已私信用户记录，可重新触发私信。")
        event.stop_event()
