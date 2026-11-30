# 多张图片 + Prompt 引用 → 生成视频

这是你2026-10-27提出的用法：上传图片1、图片2、图片3，在同一段Prompt中分别引用，生成一段视频。对应H3的 **R2V / Ref2VA多图参考**模式。

`02_h3_i2v.json`用于首帧/尾帧控制；多图参考请导入新整理的[三图学习版](../workflows/learning/04_h3_multi_image_reference.json)。原始[官方R2V图](../workflows/upstream/03_h3_r2v.json)默认接两张图，可用于对照。两份上游原件均未修改。

## 直接操作

1. 按[运维手册方式 B](OPERATIONS.md#方式-b回环监听--ssh-隧道)接通当前堡垒机隧道，在自己电脑浏览器打开 `http://127.0.0.1:18188`。能直接访问内网并使用方式 A 监听时，才用 `http://10.157.64.11:8188`。
2. 按Ctrl+O（Mac：Cmd+O），导入 `04_h3_multi_image_reference.json`。全选节点后按 `.` 适配画布。
3. 分别在“01 上传图片1”“02 上传图片2”“03 上传图片3”点击上传，确认三个预览都已换成自己的图片。默认的 `reference_1.png` 等只是占位名称，不是随包附送的素材。
4. 找到“04 填写Prompt”，根据图片内容修改描述。该文本框已经连入生成节点；不要在其他未参与输入的文本框填写。
5. 第一轮保留5秒、16:9、0.4MP、Seed123456、Turbo关闭、基础20步。确认生成模型为 `minimax_h3_ref2va_pruned_int8_convrot.safetensors`，然后点击一次Run。
6. 等“06 输出视频”出现预览，播放并下载MP4；另存自己的工作流JSON。

这份图仅用了固定官方模板中的ComfyUI核心节点，不需要人物替换扩展，也不需要输入源视频。七文件基础下载清单已包含它使用的权重；如果文件缺失，仍需下载，不能只导入JSON。图保留原版可选Turbo分支及其Ref2V 4步LoRA，首轮不启用。

## 图片编号如何对应

| 入口 | 生成节点端口 | Prompt引用 | 随图示例角色 |
|---|---|---|---|
| 图片1 | `ref_image_0` | `<Picture 1>` | 人物 |
| 图片2 | `ref_image_1` | `<Picture 2>` | 商品或道具 |
| 图片3 | `ref_image_2` | `<Picture 3>` | 场景 |

完整端口名在JSON中形如 `ref_images.ref_image_0`。编号按实际连接的参考图顺序确定，不看文件名，也不看画布摆放位置。保持端口连续连接，不要跳号；减少图片时同时删除Prompt中不再存在的引用。`<Picture 1>`要保留英文Picture、空格与半角尖括号，不要只写“图片1”。[官方引用规则](https://docs.comfy.org/tutorials/video/minimax/minimax-h3-native#prompting-tips-2)

人物、商品、场景只是初始示例。可以改为两个人物加场景、同一人物的多个角度、同一商品的多个视角等；角色改变后同步改Prompt，避免让文字要求与图片冲突。

## 随图Prompt是什么意思

图内已经填写一个英文示例，沿用官方参考提示词指南的六段结构：`subject_definitions`、`summary`、`retention_analysis`、`detailed_description`、`overall_soundscape`、`non_diegetic_music`。你可以先保留结构，仅替换各段里的内容。[官方提示词指南](https://github.com/MiniMax-AI/MiniMax-H3/blob/main/skills/h3-prompt-writing/references/ref-en.txt)

该示例的中文含义是：

> 图片1提供人物的脸、发型和服装，图片2提供商品的形状、颜色和外观，图片3提供场景、光线和色调。人物站在该场景中，双手在胸前展示商品，缓慢把商品转向镜头，然后微笑。镜头轻微推进，单一连续镜头，保留自然环境声，无字幕、对白或配乐。

不要照搬“人物拿商品”去生成不包含这些内容的素材。比如图片1和图片2分别是两个人，可以在 `subject_definitions` 定义两个Subject，分别指向两个Picture，再在 `detailed_description` 描述二人的动作与位置。`<Subject N>`是提示词中定义的内容角色，不是新增图片输入。

## 超过三张、或只用两张

H3 Ref2VA支持最多9张参考图片，当前固定版本的核心节点也有该上限。[模型说明](https://github.com/MiniMax-AI/MiniMax-H3)、[ComfyUI v0.42.1节点定义](https://github.com/Comfy-Org/ComfyUI/blob/v0.42.1/comfy_extras/nodes_minimax_h3.py)

- 加第4张：双击空白处搜索并添加 `Load Image`，把它的 `IMAGE` 输出接到多图参考生成节点的空 `ref_image_3` 输入；Prompt使用 `<Picture 4>`。接上后继续使用下一个自动增长的空图片端口，最多到 `ref_image_8` 对应 `<Picture 9>`。不要接到 `ref_video_0`。
- 只用两张：删除第三个Load Image节点，检查第三条图片连线也已移除，把Prompt中图片3及其相关角色描述一起删除或改写。未连接的空参考端口无需填图。

## 参考图与时间控制的区别

三张参考图会共同影响内容生成，不会自动变成“先播放图片1，再播放图片2，最后播放图片3”。你可以通过Prompt指定故事顺序或镜头，但不能把它视为精确的时间点控制。如果要在指定帧或秒数出现某个画面，需要另用多关键帧/Guide控制工作流。

先用三张相关、清晰、内容简单的图片测试；增加图片数量可能增加显存和计算开销，也可能引入互相冲突的参考要求。每次明确哪张图决定人物、道具、场景或风格，再逐步复杂化。

## 当前验证范围

本三图版基于配套模板commit `7d8ed32f0bf6b8d52129976535422d6f518fe463` 的R2V图整理，三个图片入口均已连接。检查覆盖原件SHA256、节点与连线引用、图片顺序、实际Prompt输入、模型和基础采样链路；记录见[检查报告](../reports/multi-image-validation.json)。尚未在你的ComfyUI界面导入或GPU生成验收，也不能承诺人物、商品或背景完全一致。之前网页可访问的记录不能替代这份图的生成验收。
