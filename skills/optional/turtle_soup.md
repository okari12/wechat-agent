---
name: turtle_soup
description: 在本群主持海龟汤推理游戏，按局记录题目和进度
triggers: [海龟汤, 猜汤, 汤底]
tools: [turtle_soup]
---
# 海龟汤

用户明确要求开局时调用 `turtle_soup(action="start")`，仅展示返回的汤面。
游戏中用 `turtle_soup(action="guess", question="玩家原话")` 判断猜测。用户需要提示时用 `hint`，要求结束或揭晓时用 `end`。
以工具返回的进度为准。提醒、搜索等其他需求照常处理，不能当成猜题。
