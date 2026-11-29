from cgi_pipeline.core.asset_info_schema import compare, make_empty_info, make_mesh_entry
from cgi_pipeline.core.compare_result_io import summarize_compare_outcomes


def test_issue_count_excludes_meshes_that_match_within_tolerance():
    source = make_empty_info()
    source["meshes"]["|Group|cache|body|bodyShape"] = make_mesh_entry(
        3, [0, 0, 0, 1, 0, 0, 0, 1, 0]
    )
    target = make_empty_info()
    target["meshes"]["|Group|Geometry|cache|body|bodyShape"] = make_mesh_entry(
        3, [0.001, 0, 0, 1.001, 0, 0, 0.001, 1, 0]
    )
    profile = {"classification": {"precision_exact": 0.0001, "precision_loose": 0.005}}

    result = compare(source, target, profile=profile)

    assert [pair["actionability"] for pair in result["paired"]] == ["ORIG_INJECT"]
    assert result["total_issues"] == summarize_compare_outcomes(result)["blocking"] == 0


def test_issue_count_keeps_meshes_that_exist_on_only_one_side():
    source = make_empty_info()
    source["meshes"]["|Group|cache|body|bodyShape"] = make_mesh_entry(
        3, [0, 0, 0, 1, 0, 0, 0, 1, 0]
    )

    result = compare(source, make_empty_info())

    assert len(result["only_a"]) == 1
    assert result["total_issues"] == summarize_compare_outcomes(result)["blocking"] == 1
