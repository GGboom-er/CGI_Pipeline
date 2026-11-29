import time

from cgi_pipeline.contracts import make_api_receipt


def snapshot_sets(snapshot):
    if snapshot.get('truncated'):
        raise ValueError('Cannot compare a truncated graph snapshot')
    if not isinstance(snapshot.get('nodes'), list) or not isinstance(snapshot.get('edges'), list):
        raise ValueError('Each snapshot needs nodes and edges arrays')
    nodes = {node['path'] for node in snapshot['nodes']}
    edges = {(edge['source'], edge['destination']) for edge in snapshot['edges']}
    if any(not isinstance(path, str) or not path for path in nodes) or any(
        not isinstance(plug, str) or not plug for edge in edges for plug in edge
    ):
        raise ValueError('Expected non-empty node paths and connection plugs')
    return nodes, edges


def execute(params, context):
    started = time.perf_counter()
    identity = ('pipeline.graph.validate_delta', context.extras.get('_api_version', '2.0.0'))
    try:
        before, old_edges = snapshot_sets(params['before'])
        after, new_edges = snapshot_sets(params['after'])
    except (ValueError, KeyError, TypeError) as exc:
        return make_api_receipt(*identity, 'ERROR', started, error_code='INVALID_GRAPH_SNAPSHOT', error=str(exc))
    def connections(edges):
        return [{'source': src, 'destination': dst} for src, dst in sorted(edges)]
    output = {'added_nodes': sorted(after - before), 'removed_nodes': sorted(before - after),
              'added_edges': connections(new_edges - old_edges), 'removed_edges': connections(old_edges - new_edges),
              'changed': before != after or old_edges != new_edges}
    return make_api_receipt(*identity, 'SUCCESS', started, output=output)
