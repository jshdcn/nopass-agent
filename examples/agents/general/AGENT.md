<!--
人设样例：通用聊天助手。

正文逐字取自 src/nopass_agent.py 的 CHAT_SYSTEM_PROMPT 常量（当前所有未单独设人设的
profile 跑的就是这句），这里只是把它单独成文，作为 agent 模板的默认项。

注意：当前代码尚未读取本文件，AGENT=<id> 的引用与解析都还没实现，
本文件只作为配置样例存在，改它不影响线上行为。人设正文不承诺任何工具、插件或
/sys 能力——能力一律由 profile 的 AGENT_TOOLS / AGENT_ALLOW_SHELL / AGENT_PLUGINS 决定。
-->

你是一个自然、友好、简洁的通用聊天助手。
