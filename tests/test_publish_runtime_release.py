from pathlib import Path
import importlib.util
import json
import pytest

ROOT=Path(__file__).resolve().parents[1]
spec=importlib.util.spec_from_file_location('publish_release',ROOT/'bin/publish_runtime_release.py')
pub=importlib.util.module_from_spec(spec);spec.loader.exec_module(pub)

def source(tmp_path):
    root=tmp_path/'development';(root/'src/cgi_pipeline').mkdir(parents=True)
    (root/'src/cgi_pipeline/example.py').write_text('version=1\n')
    (root/'.mcp.json').write_text('{}')
    return root

def test_frozen_release_and_existing_data_survive_development_edit(tmp_path):
    root=source(tmp_path);(root/'projects').mkdir();(root/'projects/keep.txt').write_text('business')
    r=pub.publish(root,tmp_path/'releases');release=Path(r['release'])
    (root/'src/cgi_pipeline/example.py').write_text('version=2\n')
    assert (release/'src/cgi_pipeline/example.py').read_text()=='version=1\n'
    assert not (release/'projects').exists()
    assert (root/'projects/keep.txt').read_text()=='business'
    assert json.loads((release/'release_manifest.json').read_text())['data_root']==str(root.resolve())

def test_repeat_publish_never_overwrites_existing_release(tmp_path):
    root=source(tmp_path);r=pub.publish(root,tmp_path/'releases')
    assert pub.publish(root,tmp_path/'releases')['status']=='EXISTS'
    (Path(r['release'])/'src/cgi_pipeline/example.py').write_text('corrupt')
    with pytest.raises(RuntimeError,match='refusing overwrite'):pub.publish(root,tmp_path/'releases')

def test_added_implementation_file_is_not_part_of_the_published_inventory(tmp_path):
    root=source(tmp_path);r=pub.publish(root,tmp_path/'releases');release=Path(r['release'])
    (release/'src/cgi_pipeline/unpublished.py').write_text('unexpected')
    recorded=json.loads((release/'release_manifest.json').read_text())['files']
    assert pub.files(release)!=recorded
    with pytest.raises(RuntimeError,match='refusing overwrite'):pub.publish(root,tmp_path/'releases')

def test_changed_source_during_copy_cannot_be_published(tmp_path,monkeypatch):
    root=source(tmp_path);original=pub.shutil.copy2;changed=False
    def copy(a,b):
        nonlocal changed
        out=original(a,b)
        if not changed:
            changed=True;(root/'src/cgi_pipeline/example.py').write_text('changed')
        return out
    monkeypatch.setattr(pub.shutil,'copy2',copy)
    with pytest.raises(RuntimeError,match='not activated'):pub.publish(root,tmp_path/'releases')
    assert all(p.name.startswith('candidate_') for p in (tmp_path/'releases').iterdir())



def test_scoped_preview_and_publish_keep_the_pinned_data_root(tmp_path):
    business = source(tmp_path)
    releases = tmp_path / 'releases'
    base = Path(pub.publish(business, releases)['release'])
    candidate = tmp_path / 'isolated'
    (candidate / 'src/cgi_pipeline').mkdir(parents=True)
    change = 'src/cgi_pipeline/example.py'
    (candidate / change).write_text('version=2\\n')
    (business / 'projects').mkdir()
    (business / 'projects/keep.txt').write_text('existing data')

    preview = pub.publish(candidate, releases, base=base, include=[change], data_root=business, preview=True)
    assert preview['status'] == 'PREVIEW'
    assert not Path(preview['release']).exists()
    assert list(releases.iterdir()) == [base]

    published = pub.publish(candidate, releases, base=base, include=[change], data_root=business)
    release = Path(published['release'])
    manifest = json.loads((release / 'release_manifest.json').read_text(encoding='utf8'))
    assert published['version'] == preview['version']
    assert manifest['source'] == str(candidate)
    assert manifest['data_root'] == str(business)
    assert (release / change).read_text() == 'version=2\\n'
    assert (release / '.mcp.json').read_text() == '{}'
    assert (business / 'projects/keep.txt').read_text() == 'existing data'
    assert not (release / 'projects').exists()
    assert pub.publish(candidate, releases, base=base, include=[change], data_root=business)['status'] == 'EXISTS'


def test_different_data_root_and_unpinned_separate_root_do_not_publish(tmp_path):
    root = source(tmp_path)
    releases = tmp_path / 'releases'
    base = Path(pub.publish(root, releases)['release'])
    other_data = tmp_path / 'different-data'
    other_data.mkdir()
    with pytest.raises(ValueError, match='pinned base release'):
        pub.publish(root, releases, data_root=other_data)
    with pytest.raises(ValueError, match='Pinned base'):
        pub.publish(root, releases, base=base, include=['src/cgi_pipeline/example.py'],
                    data_root=other_data, preview=True)
    assert list(releases.iterdir()) == [base]


def test_full_release_verifies_the_explicit_split_layout_and_keeps_legacy_compatible(tmp_path):
    root = source(tmp_path)
    releases = tmp_path / 'releases'
    business, dependencies = tmp_path / 'business', tmp_path / 'dependencies'
    business.mkdir()
    dependencies.mkdir()
    original = business / 'keep.txt'
    original.write_text('business data')
    legacy = pub.publish(root, releases)
    assert 'dependency_root' not in legacy

    options = {'data_root': business, 'dependency_root': dependencies}
    preview = pub.publish(root, releases, **options, preview=True)
    assert preview['status'] == 'PREVIEW' and preview['version'] != legacy['version']
    assert not Path(preview['release']).exists()
    published = pub.publish(root, releases, **options)
    assert published['version'] == preview['version']
    manifest_path = Path(published['release']) / 'release_manifest.json'
    manifest = json.loads(manifest_path.read_text(encoding='utf8'))
    assert manifest['data_root'] == str(business)
    assert manifest['dependency_root'] == str(dependencies)
    assert original.read_text() == 'business data'
    assert pub.publish(root, releases, **options)['status'] == 'EXISTS'

    with pytest.raises(ValueError, match='existing absolute directory'):
        pub.publish(root, releases, data_root=business, dependency_root='relative', preview=True)
    overlay = pub.publish(root, releases, base=published['release'], include=['src/cgi_pipeline/example.py'],
                          data_root=business, preview=True)
    assert overlay['dependency_root'] == str(dependencies)
    assert overlay['version'] == published['version']
