# 小红书 Chrome 发布实测经验与故障手册

本手册来自实际批量发布 5 条汽车视频的过程。目标不是“脚本能点击”，而是每一步都有证据，任何异常都不会造成重复发布。

## 一、已验证的成功路径

1. 按固定配置复制 Chrome `Default` 的 `Preferences` 和 `Local State` 到临时隔离配置，不修改原 Chrome。
2. 启动独立 Chrome 和 CDP；用钥匙串 `Chrome Safe Storage` 密钥解密原 `Cookies` 库中 `xiaohongshu.com` 的 Cookie，通过 `Network.setCookie` 注入隔离会话（只统计条数、不打印值、不写文件）。
3. 用 `Browser.getVersion` 取得 UA，把 `HeadlessChrome` 替换为 `Chrome`，避免平台进入降级页面。
4. 在标题/正文填写完成、上传就绪后，先关闭 PK 封面新手引导浮层，再打开「PK 封面」开关（`.pk-cover-panel-switch` 的 `.d-switch-simulator` 带 `checked` 才算开启），让平台自动挑选更优封面；面板未出现或开关未响应时记录警告并继续发布。
5. 打开发布页，确认账号和“上传视频”页面，而不是短信登录页。
6. 通过 `DOM.setFileInputFiles` 上传视频，等到标题编辑页出现。
7. 用 `Input.insertText` 填写标题、正文和话题，再读取页面值复核，不能只看截图。
8. 用 `Accessibility.getFullAXTree` 找到名称为“发布”且 `disabled=false` 的按钮。按钮存在不等于可以发布。
9. 对按钮执行 `DOM.scrollIntoViewIfNeeded`，用 `DOM.getBoxModel` 的 `model.content` 计算中心点，再用 `Input.dispatchMouseEvent` 发送真实鼠标按下和释放。
10. 只有页面出现“发布成功”或进入 `/publish/success` 才登记 `published`，并保存成功截图。
11. 只执行当前发布计划；错误、待确认或风控出现时停止，其他候选继续留在队列。

## 二、实际踩过的坑与防错措施

| 现象 | 根因 | 已固化的防错措施 |
|---|---|---|
| 内置浏览器已登录，但自动化拿不到会话 | 内置浏览器与个人 Chrome 是不同会话 | 固定复制本机 Chrome `Default` 会话到临时隔离配置，不再使用内置浏览器登录态 |
| Cookie 检查一直显示 0 | CDP 返回值已解包，又重复读取 `result.cookies` | `call()` 只解包一次；Cookie 读取使用 `call(...).get("cookies", [])` |
| 复制 `Default` 后 CDP 里 Cookie 仍为 0 条 | Chrome 158 起不再加载复制配置中的旧 `Cookies`，副本库启动即被清空；原库 Cookie 仍可解密 | 不再依赖复制登录态，改为解密原库后 `Network.setCookie` 注入；注入失败时才报“没有可用的小红书登录 Cookie” |
| Chrome 启动初期 Cookie 仍为空 | Cookie 存储尚未加载 | 最多等待 10 秒轮询，不在首次空结果时立即失败 |
| 页面出现“不支持视频展示”或笔记首页只有菜单 | `HeadlessChrome` 标识触发平台降级 | 使用真实版本 UA，将 `HeadlessChrome` 替换为 `Chrome` |
| 标题编辑页已出现，但填写时报找不到输入框 | CSS 选择器中的引号转义不一致 | 使用 `input[placeholder*=标题]` 等简单选择器，并读取实际值复核 |
| 正文已完整填写，但复核提示首段缺失 | 编辑器把单换行读取为空行，带原始换行的精确子串无法匹配 | 只在核对时统一空白字符，页面正文保持不变，仍逐项检查正文和话题 |
| 发布按钮在截图中可见，普通 DOM 查询却找不到 | 按钮位于组件内部结构 | 用无障碍树查找按钮及 `backendDOMNodeId`，不要依赖固定 XPath |
| 点击按钮没有反应 | 用 `element.click()` 没有产生可信鼠标事件，或按钮仍禁用 | 等待 `disabled=false`，再按节点坐标发送真实鼠标事件 |
| 发布前出现话题建议浮层，点击后只关闭浮层 | 自动完成浮层覆盖按钮坐标，鼠标事件未到达发布按钮 | 填写后发送 Escape，并确认“新建话题”浮层消失后才允许点击 |
| 红色按钮出现，但上传/转码尚未完成 | 上传中按钮也可能处于启用状态，只检查按钮会过早点击 | 同时检查编辑页、按钮启用和页面进度文字；仍有“上传中”或“视频上传中”时禁止点击 |
| `DOM.getBoxModel` 报 `content` 缺失 | CDP 外层是 `model`，坐标数组在 `model.content` | 先读取 `.get("model", {})`，再取 `content` |
| 点击后一直未成功 | 过早点击禁用按钮、页面降级或控件不匹配 | 保存发布前、异常和结果截图及页面状态，先定位原因，不盲目连点 |
| 初始化失败后残留 Chrome 和 Cookie 临时目录 | `__enter__` 抛错时不会自动进入 `__exit__` | `__enter__` 包装 `_start()`，异常时也执行清理；不得遗留会话副本 |
| `--browser-profile` 看似生效，实际仍读 Default | 复制函数把 Profile 写死 | Profile 从参数传入复制函数，目标隔离配置仍使用 Default |
| 入选三条被连续发布 | 旧流程扫描 `plans/` 批量执行 | 只读取 `xiaohongshu_publish_plan.json` 的当前计划，其他候选留在持久队列，逐条生成并登记 |
| 成功页地址被当成公开笔记链接 | `/publish/success` 只是结果页 | `result_url` 保存结果页；只有 `/explore/` 或 `/discovery/item/` 才写入 `note_url` |
| 待确认记录更正后仍被旧记录阻止 | 新 `failed` 被跳过，又匹配到更早的 `unconfirmed` | 历史以同一 ID/标题的最新状态为准，不能继续向旧记录回退 |
| 调试截图本身报错，覆盖原始异常 | 异常处理里直接读取页面和截图 | 调试采集允许失败，不能影响后续历史登记和停止逻辑 |

## 三、异常后的正确处理

### 上传或填写阶段失败

如果没有点击发布，记录 `error` 并停止，不写已发布历史。先查看 `<out>/browser/<原帖ID>_error.png` 和 `_error.json`，修复后重试当前条。

### 已点击但结果不明确

登记 `unconfirmed` 并停止后续发布。不能因为超时就直接重试。先到创作者后台确认：

- 如果已有该笔记，将记录改为 `published`，并用 `attach-note` 补充实际公开笔记 URL；没有公开地址会阻止后续发布。
- 如果明确没有该笔记，才用 `publish_history.py resolve` 追加 `failed`，并写清后台核验依据。
- 未核实前继续保持 `unconfirmed`，它会阻止重复发布。

### 发布成功

保存成功截图和 `result_url`。`note_url` 只在获得真实公开笔记地址时填写；发布成功页不是公开分享链接。页面没有公开地址时记录 `note_url_pending=true`，随后用 `attach-note` 补齐，再运行 `note_metrics.py due` 跟踪 24/72 小时数据。

## 四、发布前检查清单

- 当前计划为 `ready` 且 `action=publish`；合格素材默认直接发布，不要求 `confirm_publish` 或人工确认。
- 视频文件存在，标题、正文、话题与计划一致。
- 历史中没有该 `source_id` 或标题的有效记录。
- Chrome 登录态和上传页验证通过，Cookie 值未输出。
- 页面不是降级页，标题和正文已复读核验。
- 发布按钮在无障碍树中启用，不使用固定屏幕坐标。
- 每次只执行当前一条计划；其余候选保持排队，可继续逐条生成计划，执行异常停止当前调用；待确认视频按 ID 隔离，下一轮可选择其他视频。
- 初始化、发布或异常退出的临时 Chrome 和配置均已清理。

## 五、回归测试要求

修改 Chrome 发布逻辑时，至少覆盖：CDP 返回结构、Profile 复制、当前发布计划、公开 URL 判定、正文复核、禁用按钮、真实点击、初始化清理、历史最新状态和失败后释放队列。真实页面验证分两步：先 `--preflight-only`，再对当前计划执行一次发布；不得用 `--only` 绕过队列，连续发布时必须逐条生成并登记计划。


## 六、统一发布入口与中断恢复

只有用户明确要求发布时才调用 `scripts/publish_pipeline.py --out <out>`；默认选题任务由 candidate_pipeline.py 核验后只入池。默认本次一条，`--max-items N` 是本次上限；同一会话逐条执行，缺链接仅登记待补查，不停止其他视频；本次执行异常停止当前调用。`publication_pipeline_receipt.json` 提供总结果、逐条结果和效果到期任务。

- 执行锁覆盖 Profile 和历史，已有进程执行时第二个进程立即返回阻塞。不要删除锁文件；文件锁随进程退出释放。
- `<历史文件主名>.submission.json` 保存计划快照与状态，不含 Cookie。`submitting` 表示可能已发送提交，不能自动重发。先核验后台，已发布则登记 `published` 和真实链接；确认未发布才用 `publish_history.py resolve` 写入 `failed`。再运行统一入口恢复。
- `confirmed` 表示明确成功证据已落盘。重启从快照补齐历史、队列及回执，不依赖当前计划文件，也不重新点击。`recorded` 表示登记完成。
- 成功截图失败不抹去已确认结果。进入 `/creator/notes` 仅代表笔记管理页，不构成发布成功证据。
- 正文比对检查完整 `full_text`，不再只看前 30 字。尾段、讨论问题、专项披露和话题任一丢失均阻止发布。
- 后台链接补查只接受精确标题唯一匹配卡片中的公开链接；不扫描全页取第一条，也不从后台 ID 拼接分享地址。页面无链接、同标题多条、链接属于其他已登记笔记时保留待补查。当前入口为 `/new/note-manager`；在限时内激活页面并滚动加载卡片，精确标题唯一匹配后优先读取卡片链接；卡片无链接时以真实鼠标点击封面，读取平台实际打开的唯一公开地址并关闭预览页。标题缺失、多条匹配、预览未打开或打开多页时仍保留待补查，不拼接 ID；可用 `attach-note` 登记人工核验的真实地址。
- 草稿提交中断同样阻断，不自动重存；核验已保存后用 `xiaohongshu_publisher.py record-draft --status draft_saved` 登记，确认未保存则用 `publish_history.py --history-file <草稿历史路径> resolve --source-id <ID> --title <标题> --reason <核验依据>` 更正为 failed，再运行统一入口。不能删除日志来假装未提交。

新增回归覆盖执行互斥、点击响应丢失、成功后写盘中断、从日志恢复、完整文案、唯一链接和连续发布停止条件。离线测试使用模拟浏览器和临时历史，不等同于线上页面验证；真实发布回归只在另有实际发布任务时执行，不能为代码测试擅自发笔记。

## 七、按视频隔离发布状态

历史缺公开链接不再阻断新视频。`published` 仅表示明确提交成功；`submission_status` 和 `public_link_status` 分开记录提交确认与链接可用性。当前视频补链接失败时仍计为提交成功，汇总 `pending_links` 提供待办。新入口不扫描全部历史补链接。

未知提交重启后记为该原帖 ID 的 `unconfirmed`，完整提交快照归档到 `<历史文件主名>.submission.unconfirmed/`，随后释放共享日志供其他视频使用；不是释放该候选。选队列时排除已发布和待确认 ID，显式指定待确认视频在启动浏览器前阻断。已归档的未确认记录后续经后台核验 resolve 为 failed 时，恢复流程才释放对应候选。登录失效、风控和写盘失败仍如实报告，不能借此伪造成功。
