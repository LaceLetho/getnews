# Telegram 新闻分析报告下载

新闻分析的文字报告保持原样发送。文字发送成功后，再把同一份完整 Markdown 作为 Telegram 文件发到同一个聊天，用户点文件即可保存。

## 行为

- `/news_analyze` 把文件发回触发命令的聊天。
- 定时任务把报告发到频道时，文件也发到该频道。
- 语义搜索、市场快照和连接测试只发文字。
- 没有新内容、报告为空时不发文件。
- 长报告在聊天里仍可能被拆成多条消息。文件里是拆分前的完整原文。
- 文件名使用东八区时间，格式为 `crypto_news_report_YYYYMMDD_HHMM.md`。
- 文件说明为纯文本「新闻分析报告」，不启用 Markdown 解析。

文字报告发送成功即视为分析成功。文件发送失败时，分析仍算成功；`/news_analyze` 的完成通知追加「文件发送失败。」，并记录日志。

## 接入点

文件附件只在新闻分析的发送调用上打开，默认关闭，避免语义搜索和连接测试带上文件。

- `TelegramSender.send_report(..., attach_document=False)`
- `TelegramSenderSync.send_report_to_chat(..., attach_document=False)`
- `/news_analyze` 与定时发送阶段传入 `attach_document=True`
