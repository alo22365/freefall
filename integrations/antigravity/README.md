# Freefall 的 Antigravity 适配器

本分支在上游源码之外提供 [macOS 适配器](antigravity.py)。它通过标准输入输出提供 MCP 工具，让 Antigravity 负责决策，让 Freefall 提供指定应用的画面。后台模式由适配器将输入事件发到目标窗口。

## 接入

1. 安装 [Freefall 0.3.0](https://github.com/walidboulanouar/freefall/releases/tag/v0.3.0) 并在 macOS 中确认所需的辅助功能和录屏权限。适配器使用应用自带的 Python 环境，无需改动应用包。
2. 将下方的 `freefall` 条目合并到 Antigravity 的 `mcpServers` 中，把示例脚本路径换成这份仓库中的绝对路径。保留其他服务配置。
3. 重新加载 MCP。打开 Freefall，在 Settings → Privacy 选择单应用私密模式，选定要操作的应用并使用 Background 模式。一个进程可能包含多个窗口，使用前核对共享范围。

```json
{
  "mcpServers": {
    "freefall": {
      "command": "/Applications/Freefall.app/Contents/Resources/brain/python/bin/python3.13",
      "args": ["-I", "-B", "/absolute/path/to/freefall/integrations/antigravity/antigravity.py"]
    }
  }
}
```

## 操作和核验

先调用 `freefall_observe()` 核对目标，根据返回的控件编号或 JPEG 局部坐标组织动作。用 `freefall_step(lines=[...])` 合并最多 20 条低风险动作。默认 `include_image="auto"` 按需附图，确实需要检查像素时指定 `"always"`。

以实际页面文字、控件状态或画面核验结果。事件已派发不代表页面操作成功。目标不明或操作可能产生外部影响时，先确认状态和授权，避免重复提交。仅向可信客户端开放此服务，客户端及其模型可能接收目标应用的文字和截图。
