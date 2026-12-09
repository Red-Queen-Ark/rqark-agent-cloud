import io
import posixpath
import re
import zipfile

from rqark_app.cloud.client import DataCloudError, RQArkDataCloudClient
from rqark_app.skills.loader import parse_frontmatter
from rqark_app.skills.types import SKILL_FILE
from rqark_sandbox.workspace import Workspace, WorkspaceError

from src.middleware.auth import AuthError

SKILLS_ROOT = '/workspace/.rqark/skills'
SKILL_NAME = re.compile(r'^[a-z0-9][a-z0-9-]{0,63}$')
MAX_ENTRIES = 2000
MAX_UNCOMPRESSED = 256 * 1024 * 1024


class SkillInstallError(WorkspaceError):
    pass


def skill_dir(name: str) -> str:
    """The container directory of one skill, refusing anything that is not a slug."""
    if not SKILL_NAME.match(name):
        raise SkillInstallError(f'invalid skill name: {name!r}')
    return posixpath.join(SKILLS_ROOT, name)


def skill_rows(workspace: Workspace) -> list[dict[str, str]]:
    """The skills in the volume, read with the same parser the prompt uses."""
    script = f"find {SKILLS_ROOT} -mindepth 2 -maxdepth 2 -type f -name {SKILL_FILE} -printf '%h\\0'"
    result = workspace.run_shell(script)
    if result.exit_code != 0:
        return []
    rows: list[dict[str, str]] = []
    for directory in result.stdout.split('\0'):
        if not directory:
            continue
        name = directory.rsplit('/', 1)[-1]
        read = workspace.run_shell(f'cat -- {directory}/{SKILL_FILE}')
        if read.exit_code != 0:
            continue
        try:
            meta, _body = parse_frontmatter(read.stdout)
        except ValueError:
            continue
        if str(meta.get('name') or '') != name:
            continue
        rows.append({'name': name, 'description': ' '.join(str(meta.get('description') or '').split()), 'dir': directory})
    rows.sort(key=lambda row: row['name'])
    return rows


def archive_name(data: bytes) -> tuple[str, str]:
    """Read the central directory of a skill zip: its name, and the root it unpacks from.

    Nothing is written to disk. A zip slip, a symlink, a decompression bomb or a
    missing SKILL.md is refused here, before a byte reaches the volume.
    """
    try:
        archive = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile as error:
        raise SkillInstallError('skill archive is not a zip') from error
    with archive:
        members = archive.infolist()
        if len(members) > MAX_ENTRIES:
            raise SkillInstallError('skill archive has too many entries')
        total = 0
        for member in members:
            name = member.filename
            if name.startswith('/') or '..' in name.split('/'):
                raise SkillInstallError(f'skill archive entry escapes the directory: {name}')
            if (member.external_attr >> 16) & 0o170000 == 0o120000:
                raise SkillInstallError(f'skill archive entry is a symlink: {name}')
            total += member.file_size
            if total > MAX_UNCOMPRESSED:
                raise SkillInstallError('skill archive expands beyond the size limit')
        manifest = next((member for member in members if member.filename.rstrip('/') == SKILL_FILE or member.filename.endswith('/' + SKILL_FILE)), None)
        if manifest is None:
            raise SkillInstallError('skill archive has no SKILL.md')
        try:
            text = archive.read(manifest).decode('utf-8', errors='replace')
        except (zipfile.BadZipFile, OSError) as error:
            raise SkillInstallError(f'cannot read SKILL.md in the archive: {error}') from error
        root = posixpath.dirname(manifest.filename)
    try:
        meta, _body = parse_frontmatter(text)
    except ValueError as error:
        raise SkillInstallError(f'SKILL.md frontmatter is invalid: {error}') from error
    name = str(meta.get('name') or '')
    if not SKILL_NAME.match(name):
        raise SkillInstallError(f'SKILL.md has no usable name: {name!r}')
    return name, root


def install(workspace: Workspace, name: str, data: bytes) -> dict[str, str]:
    """Unpack one downloaded archive into the skills volume, replacing the old copy."""
    found, root = archive_name(data)
    if found != name:
        raise SkillInstallError(f'archive holds {found!r}, not {name!r}')
    target = skill_dir(name)
    workspace.run_shell(f'rm -rf -- {target}')
    workspace.run_shell(f'mkdir -p -- {target}')
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        for member in archive.infolist():
            relative = member.filename
            if root:
                if relative != root and not relative.startswith(root + '/'):
                    continue
                relative = relative[len(root) + 1 :]
            relative = relative.rstrip('/')
            if not relative:
                continue
            destination = posixpath.join(target, relative)
            parent = posixpath.dirname(destination)
            workspace.run_shell(f'mkdir -p -- {parent}')
            if member.is_dir():
                continue
            with archive.open(member) as handle:
                content = handle.read()
            workspace.put_file(posixpath.relpath(parent, workspace.workdir), posixpath.basename(destination), io.BytesIO(content), len(content))
    rows = [row for row in skill_rows(workspace) if row['name'] == name]
    if not rows:
        raise SkillInstallError(f'skill {name!r} is not readable after install')
    return rows[0]


def remove(workspace: Workspace, name: str) -> str:
    target = skill_dir(name)
    result = workspace.run_shell(f'rm -rf -- {target}')
    if result.exit_code != 0:
        raise WorkspaceError(f'cannot remove skill: {result.stderr.strip()}')
    return posixpath.relpath(target, workspace.workdir)


async def download(client: RQArkDataCloudClient, name: str) -> bytes:
    """The original zip of one skill, from the data cloud marketplace."""
    response = await client.request('GET', f'skills/{name}/download')
    return response.content


def as_auth_error(error: DataCloudError) -> AuthError:
    if error.status_code >= 400:
        return AuthError(error.status_code, error.code, error.message)
    return AuthError(502, 'INTERNAL', 'Cannot reach data cloud.')
