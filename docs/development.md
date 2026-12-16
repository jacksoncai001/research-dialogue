# 开发与验证

[返回新手指南](../README.md) · [实际对话](../examples/dialogues.md)

需要自己构建、验证或维护插件时再阅读本页。以下命令从仓库根目录运行。安装已打包的插件无需搭建开发环境。

## 从源码打包试用

需要 Node.js `24.9.0` 或更新版本、`pnpm` 和可用的 DeepSeek 模型连接。缺少目标版本的 DeepSeek Harness 或 `pnpm` 时，可先运行以下命令。

```powershell
npm.cmd install -g @deepseek-ai/dsh@0.2.2-rc.5 pnpm
```

在源码目录用 PowerShell 打包并添加插件。

```powershell
New-Item -ItemType Directory -Force dist | Out-Null
npm.cmd pack --pack-destination dist
$researchBundle = (Resolve-Path .\dist\research-dialogue-dsh-0.1.6.tgz).Path
dsh.cmd plugin --profile desktop add $researchBundle
```

如果使用 DSH 网页版，请把上面命令中的 `--profile desktop` 改为 `--profile web`，随后运行 `dsh.cmd web`。

## 自动化验证

GitHub Actions 在推送或提交拉取请求时运行 Windows 回归测试并检查实际打出的插件包。公开文献服务检查每周一北京时间 10:17 运行，也可以手动启动。下面的命令可在本地复现，需要 uv、Node.js 和 npm。

```powershell
uv run --locked --python 3.12 python -m unittest discover -s tests -v
uv run --locked --python 3.12 python tests/ci/check_package.py
uv run --locked --python 3.12 python tests/ci/network_smoke.py
```

发布前可在默认分支手动运行「DSH conversation」工作流。它在独立目录安装本次打包的插件。选择 `suite=thermal` 做四轮储热对话，检查联网、沿用证据、按需成稿和新会话接续。选择 `suite=interdisciplinary` 做八轮对话，教育、经济、材料和人工智能各用独立目录，先联网，再要求只沿用资料解释或计算。通过 `samples` 选择 1 至 3 组，默认一组。需要在 GitHub Actions Secrets 配置 `DEEPSEEK_API_KEY`，每组都会消耗 API 额度。

比较版本时先看实际回答的结论、计算和引用，再看正文与提交稿是否一致（`body_match`）。`display_coverage` 表示有多少已完成的问答轮次收到了最终文本，`display_match` 检查收到的文本是否和 DSH 输出一致。未收到时不能证明展示一致。未配置密钥也可跑上面的离线回放，检查历史、证据、错误示例和报告保护。

查看 Actions 运行摘要或下载保留 30 天的 `dsh-metrics`。按版本比较每轮用时、工具与联网调用次数、正文长度、句数、来源数和问题代码。统计文件不含对话正文、用户文件或密钥。检查以模型最终展示的答复为准，同时核对本轮保存的证据。句数超限、明确要求复用时重复联网、无依据的数字、把实验结果直接保证给用户或改写手动编辑过的报告都会使检查失败。长句、术语提示交给人工复核。网络耗时只作趋势比较。

处理失败时先查看出错的轮次。把能复现的问题改写为虚构的最小例子，添加到 `tests/`。先验证旧行为会失败，再修改技能或工具并重跑。用同一问题、同一模型和新目录对比多次，区分检索等待与答案质量的变化。

已有两份本地调研记录时，可从源码目录运行以下命令。将两个路径换成各自的调研根目录。工具以只读方式配对原文相同的问题，比较问题保存到答案首次入库的时间、正文长度、记录的检索次数及质量提示。该时间不含开始前和界面展示的耗时。

```powershell
uv run --locked python tests/ci/compare_runs.py "D:\调研\旧版" "D:\调研\新版"
```

## 发布和自定义索引

把 `dist/research-dialogue-dsh-0.1.6.tgz` 作为同版本的 GitHub Release 附件。若使用 npm 分发，用有权限的账号发布这个包。

```powershell
npm.cmd publish .\dist\research-dialogue-dsh-0.1.6.tgz
```

若要通过 DSH「发现」分发，npm 发布后用以下命令生成对应版本的索引。将实际 GitHub 仓库地址填入环境变量 `RESEARCH_DIALOGUE_REPOSITORY`。

```powershell
$publishedAt = (npm.cmd view research-dialogue-dsh time --json | ConvertFrom-Json).'0.1.6'
node .\dsh\make-index.mjs $env:RESEARCH_DIALOGUE_REPOSITORY $publishedAt
```

将生成的 `dist/index.json` 放到 HTTPS 地址上，用户可在 DSH 的「自定义插件索引」添加该地址。此入口由发布者托管。[DSH 插件索引说明](https://github.com/deepseek-ai/deepseek-harness/blob/dsh-v0.2.2-rc.5/docs/user/guide/plugin-market.md)
