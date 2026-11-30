---
name: model-test-report
display_name_zh: "模型测试报告生成"
display_name_en: "Model Test Report Builder"
description: "生成模型 API 上线测试的可读单文件 HTML 报告。将测试结果 JSON（兼容《模型上线测试工程》的 *_results.json 会话格式）一键转成总览+模块分类+用例详情(断言判断/请求数据/响应数据)的交互式报告，双击可离线打开、可分享给供应商/客户。当用户给出测试结果目录或 JSON、并希望生成一份可读的 HTML 测试报告时调用。触发词：生成测试报告、出报告、转报告、HTML 报告、模型测试报告、测试结果转报告。"
description_en: "Generate a readable single-file HTML report from model API launch test results. Converts test result JSON (compatible with the *_results.json session format of the Model Launch Test Engineering project) into an interactive report with overview + module breakdown + per-case detail (assertions/request data/response data). Invoke when the user provides a test results directory or JSON and wants a readable HTML test report."
version: "1.0.0"
---

# 模型测试报告生成 Skill

把供应商/第三方交付的**测试结果 JSON** 一键转成一份**可读、可离线打开、可分享**的单文件 HTML 测试报告。报告结构与《模型上线测试工程》的 `build_html_report.py` 完全一致：顶部环境信息 → 总览(统计卡+模块进度条+失败速览) → 模块分类用例树(过滤/搜索) → 用例详情(断言判断/请求数据/响应数据/附加数据)。

---

## 1. 何时使用

- 用户提供了测试结果 **目录**（内含多个 `*_results.json`）或单个/多个结果 **JSON 文件**，希望生成一份可读报告时；
- 用户说"把测试结果转成报告 / 出报告 / 生成 HTML 报告"时；
- 用户是供应商/第三方，跑完测试想把 raw JSON 交付成规范化报告时。

## 2. 数据格式（脚本自动兼容三种）

| 场景 | 结构 |
|------|------|
| pytest 会话目录 | 目录下 `*_results.json`，每个文件形如 `{"endpoint","model","model_scope","results":[...], "pending":[...]}` |
| 单文件会话 | 顶层含 `"results"` 数组的对象 |
| 平铺用例 | 本身就是用例 `case` 数组，或含 `"cases"` 键的对象 |

每条用例字段：`no`(编号) / `name`(名称) / `cat`(分类) / `pri`(优先级) / `ok`(`true`=通过,`false`=失败, 其余=跳过) / `detail`(断言判断/失败原因) / `dur_ms`(耗时) / `http[]`(HTTP交互: method/url/status/req_headers/req_body/resp_headers/resp_body/note/time, 鉴权已脱敏) / `extra`(附加数据: text/table)。

## 3. 执行步骤（MUST 按序）

1. **确认数据源路径**：向用户确认结果目录或 JSON 文件路径。若用户只给了目录，脚本会自动收集目录下所有 `*_results.json`。
2. **运行生成脚本**（零第三方依赖，Python 3.10+，用托管 python 运行）：
   ```bash
   python <skill目录>/scripts/build_report.py \
       --results "<结果目录或json>" \
       --out "<输出.html>" \
       --title "模型上线测试报告"
   ```
   `--results` 三种用法均可：目录 / 单个 json / 逗号分隔多个 json。
   `--out` 缺省为 `<结果目录>/model_test_report.html`。
   `--title` 缺省取数据 meta.title 或 "模型测试报告"。
3. **校验产出**：脚本打印"单 HTML 报告已生成: <绝对路径> (用例 N 条)"即为成功；退出码 0。出错会打印"加载结果失败: ..."。
4. **交付**：用 present_files 把生成的 `.html` 打开给用户预览（会自动在预览面板展示，可作为 Artifact 卡片）。报告为单文件，可发给供应商/客户离线打开。

## 4. 进阶参数

- **自定义模块分组**：默认按用例编号前缀分组（`F-/G-`→功能, `SEC-`→安全, `CP-`→兼容, `P-`→性能, `S-`→稳定性, `A-`→精度, `MM-`→多模态）。如需追加你的分组规则：
  ```bash
  python build_report.py -r <dir> --group "QA-:qa:质量测试"
  # 多个分隔规则: --group "QA-:qa:质量" --group "RR-:reasoning:推理"
  ```

## 5. 常见问题

- **报"未找到任何结果 JSON"**：检查 `--results` 路径；目录下 JSON 命名若非 `*_results.json`，脚本会自动兜底收集目录内任意 `.json`。
- **报告用例为 0**：结果 JSON 里没有 `results`/`cases` 数组，且文件也不是 `no`/`name` 形式的单条用例。请核对数据格式（见第 2 节）。
- **字段显示为"-"**：表示原始数据未提供该字段（如没记 `dur_ms`）。
- **鉴权安全**：报告渲染的是已脱敏的请求/响应数据；若原始 JSON 含明文 key，生成前应提示用户核对，避免把密钥外发给供应商。

## 6. Skill 自检 / 供应商验收清单

交付 HTML 后，与用户确认报告是否包含：
- [ ] 顶部环境信息（端点 / 模型 / 模型类型 / 报告时间）
- [ ] 总览统计卡：用例总数 / 通过 / 未通过 / 跳过 / 通过率 / 总耗时
- [ ] 模块统计进度条 + 未通过用例速览
- [ ] 左侧模块分类用例树（可按状态过滤、按编号/名称/明细搜索）
- [ ] 点开任一用例可看：断言判断 + 请求数据 / 响应数据（HTTP 交互）+ 附加数据
- [ ] 单文件、离线可开、可分享
