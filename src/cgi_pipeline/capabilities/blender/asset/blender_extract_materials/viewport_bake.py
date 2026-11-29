"""Retired preview baking entry point. Rig exchange only uses published textures."""


def bake(*args, **kwargs):
    raise RuntimeError('绑定阶段禁止生成贴图。请提供已发布的源贴图，或使用 Maya 可迁移的材质节点。')
