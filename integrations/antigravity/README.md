# Freefall 的 Antigravity 适配器（v3）

本分支在上游源码之外提供优化版 [macOS 适配器](antigravity.py)（v3）。它通过标准输入输出提供 MCP 工具，让 Antigravity 负责决策，让 Freefall 提供指定应用的画面与控件信息。后台模式由适配器将输入事件发到目标窗口，不抢焦点。

## 接入

1. 安装 [Freefall 0.3.0](https://github.com/walidboulanouar/freefall/releases/tag/v0.3.0) 并在 macOS 中确认所需的辅助功能和录屏权限。适配器使用应用自带的 Python 环境，无需改动应用包。
2. 将下方的 `freefall` 条目合并到 Antigravity 的 `mcpServers` 中，把示例脚本路径换成这份仓库中的绝对路径（保留其他服务配置）。
3. 重新加载 MCP。打开 Freefall，在 Settings → Privacy 选择单应用私密模式，选定要操作的应用并使用 Background 模式。一个进程可能包含多个窗口，使用前核对共享范围。

```json
{
  "mcpServers": {
    "freefall": {
      "command": "/Applications/Freefall.app/Contents/Resources/brain/python/bin/python3.13",
      "args": ["-I", "-B", "/absolute/path/to/freefall/integrations/antigravity/antigravity.py"],
      "tools": {
        "freefall_observe": { "eager": true },
        "freefall_step": { "eager": true },
        "freefall_act": { "eager": true }
      }
    }
  }
}
```

## v3 主要优化

- **100px JPEG 坐标标尺与 `crop` 局部放大**：附带截图时自动叠加半透明 100px 网格与高对比度像素刻度标签；支持 `crop=[x, y, w, h]` 局部放大（50px 细网格，标尺仍对应全图坐标），并加入跨页首帧防滞后保护。
- **轻量探活与按需附图**：热路径纯文本 `freefall_observe` 跳过完整 JPEG 传输；自动附图覆盖 `<canvas>`、大尺寸 `AXImage`、SVG/图表/地图等视觉表面。
- **滚动进度与多窗口锁定**：在单次 AX 遍历中返回垂直滚动进度 `scroll: {y, max, pct}`；多窗口时返回 `windows` 列表并支持 `window_title` 锁定目标窗口。
- **富文本覆盖替换与拖拽加固**：新增 `replace "文本"` / `replace #N "文本"` 指令并兼容 `contenteditable` 富文本与中文输入；拖拽加入起手微动与落点驻留，兼容 Pointer Events、滑块与滚动条拖动。

## 操作和核验

先调用 `freefall_observe()` 核对目标，根据返回的控件编号 `#N`、页面文字、`scroll` 进度或 JPEG 坐标组织动作。用 `freefall_step(lines=[...])` 合并最多 20 条低风险动作。默认 `include_image="auto"` 按需附图，确实需要检查像素时指定 `"always"`。

以实际页面文字、控件状态或画面核验结果，事件已派发不代表页面操作成功。HTML5 原生拖放（`draggable="true"`）在 macOS 纯后台模式下受系统模态拖拽会话限制无法触发 `drop`，需改用其他方式。目标不明或操作可能产生外部影响时，先确认状态和授权，避免重复提交。仅向可信客户端开放此服务，客户端及其模型可能接收目标应用的文字和截图。
