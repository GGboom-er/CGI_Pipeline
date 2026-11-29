def uv_count(shape, uv_set):
    import maya.api.OpenMaya as om
    selected = om.MSelectionList()
    selected.add(shape)
    return om.MFnMesh(selected.getDagPath(0)).numUVs(uv_set)
