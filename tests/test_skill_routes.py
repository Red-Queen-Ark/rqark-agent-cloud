import io
import zipfile

import pytest
from fastapi.testclient import TestClient
from rqark_sandbox.workspace import Workspace

from src.app import create_fastapi_app
from src.apps.workspace import routes, skills
from src.middleware.auth import get_current_user

HEADERS = {'Authorization': 'Bearer test'}


def make_zip(name: str = 'pdf-forms', files: dict[str, bytes] | None = None, root: str | None = None) -> bytes:
    buffer = io.BytesIO()
    manifest = f'---\nname: {name}\ndescription: fill and flatten AcroForm PDFs\n---\n\n# Body\n'
    payload = files or {'SKILL.md': manifest.encode(), 'scripts/fill.py': b'print(1)\n'}
    with zipfile.ZipFile(buffer, 'w') as archive:
        for path, content in payload.items():
            archive.writestr(f'{root}/{path}' if root else path, content)
    return buffer.getvalue()


class Result:
    def __init__(self, stdout: str = '', exit_code: int = 0, stderr: str = ''):
        self.stdout = stdout
        self.stderr = stderr
        self.exit_code = exit_code


class FakeWorkspace:
    workdir = '/workspace'

    def __init__(self, user_id='u1', image=None):
        self.files: dict[str, bytes] = {}
        self.scripts: list[str] = []
        self.error = None

    async def ensure(self):
        if self.error:
            raise self.error

    def relative(self, path):
        return Workspace('u1').api_path(path).removeprefix('/workspace/').removeprefix('/workspace')

    def run_shell(self, script, cwd=None, timeout=60, interpreter='/bin/sh'):
        self.scripts.append(script)
        if script.startswith('find'):
            listing = ''.join(f'{directory}\0' for directory in self._skill_dirs())
            return Result(listing)
        if script.startswith('cat -- '):
            target = script.removeprefix('cat -- ').strip()
            if target in self.files:
                return Result(self.files[target].decode())
            return Result('', 1)
        if script.startswith('rm -rf -- '):
            target = script.removeprefix('rm -rf -- ').strip()
            for path in [path for path in self.files if path == target or path.startswith(target + '/')]:
                del self.files[path]
            return Result()
        return Result()

    def put_file(self, directory, name, source, size, *, overwrite=True):
        base = directory if directory.startswith('/') else f'/workspace/{directory}'.rstrip('/')
        self.files[f'{base}/{name}'] = source.read()
        return None

    def stage_tree(self, entries):
        self.staged = [('/workspace/.rqark-tmp/tmp', relative, content) for relative, content in entries]
        return '/workspace/.rqark-tmp/tmp'

    def commit_tree(self, staged, target):
        for path in [path for path in self.files if path == target or path.startswith(target + '/')]:
            del self.files[path]
        for _base, relative, content in getattr(self, 'staged', []):
            self.files[f'{target}/{relative}'] = content
        self.staged = []
        return None

    def _skill_dirs(self) -> list[str]:
        dirs = {path.rsplit('/', 1)[0] for path in self.files if path.endswith('/SKILL.md')}
        return sorted(dirs)


@pytest.fixture
def client(monkeypatch):
    fake = FakeWorkspace()
    monkeypatch.setattr(routes, 'Workspace', lambda user_id, image=None: fake)
    app = create_fastapi_app()
    app.dependency_overrides[get_current_user] = lambda: {'id': 'u1'}
    with TestClient(app) as test_client:
        test_client.fake = fake
        yield test_client
    app.dependency_overrides.clear()


def test_list_returns_an_empty_volume(client):
    response = client.get('/api/workspace/skills', headers=HEADERS)
    assert response.status_code == 200
    assert response.json() == {'skills': []}


def test_list_reads_the_skills_in_the_volume(client):
    client.fake.files['/workspace/.rqark/skills/pdf-forms/SKILL.md'] = make_zip_text()

    response = client.get('/api/workspace/skills', headers=HEADERS)

    assert response.status_code == 200
    assert response.json() == {'skills': [{'name': 'pdf-forms', 'description': 'fill and flatten AcroForm PDFs', 'dir': '/workspace/.rqark/skills/pdf-forms'}]}


def test_a_directory_whose_name_disagrees_is_not_listed(client):
    client.fake.files['/workspace/.rqark/skills/pdf-forms/SKILL.md'] = b'---\nname: other\n---\n'
    assert client.get('/api/workspace/skills', headers=HEADERS).json() == {'skills': []}


def test_install_unpacks_the_archive_and_lists_it(client, monkeypatch):
    async def fake_download(_client, name):
        return make_zip(name)

    monkeypatch.setattr(skills, 'download', fake_download)

    response = client.post('/api/workspace/skills/install', headers=HEADERS, json={'name': 'pdf-forms'})

    assert response.status_code == 200
    assert response.json()['name'] == 'pdf-forms'
    assert '/workspace/.rqark/skills/pdf-forms/SKILL.md' in client.fake.files
    assert '/workspace/.rqark/skills/pdf-forms/scripts/fill.py' in client.fake.files


def test_install_unwraps_a_single_root_directory(client, monkeypatch):
    async def fake_download(_client, name):
        return make_zip(name, root=name)

    monkeypatch.setattr(skills, 'download', fake_download)

    assert client.post('/api/workspace/skills/install', headers=HEADERS, json={'name': 'pdf-forms'}).status_code == 200
    assert '/workspace/.rqark/skills/pdf-forms/SKILL.md' in client.fake.files


def test_install_replaces_the_existing_copy(client, monkeypatch):
    client.fake.files['/workspace/.rqark/skills/pdf-forms/old.md'] = b'old'

    async def fake_download(_client, name):
        return make_zip(name)

    monkeypatch.setattr(skills, 'download', fake_download)

    client.post('/api/workspace/skills/install', headers=HEADERS, json={'name': 'pdf-forms'})

    assert '/workspace/.rqark/skills/pdf-forms/old.md' not in client.fake.files


def test_install_refuses_an_archive_that_holds_another_name(client, monkeypatch):
    async def fake_download(_client, name):
        return make_zip('other')

    monkeypatch.setattr(skills, 'download', fake_download)

    response = client.post('/api/workspace/skills/install', headers=HEADERS, json={'name': 'pdf-forms'})

    assert response.status_code == 400
    assert response.json()['error']['code'] == 'INVALID_SKILL'
    assert response.json()['error']['message'] == "archive holds 'other', not 'pdf-forms'"


def test_install_refuses_a_zip_without_a_skill_md(client, monkeypatch):
    async def fake_download(_client, name):
        return make_zip(name, files={'readme.md': b'no manifest'})

    monkeypatch.setattr(skills, 'download', fake_download)

    response = client.post('/api/workspace/skills/install', headers=HEADERS, json={'name': 'pdf-forms'})

    assert response.status_code == 400
    assert response.json()['error']['message'] == 'skill archive has no SKILL.md'


def test_install_refuses_a_zip_slip_entry():
    data = make_zip(files={'SKILL.md': b'---\nname: pdf-forms\n---\n', '../escape.sh': b'x'})
    with pytest.raises(skills.SkillInstallError):
        skills.archive_name(data)


def test_install_refuses_a_non_zip():
    with pytest.raises(skills.SkillInstallError):
        skills.archive_name(b'not a zip at all')


def test_delete_removes_the_directory(client):
    client.fake.files['/workspace/.rqark/skills/pdf-forms/SKILL.md'] = make_zip_text()

    response = client.delete('/api/workspace/skills/pdf-forms', headers=HEADERS)

    assert response.status_code == 200
    assert response.json() == {'name': 'pdf-forms', 'path': '.rqark/skills/pdf-forms', 'deleted': True}
    assert client.fake.files == {}


def test_delete_refuses_a_name_that_is_not_a_slug(client):
    response = client.delete('/api/workspace/skills/Bad_Name', headers=HEADERS)
    assert response.status_code == 400
    assert response.json()['error']['code'] == 'INVALID_SKILL'


def test_the_install_name_must_be_a_slug(client, monkeypatch):
    async def fake_download(_client, name):
        return make_zip(name)

    monkeypatch.setattr(skills, 'download', fake_download)

    response = client.post('/api/workspace/skills/install', headers=HEADERS, json={'name': '../etc'})
    assert response.status_code == 400


def make_zip_text() -> bytes:
    return b'---\nname: pdf-forms\ndescription: fill and flatten AcroForm PDFs\n---\n\n# Body\n'
