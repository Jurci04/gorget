import hashlib
import json
import struct
from pathlib import Path
from shutil import copyfile, which

import pytest

from gorget.exceptions import GorgetConfigError
from gorget.transform.vendor import pnpm

# msgpackr 1.11.5, useRecords + moreTypes: a manifest with its own checkedAt,
# two files (including '__proto__'), and a side-effects diff adding a third.
_PREFIX = 'd4724093a86d616e6966657374a566696c6573ab7369646545666665637473' \
          'd4724191a9636865636b65644174cb402900000000000082a95f5f70726f746f5f5f'
_FILE_KEYS = 'a6646967657374a46d6f6465a473697a65'
_FILE = 'a3306666cd01a4ce000319c3'
_DIFF = '81a56c696e7578d4724392a56164646564a764656c6574656481a16342'


def row(timestamp: float | None) -> bytes:
    keys = 'd4724293' + _FILE_KEYS
    values = _FILE
    if timestamp is not None:
        keys = 'd4724294' + _FILE_KEYS + 'a9636865636b65644174'
        values += 'cb' + struct.pack('>d', timestamp).hex()
    return bytes.fromhex(_PREFIX + keys + values + 'a16242' + values + _DIFF + values + '91a17a')


def add_entry(root: Path, key: str, data: bytes, *, directory: str = 'index') -> Path:
    key_bytes = key.encode()
    digest = hashlib.sha256(key_bytes).hexdigest()
    path = root / directory / digest[:2] / digest[2:]
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(struct.pack('<I', len(key_bytes)) + key_bytes + data)
    return path


def entries(root: Path) -> dict[str, bytes]:
    index = root / 'index'
    return {
        str(path.relative_to(index)): path.read_bytes()
        for path in index.rglob('*')
        if path.is_file()
    }


@pytest.fixture(scope='module')
def codec_archive(tmp_path_factory):
    if which('node') is None:
        pytest.skip('requires Node.js')
    archive = tmp_path_factory.mktemp('codec') / 'msgpackr.tgz'
    pnpm.download_to(pnpm._CODEC_URL, archive)
    return archive


@pytest.mark.parametrize(('name', 'legacy'), [('v3/files/aa/x-index.json', True),
                                          ('v10/index/aa/x.json', False)])
def test_json_indexes_keep_file_digests_and_side_effects(tmp_path, name, legacy):
    path = tmp_path / name
    path.parent.mkdir(parents=True)
    files = {'checkedAt': {'integrity': 'sha512-example', 'checkedAt': 1234}}
    effects = files if legacy else {'added': files, 'deleted': ['old.js']}
    index = {'files': files, 'sideEffects': {'linux': effects}, 'manifest': {'checkedAt': 1234}}
    path.write_text(json.dumps(index))
    pnpm._normalize_json_index(path.parent.parent)
    del files['checkedAt']['checkedAt']
    assert json.loads(path.read_bytes()) == index


@pytest.fixture
def cached_codec(codec_archive, monkeypatch):
    monkeypatch.setattr(pnpm, 'download_to', lambda url, dest: copyfile(codec_archive, dest))


@pytest.mark.integration
def test_normalizes_file_records_deterministically(tmp_path, cached_codec):
    roots = [tmp_path / 'first', tmp_path / 'second']
    aliases: dict[Path, dict[Path, bytes]] = {}
    for root, timestamp in zip(roots, (1800000000000, 1800000009999), strict=True):
        root_aliases = []
        for key in ('key-a', 'key-b'):
            add_entry(root, key, row(timestamp))
            root_aliases.append(add_entry(
                root, key, b'alias\0target', directory='index-aliases',
            ))
        aliases[root] = {path: path.read_bytes() for path in root_aliases}
        pnpm.PnpmVendor._normalize_pnpm_index(root / 'index')
        assert all(data.endswith(row(None)) for data in entries(root).values())
        assert {path: path.read_bytes() for path in root_aliases} == aliases[root]

    assert entries(roots[0]) == entries(roots[1])
    pnpm.PnpmVendor._normalize_pnpm_index(roots[0] / 'index')
    assert entries(roots[0]) == entries(roots[1])
    assert {path: path.read_bytes() for path in aliases[roots[0]]} == aliases[roots[0]]


@pytest.mark.integration
def test_corrupt_record_prevents_archive_publication(tmp_path, cached_codec, mocker):
    module = tmp_path / 'module'
    module.mkdir()
    (module / 'package.json').write_text('{"packageManager":"pnpm@12.21.0"}')
    (module / 'pnpm-lock.yaml').touch()
    mocker.patch.object(pnpm, 'install_pnpm_cli', return_value=['pnpm'])
    mocker.patch.object(pnpm, 'complete_cold_metadata')
    original_run = pnpm.run

    def install(cmd, **kwargs):
        if cmd[0] == 'pnpm':
            store = Path(cmd[cmd.index('--store-dir') + 1])
            add_entry(store / 'v42', 'valid', row(1800000000000))
            add_entry(store / 'v42', 'corrupt', row(None)[:-1])
            return mocker.Mock(returncode=0)
        return original_run(cmd, **kwargs)

    mocker.patch.object(pnpm, 'run', side_effect=install)
    archive = tmp_path / 'cache.tar.gz'
    with pytest.raises(GorgetConfigError, match='Could not normalize'):
        pnpm.PnpmVendor().offline_cache(module, archive)
    assert not archive.exists()


@pytest.mark.integration
def test_rejects_index_key_path_mismatch(tmp_path, cached_codec):
    path = tmp_path / 'v11/index/00/not-the-key-hash'
    path.parent.mkdir(parents=True)
    path.write_bytes(struct.pack('<I', 3) + b'key' + row(None))

    with pytest.raises(GorgetConfigError, match='Could not normalize'):
        pnpm.PnpmVendor._normalize_pnpm_index(tmp_path / 'v11/index')

    assert path.exists()


def test_invalid_codec_leaves_file_index_untouched(tmp_path, monkeypatch):
    entry = add_entry(tmp_path / 'v11', 'one', row(None))
    original = entry.read_bytes()
    monkeypatch.setattr(pnpm, 'download_to', lambda url, dest: dest.write_bytes(b'bad'))

    with pytest.raises(GorgetConfigError, match='failed integrity verification'):
        pnpm.PnpmVendor._normalize_pnpm_index(tmp_path / 'v11/index')

    assert entry.read_bytes() == original
