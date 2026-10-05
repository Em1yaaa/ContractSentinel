"""视觉识别层：把"屏幕上的像素"变成"带坐标的文本 + 风险判定"。

对应 docs/02 §4.3 的 P1 / P2：
  P1  ocr.py     —— RapidOCR（ONNX, CPU）行级识别，输出文本 + 行框 + 置信度
  P2  vlm.py     —— 视觉大模型（OpenAI 兼容）结构化风险判定
      prompts.py —— 判定契约与提示词（字段与 ContractMind 的 RiskItem 对齐）
      locate.py  —— 把模型的 evidence 文本 / bbox_2d 映射回屏幕物理像素矩形
"""

__all__ = ["ocr", "vlm", "prompts", "locate"]
