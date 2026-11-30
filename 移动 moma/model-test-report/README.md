# 模型测试报告生成 Skill（开发商/供应商交付包）

把模型 API 上线测试的**结果 JSON** 一键转成一份**可读、可离线打开、可分享**的单文件 HTML 测试报告。报告包含：总览统计（通过率/模块进度条/失败速览）→ 模块分类用例树（过滤/搜索）→ 每条例用例的断言判断 / 请求数据 / 响应数据 / 附加数据。

## 一、文件结构

```
model-test-report/
├── SKILL.md                  # Skill 说明（含数据格式、参数、验收清单）
└── scripts/
    └── build_report.py       # 生成脚本（零第三方依赖，仅需 Python 3.10+）
```

## 二、快速上手（一条命令）

```bash
# 用「结果目录」（自动收集目录内所有 *_results.json）
python scripts/build_report.py -r <结果目录> -o report.html --title "模型上线测试报告"

# 用「单个 JSON」或「逗号分隔多个 JSON」
python scripts/build_report.py -r result1.json -o report.html
python scripts/build_report.py -r result1.json,result2.json -o report.html
```

生成成功后终端会打印：`单 HTML 报告已生成: <绝对路径> (用例 N 条)`
双击生成的 `report.html` 即可在浏览器查看，单文件可离线打开、可直接转发。

## 三、参数说明

| 参数 | 必填 | 说明 |
|------|------|------|
| `-r / --results` | ✔ | 结果来源：目录 / 单个 json / 逗号分隔多个 json |
| `-o / --out` | | 输出 HTML 路径；缺省为 `<结果目录>/model_test_report.html` |
| `--title` | | 报告标题；缺省取数据 meta.title 或“模型测试报告” |
| `--group` | | 追加自定义分组规则，如 `--group "QA-:qa:质量测试"`（可多次） |

## 四、输入数据格式（三种自动兼容）

1. **pytest 会话目录**：目录下 `*_results.json`，每个文件形如 `{"endpoint","model","model_scope","results":[...],"pending":[...]}`
2. **单文件会话**：顶层含 `"results"` 数组的对象
3. **平铺用例**：本身就是用例数组，或含 `"cases"` 键的对象

每条用例字段：`no`(编号) / `name`(名称) / `cat`(分类) / `pri`(优先级) /
`ok`(`true`=通过, `false`=失败, 其余=跳过) / `detail`(断言判断/失败原因) /
`dur_ms`(耗时) / `http[]`(HTTP交互: method/url/status/req_headers/req_body/
resp_headers/resp_body/note/time) / `extra`(附加数据: text/table)

## 五、安全提示（务必阅读）

报告渲染的是**请求/响应数据**。外发报告前请确认：
- 鉴权字段（如 `Authorization`）已在数据源端掩码为 `******`，不要明文外发密钥；
- 若原始 JSON 含内部端点、内部环境标识头、内部模型名等敏感信息，请先脱敏或仅对可信对象交付；
- 本报告生成脚本本身不硬编码任何密钥/地址，安全性与你输入的数据一致。

## 六、供应商验收清单

- [ ] 顶部环境信息（端点 / 模型 / 模型类型 / 报告时间）
- [ ] 总览统计卡（总数 / 通过 / 未通过 / 跳过 / 通过率 / 总耗时）
- [ ] 模块统计进度条 + 未通过用例速览
- [ ] 模块分类用例树（状态过滤 + 编号/名称/明细搜索）
- [ ] 点开用例可见：断言判断 + 请求/响应数据 + 附加数据
- [ ] 单文件、离线可开、可分享
