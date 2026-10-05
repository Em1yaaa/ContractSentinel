"""ContractSentinel · 桌面合同风险监控组件。

模块划分（对应 docs/02 的架构分层）：
  winapi    —— Win32 薄封装（窗口、DWM 边界、进程、客户区）
  dpi       —— DPI/缩放自感知与坐标换算（可手动覆盖）
  capture   —— 屏幕采集（GDI BitBlt / PrintWindow；WGC 见后续里程碑）
  uia       —— UI Automation 文本与屏幕矩形
  overlay   —— PySide6 透明置顶覆盖层
"""

__version__ = "0.0.1-m0"
__all__ = ["__version__"]
