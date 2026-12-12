仅提交并推送当前 SharedClipboard 仓库的改动。

1. 用 `git rev-parse --show-toplevel` 确认仓库根目录，核对当前分支及其上游。
2. 用 `git status --short`、`git diff` 和 `git diff --cached` 检查改动。没有改动时结束。
3. 核对相关文档和测试结果。按文件名暂存本次改动，排除无关改动、凭据、个人配置、数据库导出和构建产物。
4. 复核暂存区，按 Conventional Commits 格式编写中文提交说明，提交后运行 `git push`。
5. 报告分支、提交哈希、提交说明、推送结果和剩余改动。
