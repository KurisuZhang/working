# 固定来源与归档说明

四份原图保存在 `workflows/upstream/`，未修改。学习副本在 `workflows/learning/`。

| 文件 | 固定下载来源 | SHA256 |
|---|---|---|
| `workflows/upstream/01_h3_t2v.json` | [原始文件](https://raw.githubusercontent.com/Comfy-Org/workflow_templates/7d8ed32f0bf6b8d52129976535422d6f518fe463/templates/video_minimax_h3_t2v.json) | `8a5eb23b0dd2df9e99b6f7af9684e770f188feca820d241364b729e01dedf3b6` |
| `workflows/upstream/02_h3_i2v.json` | [原始文件](https://raw.githubusercontent.com/Comfy-Org/workflow_templates/7d8ed32f0bf6b8d52129976535422d6f518fe463/templates/video_minimax_h3_i2v.json) | `34ee39544808fd3b0dc8de9df082940d4d41c3771beb80d3988c1ea5531cec0d` |
| `workflows/upstream/03_h3_r2v.json` | [原始文件](https://raw.githubusercontent.com/Comfy-Org/workflow_templates/7d8ed32f0bf6b8d52129976535422d6f518fe463/templates/video_minimax_h3_r2v.json) | `afeea99e9fd5a1456df348e0573e289c1243f2f28546fc95c1c963f808d61ddb` |
| `workflows/upstream/04_bfs_character_swap_v1.1.json` | [原始文件](https://huggingface.co/Alissonerdx/Minimax-H3-ComfyUI/resolve/37d7d8b302ec4168ff30467c900c588db253cad9/workflows/minimax_h3_character_swap_workflow_native_nodes_v1.1.json) | `cb674118f2f328d65204d7af8c437e0ef665a46a7bd9f7132c69b77e9aca90ec` |

## 版本和文档

- [ComfyUI v0.42.1](https://github.com/Comfy-Org/ComfyUI/tree/v0.42.1)：要求配套 frontend 1.55.18、workflow-templates 0.11.89。
- 官方模板固定commit：`7d8ed32f0bf6b8d52129976535422d6f518fe463`。
- [H3官方Comfy教程](https://docs.comfy.org/tutorials/video/minimax/minimax-h3-native)
- [H3模型仓库](https://huggingface.co/Comfy-Org/MiniMax-H3/tree/e5eb578a89295337b8ff433a035929ce0279e0b6)
- [作者人物替换配方](https://huggingface.co/Alissonerdx/Minimax-H3-ComfyUI/blob/37d7d8b302ec4168ff30467c900c588db253cad9/docs/character-swap.md)：随包保存说明快照。
- [NVIDIA CUDA兼容表](https://docs.nvidia.com/deploy/cuda-compatibility/minor-version-compatibility.html)

## 学习图的修改

- T2V：简化prompt、5秒、Seed123456、Turbo关闭、中文节点标题。
- I2V：上传占位改为input.png，通用小幅运动prompt，移除不参与执行的示例辅助节点。
- 原生人物参考：在固定R2V中保留一张人物图，新增LoadVideo与GetVideoComponents连入ref_video_0；替换真正连接的文本prompt，原片需24fps/124帧。
- 多图参考（2026-10-27补充）：单独保存为`04_h3_multi_image_reference.json`；在同一固定R2V模板上新增第三张LoadImage并连接ref_image_2，补下一个空图片端口，重写有效Prompt及中文说明。保留Ref2VA、20步基础采样与解码链路，关闭Turbo，不增加源视频或第三方节点。该补充图不由当前build-learning命令重新生成。
- 新增中文说明，保留生成模型、专用编码器、VAE、基础采样与解码链路。
- 不修改、不简化社区原图；该图的完整依赖多于原计划中的三扩展。

## 许可

官方模板使用MIT并随包保留许可。社区图、社区LoRA、基础模型、作者文档分别按其资产条款处理，不能把某个LoRA许可泛化到整个仓库。`licenses/`与`config/notices.json`保留文本、URL和哈希。

这些链接是来源和学习资料，不表示已在6000D上生成实测通过。

## 社区节点来源补充与元数据纠正

| 图中节点/标识 | 核对后的来源 |
|---|---|
| KJ辅助节点 | [ComfyUI-KJNodes](https://github.com/kijai/ComfyUI-KJNodes) |
| VHS视频节点 | [VideoHelperSuite](https://github.com/Kosinkadink/ComfyUI-VideoHelperSuite) |
| MinimaxH3LatentUpscaler3D | [H3 Latent Upscaler](https://github.com/LBH-123-AI/Comfyui_Minimax_h3_latent_Upscaler) |
| BiRefNetRMBG / comfyui-rmbg | [ComfyUI-RMBG](https://github.com/1038lab/ComfyUI-RMBG) |
| SolAttnPatch（原图bypass） | [ComfyUI-SolAttn_triton](https://github.com/kijai/ComfyUI-SolAttn_triton) |
| MiniMaxLowVRAMAttention（原图bypass） | 当前由[KJNodes的minimax_nodes.py](https://github.com/kijai/ComfyUI-KJNodes/blob/main/nodes/minimax_nodes.py)提供，不能仅据旧CNR标识安装归档Fearnworks仓库 |

最后一项原图序列化元数据标为comfyui_fearnworksnodes，但旧仓库的节点映射不包含该H3节点。库存报告保留原始标记以便追溯；真实服务器以`/object_info/MiniMaxLowVRAMAttention`及启动注册结果为准。这里是来源核查，尚未验证这些扩展的具体版本兼容性；不能直接对全套扩展执行盲目最新安装。
