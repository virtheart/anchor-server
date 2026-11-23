# Sensitive-lexicon（随包词表）

来源：https://github.com/konsheng/Sensitive-lexicon
许可证：MIT（见同目录 `LICENSE`）
快照：commit `68a595fb24d31bd9f882c081b4252443a69ac57b`（2026-11-23 拉取）

这些 `.txt` 是原始词库文件，一个词一行。导入到 `moderation_keywords` 由
`scripts/import_sensitive_lexicon.py` 完成，文件与分类的对应关系写在脚本的
`FILES` 常量里，改分类只改那一处。

想更新词库：把仓库里对应的文件覆盖过来，重跑脚本即可（重复的词会自动跳过）。

生成的文件不要手改：单字词、超长词、非网址格式的行会在导入时被丢弃，
手改会被下一次导入覆盖。
