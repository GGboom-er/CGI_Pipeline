"""Run Maya 2025 Optimize Scene Size steps and return their actual changes."""

from time import perf_counter

# Maya's execution order in performCleanUpScene(), independent of its UI layout.
STEPS = (
    ("invalid_nurbs", True, (
        'deleteInvalidNurbs(0)',
        'deleteUnusedCommon_Multi({"stitchSrf","rebuildSurface","insertKnotSurface","avgNurbsSurfacePoints"}, 0, (uiRes("m_cleanUpScene.kRemovingInvalid")))')),
    ("unused_nurbs_curves", True, (
        'deleteUnusedInUnusedHierarchy("nurbsCurve", 0, (uiRes("m_cleanUpScene.kDeletingUnusedNurbsCurves")))',)),
    ("unused_nurbs_surfaces", True, ('deleteUnusedNurbsSurfaces()',)),
    ("unused_locators", True, ('deleteUnusedLocators()',)),
    ("unused_constraints", True, ('deleteUnusedConstraints()',)),
    ("unused_pair_blends", True, ('deleteUnusedPairBlends()',)),
    ("unused_deformers", True, ('deleteUnusedDeformers()',)),
    ("unused_skin_influences", True, ('removeAllUnusedSkinInfs()',)),
    ("unused_expressions", True, ('deleteUnusedExpressions()',)),
    ("unused_group_ids", True, (
        'deleteUnusedCommon("groupId", 0, (uiRes("m_cleanUpScene.kDeletingUnusedGroupIDNodes")))',)),
    ("unused_animation_curves", True, (
        'deleteUnusedCommon("animCurve", 0, (uiRes("m_cleanUpScene.kDeletingUnusedAnimationCurves")))',)),
    ("unused_animation_clips", True, ('deleteUnusedTrax("clips")',)),
    ("unused_animation_poses", True, ('deleteUnusedTrax("poses")',)),
    ("unused_snapshots", True, (
        'deleteUnusedCommon("snapshot", 1, (uiRes("m_cleanUpScene.kDeletingUnusedSnapshotNodes")))',)),
    ("unused_unit_conversions", True, (
        'deleteUnusedCommon_Multi({"unitConversion","timeToUnitConversion","unitToTimeConversion"}, 1, (uiRes("m_cleanUpScene.kDeletingUnusedUnitConversionNodes")))',)),
    ("unused_rendering_nodes", True, ('MLdeleteUnused()',)),
    ("cached_datablocks", True, ()),
    ("empty_transforms", False, ('deleteEmptyGroups()',)),
    ("empty_display_layers", True, ('deleteEmptyLayers("Display")',)),
    ("empty_render_layers", True, ('deleteEmptyLayers("Render")',)),
    ("empty_sets", True, ('deleteUnusedSets()',)),
    ("empty_partitions", False, (
        'deleteUnusedCommon("partition", 0, (uiRes("m_cleanUpScene.kDeletingEmptyPartitions")))',)),
    ("unused_referenced_items", True, ('RNdeleteUnused()',)),
    ("unused_brushes", True, ('deleteUnusedBrushes()',)),
    ("unknown_nodes", True, ('deleteUnknownNodes()',)),
    ("duplicate_shading_networks", False, ('removeDuplicateShadingNetworks(0)',)),
)
NAME_LIMIT = 20


def _uuid(om, obj):
    return om.MFnDependencyNode(obj).uuid().asString()


def _nodes(om):
    nodes = {}
    it = om.MItDependencyNodes()
    while not it.isDone():
        obj = it.thisNode()
        fn = om.MFnDependencyNode(obj)
        if obj.hasFn(om.MFn.kDagNode):
            name = om.MFnDagNode(obj).fullPathName()
        else:
            name = fn.name()
        if name and name != "|":
            nodes[fn.uuid().asString()] = name
        it.next()
    return nodes


def _influences(om, oma):
    values = {}
    it = om.MItDependencyNodes(om.MFn.kSkinClusterFilter)
    while not it.isDone():
        obj = it.thisNode()
        skin = oma.MFnSkinCluster(obj)
        skin_id = _uuid(om, obj)
        for influence in skin.influenceObjects():
            key = (skin_id, _uuid(om, influence.node()))
            values[key] = f"{skin.name()} → {influence.fullPathName()}"
        it.next()
    return values


# Real optionVars and factory defaults from Maya 2025 cleanUpScene.mel.
OPTION_VARS = {
    "invalid_nurbs": ("nurbsSrfOption", True),
    "unused_nurbs_curves": ("nurbsCrvOption", False),
    "unused_nurbs_surfaces": ("unusedNurbsSrfOption", False),
    "unused_locators": ("locatorOption", False),
    "unused_constraints": ("ptConOption", True),
    "unused_pair_blends": ("pbOption", True),
    "unused_deformers": ("deformerOption", True),
    "unused_skin_influences": ("unusedSkinInfsOption", True),
    "unused_expressions": ("expressionOption", False),
    "unused_group_ids": ("groupIDnOption", True),
    "unused_animation_curves": ("animationCurveOption", True),
    "unused_animation_clips": ("clipOption", False),
    "unused_animation_poses": ("poseOption", False),
    "unused_snapshots": ("snapshotOption", True),
    "unused_unit_conversions": ("unitConversionOption", True),
    "unused_rendering_nodes": ("shaderOption", True),
    "cached_datablocks": ("cachedOption", False),
    "empty_transforms": ("transformOption", True),
    "empty_display_layers": ("displayLayerOption", True),
    "empty_render_layers": ("renderLayerOption", True),
    "empty_sets": ("setsOption", True),
    "empty_partitions": ("partitionOption", False),
    "unused_referenced_items": ("referencedOption", True),
    "unused_brushes": ("brushOption", True),
    "unknown_nodes": ("unknownNodesOption", False),
    "duplicate_shading_networks": ("shadingNetworksOption", False),
}


def _option_enabled(cmds, option, default):
    if cmds.optionVar(exists=option):
        return bool(cmds.optionVar(query=option))
    return default


def _selection(cmds, profile, empty_transforms):
    if profile == "rig_update":
        selected = {name for name, enabled, _ in STEPS if enabled}
    else:
        selected = {name for name, (option, default) in OPTION_VARS.items()
                    if _option_enabled(cmds, option, default)}
    if empty_transforms is True:
        selected.add("empty_transforms")
    elif empty_transforms is False:
        selected.discard("empty_transforms")
    return selected


def selected_categories(profile, empty_transforms):
    """Describe selection without executing or initializing Maya preferences."""
    from maya import cmds

    selected = _selection(cmds, profile, empty_transforms)
    return [{"category": name, "selected": name in selected} for name, _, _ in STEPS]


def _user_steps(cmds, mel):
    # Master has always honored registered user cleanup procedures and then run
    # the legacy extra material cleanup; the binding-update profile is native-only.
    mel.eval("cleanUp_RegisterUserCleanUps()")
    for i in range(mel.eval("userCleanUp_GetNumCleanUps()")):
        option = mel.eval(f"userCleanUp_GetOptionVarName({i})")
        default = bool(mel.eval(f"userCleanUp_GetDefaultValue({i})"))
        command = mel.eval(f"userCleanUp_GetCommand({i})")
        yield option, _option_enabled(cmds, option, default), (command,)
    yield "extra_unused_rendering_nodes", True, ("MLdeleteUnused()",)


def _result_row(name, unit, selected):
    return {
        "category": name,
        "status": "completed" if selected else "skipped",
        "unit": unit,
        "count": 0 if selected else None,
        "maya_reported_count": None,
        "first_20_names": [],
        "more_names": 0,
        "errors": [],
        "elapsed_ms": 0,
    }


def _remove_cached_data(cmds, nodes, errors):
    # Autodesk documents both the all-nodes and per-node forms of clearCache.
    # The per-node form exposes which datablocks actually contributed to the total.
    cleared = {}
    for name in sorted(set(nodes.values())):
        try:
            count = cmds.clearCache(name)
        except RuntimeError as err:
            errors.append(f"{name}: {err}")
            continue
        if count:
            cleared[name] = count
    return cleared


def _run_operations(mel, commands, errors):
    counts = []
    for command in commands:
        try:
            count = mel.eval(command)
        except RuntimeError as err:
            errors.append(str(err))
        else:
            if isinstance(count, int):
                counts.append(count)
    return sum(counts) if len(counts) == len(commands) else None


def _restore_selection(cmds, om, selection):
    valid = om.MSelectionList()
    for item in selection:
        if cmds.objExists(item):
            valid.add(item)
    om.MGlobal.setActiveSelectionList(valid)


def run_native_cleanup(profile, empty_transforms):
    """Run each selected built-in procedure directly and snapshot its effects."""
    from maya import cmds, mel
    from maya.api import OpenMaya as om, OpenMayaAnim as oma

    selected = _selection(cmds, profile, empty_transforms)
    steps = [(name, name in selected, commands) for name, _, commands in STEPS]
    selection = om.MGlobal.getActiveSelectionList().getSelectionStrings()
    mel.eval('source "cleanUpScene.mel"')
    if profile == "master":
        steps.extend(_user_steps(cmds, mel))
    prior_progress = mel.eval("cleanUp_ShouldReportProgress()")
    mel.eval("cleanUp_EnableProgressReporting(0)")

    rows = []
    inventory = {}
    try:
        nodes = _nodes(om)
        for name, active, commands in steps:
            is_cache = name == "cached_datablocks"
            is_skin = name == "unused_skin_influences"
            unit = "datablocks" if is_cache else "influences" if is_skin else "nodes"
            row = _result_row(name, unit, active)
            rows.append(row)
            if not active:
                continue

            started = perf_counter()
            if is_cache:
                caches = _remove_cached_data(cmds, nodes, row["errors"])
                row["count"] = row["maya_reported_count"] = sum(caches.values())
                names = list(caches)
                inventory[name] = {"datablocks": caches}
            else:
                influences = _influences(om, oma) if is_skin else None
                row["maya_reported_count"] = _run_operations(mel, commands, row["errors"])
                remaining = _nodes(om)
                removed_nodes = sorted(nodes[key] for key in nodes.keys() - remaining.keys())
                nodes = remaining
                if is_skin:
                    remaining_influences = _influences(om, oma)
                    names = sorted(influences[key] for key in influences.keys() - remaining_influences.keys())
                    inventory[name] = {"removed": names, "additional_nodes": removed_nodes}
                    if removed_nodes:
                        row["additional_node_count"] = len(removed_nodes)
                        row["additional_node_first_20_names"] = removed_nodes[:NAME_LIMIT]
                else:
                    names = removed_nodes
                    inventory[name] = {"removed": names}
                row["count"] = len(names)

            row["first_20_names"] = names[:NAME_LIMIT]
            row["more_names"] = max(0, len(names) - NAME_LIMIT)
            row["elapsed_ms"] = round((perf_counter() - started) * 1000, 2)
            if row["errors"]:
                row["status"] = "partial"
    finally:
        try:
            mel.eval(f"cleanUp_EnableProgressReporting({int(prior_progress)})")
        finally:
            _restore_selection(cmds, om, selection)

    return rows, inventory
