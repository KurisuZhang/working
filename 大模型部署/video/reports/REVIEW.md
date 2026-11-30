# 本地部署包复核记录

范围：非Git空目录实现，用户明确先不连接服务器；未运行服务器安装或下载权重。

独立审查执行：9项unittest、Shell语法、systemd render、GPU0/7 dry-run、保护性拒绝命令；检查工作流有效文本输入与视频参考连线。发现3个Important和1个API类型校验问题。

## 修正

| 发现 | 实际修正 | 回归证据 |
|---|---|---|
| Conda按名称创建可能落到其他目录 | 独立create_environment.sh，显式--prefix；后续绝对路径激活 | 模拟外部Conda目录配置，实际运行helper，检查环境文件只创建在目标prefix |
| API收据可覆盖旧任务或输入图 | POST前独占创建；同路径/既有目标拒绝；网络异常保留unknown状态 | 真实临时文件保持不变；新收据保留同实例与prompt_id |
| 模型检查只看最大offset | 验证dtype/shape、数据长度、连续无重叠区间、头对象 | 大shape配短payload、重叠、未知dtype、非对象头全部拒绝 |
| API错误类型出现traceback | 提交前验证对象、class_type字符串、inputs对象 | UI图、数组、null和错误节点类型均给ValueError |

以上回归先失败后通过，最终13项单元测试通过。结构校验和完整权重哈希不同，不证明模型数值质量或GPU算子兼容。

## 暂缓判断的部分

Ubuntu安装、真实ComfyUI注册和界面加载、GPU推理、人物替换质量、八卡容量、离线生成及FFmpeg执行均为未执行项。文档与验收清单保留这些限制。本地环境无FFmpeg/FFprobe，因此媒体脚本只做语法和命令审阅。

最终回归由主实现者运行；未声称第二次独立审查。工作流原件哈希和学习图连线报告在static-validation.json。
