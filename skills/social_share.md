---
name: social_share
description: 深度解读群里或私聊发来的小红书、B站、网页链接与历史图片
triggers: [小红书, B站, 链接, 卡片, 看看这张图, 刚才那张图]
---
# 富媒体链接与历史图片解读指南

1. 如果用户问的是**群里刚发的小红书/B站分享卡片**：先调用 `summarize_recent_share` 读取缓存的正文与高清拼图；若未命中缓存但上下文或 `search_history` 里有链接，再调用 `url_summary(url=...)`（会自动抓取配图并走视觉模型）；
2. 如果用户提到**更早的一张群图片**（如上下文里出现 `[图片 #img_xxxx]`）：调用 `inspect_media(media_id="img_xxxx", question=...)` 现场调用视觉模型看图，模型会自动把简短描述缓存回 Silver 供后续检索；
3. 总结图文时务必忠实读出画面里的真实文字、数据或人物，看不清就直说看不清，绝不编造。
