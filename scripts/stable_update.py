"""Install verified stable releases once per Shanghai calendar day."""
import hashlib
import io
import json
import re
import shutil
import subprocess
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path, PurePosixPath
from urllib.request import Request, urlopen
from zipfile import BadZipFile, ZipFile

REPOSITORY = 'agarcabin/boss-auto-reply-skill'
API = 'https://api.github.com/repos/' + REPOSITORY
ASSETS = 'https://github.com/' + REPOSITORY + '/releases/download/'
SHANGHAI = timezone(timedelta(hours=8))
MAX_ARCHIVE = 32 * 1024 * 1024


def read_url(url, limit):
    with urlopen(Request(url, headers={'User-Agent': 'boss-auto-reply-stable-updater'}),
                 timeout=8) as response:
        payload = response.read(limit + 1)
    if len(payload) > limit:
        raise ValueError('release_download_too_large')
    return payload


def version(value):
    if not isinstance(value, str) or not re.fullmatch(r'v?\d+\.\d+\.\d+', value):
        raise ValueError('release_version_not_stable')
    return tuple(map(int, value.removeprefix('v').split('.')))


def install(root, state, release, current):
    tag = release.get('tag_name')
    if release.get('draft') or release.get('prerelease') or not re.fullmatch(r'v?\d+\.\d+\.\d+', tag or ''):
        return 'ignored_prerelease'
    current_base = version(current.removesuffix('-beta'))
    target_base = version(tag)
    if target_base < current_base or (target_base == current_base and not current.endswith('-beta')):
        return 'up_to_date'
    name = 'boss-auto-reply-' + tag.removeprefix('v') + '.zip'
    assets = {asset['name']: asset['browser_download_url'] for asset in release['assets']}
    url = ASSETS + tag + '/' + name
    if assets.get(name) != url or assets.get(name + '.sha256') != url + '.sha256':
        raise ValueError('official_release_assets_missing')
    checksum = read_url(url + '.sha256', 4096).decode('utf-8-sig').split()[0]
    payload = read_url(url, MAX_ARCHIVE)
    if not re.fullmatch(r'[a-fA-F0-9]{64}', checksum) or hashlib.sha256(payload).hexdigest() != checksum.lower():
        raise ValueError('release_checksum_mismatch')

    files = {}
    with ZipFile(io.BytesIO(payload)) as release_zip:
        if sum(member.file_size for member in release_zip.infolist()) > MAX_ARCHIVE:
            raise ValueError('release_expanded_too_large')
        for member in release_zip.infolist():
            if member.is_dir():
                continue
            path = PurePosixPath(member.filename)
            parts = path.parts
            if (len(parts) < 2 or parts[0] != 'boss-auto-reply'
                    or any(part in ('.', '..') or ':' in part or '\\' in part for part in parts)
                    or member.external_attr >> 28 == 0o12):
                raise ValueError('release_path_invalid')
            relative = '/'.join(parts[1:])
            if parts[1] not in {'scripts', 'references', 'agents', 'tests', 'SKILL.md', 'README.md',
                                'CHANGELOG.md', 'requirements.txt', 'release-manifest.json', 'VERSION'}:
                continue
            if relative.casefold() in files:
                raise ValueError('release_path_duplicated')
            files[relative.casefold()] = (relative, release_zip.read(member))

    manifest = json.loads(files['release-manifest.json'][1])
    if (manifest.get('name') != 'boss-auto-reply' or manifest.get('channel') != 'stable'
            or version(manifest.get('version')) != version(tag)
            or 'scripts/reply.py' not in files):
        raise ValueError('release_manifest_mismatch')

    changed = [(path, content) for path, content in files.values()
               if not (root / path).is_file() or (root / path).read_bytes() != content]
    if (root / '.git').exists():
        status = subprocess.run(['git', 'status', '--porcelain', '-z', '--no-renames', '--untracked-files=all',
                                 '--', *(path for path, _ in changed)], cwd=root, capture_output=True,
                                check=True, timeout=5) if changed else None
        if status and status.stdout:
            raise ValueError('release_would_overwrite_local_edits')

    # Backups live outside the Skill. Keep them on success as well as on rollback.
    backup = Path(tempfile.mkdtemp(prefix='stable-release-', dir=state / 'updates'))
    applied = []
    try:
        for relative, data in sorted(changed, key=lambda item: item[0] == 'release-manifest.json'):
            target = root / relative
            if not target.resolve().is_relative_to(root.resolve()):
                raise ValueError('release_target_outside_skill')
            original = backup / relative
            existed = target.exists()
            if existed:
                original.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(target, original)
            target.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as temporary:
                temporary.write(data)
                staged = Path(temporary.name)
            try:
                staged.replace(target)
            finally:
                staged.unlink(missing_ok=True)
            applied.append((target, original, existed))
    except Exception:
        for target, original, existed in reversed(applied):
            if existed:
                shutil.copy2(original, target)
            else:
                target.unlink(missing_ok=True)
        raise
    return 'updated'


def check_daily():
    # Import lazily because the original entry point can be running as __main__.
    import reply
    root, state = reply.ROOT, reply.STATE
    cfg_path = state / 'config.json'
    if not cfg_path.exists() or reply.load(cfg_path).get('auto_update_stable', True) is False:
        return {'status': 'disabled'}
    today = datetime.now(SHANGHAI).date().isoformat()
    status_path = state / 'updates' / 'daily-stable-check.json'
    try:
        with reply.ProcessLock('stable-update.lock'):
            if status_path.exists() and reply.load(status_path).get('day') == today:
                return reply.load(status_path)
            current = reply.load(root / 'release-manifest.json')['version']
            result = {'day': today, 'status': 'checking', 'previous_version': current}
            reply.save(status_path, result)
            try:
                release = json.loads(read_url(API + '/releases/latest', 1024 * 1024))
                result['status'] = install(root, state, release, current)
                result['version'] = reply.load(root / 'release-manifest.json')['version']
            except (OSError, ValueError, KeyError, IndexError, BadZipFile, subprocess.SubprocessError) as exc:
                result.update(status='failed', error=str(exc)[:180])
            reply.save(status_path, result)
            return result
    except (OSError, ValueError):
        return {'status': 'check_unavailable'}
