import ast
import hashlib
import io
import json
from pathlib import Path, PurePosixPath
import re
import subprocess
import sys
import tokenize

ROOT = Path(__file__).resolve().parents[1]
MANIFEST = 'public-source-manifest.json'
ROOT_FILES = frozenset({'.gitignore', 'README.md', 'SETUP.md', 'LICENSE', 'CLA.md',
    'CONTRIBUTING.md', 'pyproject.toml', MANIFEST, 'tools/refresh_snapshot.py',
    'tools/check_public_release.py', '.github/workflows/cla.yml',
    '.github/workflows/public-release.yml'})
VENDOR = frozenset({'src/waam_pipeline/_vendor/README.md',
    'src/waam_pipeline/_vendor/THREE-LICENSE.txt', 'src/waam_pipeline/_vendor/three-r180.cjs'})
BRAND = frozenset({'src/waam_pipeline/brand/fred-icon-32.png',
    'src/waam_pipeline/brand/fred-icon-128.png', 'src/waam_pipeline/brand/fred-logo-dark.png',
    'src/waam_pipeline/brand/fred-logo-print.png'})
PATTERNS = {
    'private-key': r'-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----',
    'github-token': r'\b(?:gh[pousr]_|github_pat_)[A-Za-z0-9_]{16,}',
    'api-token': r'\bsk-[A-Za-z0-9_-]{20,}',
    'aws-access-key': r'\b(?:AKIA|ASIA)[0-9A-Z]{16}\b',
    'slack-token': r'\bxox[baprs]-[A-Za-z0-9-]{8,}',
    'jwt': r'\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}',
    'credential-url': r'''\b[a-z][a-z0-9+.-]*://[^/\s:@'"<>]+:[^/\s@'"<>]+@[\w.-]+''',
    'tailnet-host': r'[\w.-]+\.ts\.net\b',
    'private-home-path': r'(?i)[a-z]:[\\/]+Users[\\/]+(?!<)[^\\/\s]+|/home/(?!<)[\w.-]+',
    'internal-document-link': r'https?://github\.com/[^/\s]+/[^/\s]+/blob/[^/\s]+/docs/',
}

def allowed(path):
    if path in ROOT_FILES or path in VENDOR or path in BRAND:
        return True
    p = PurePosixPath(path)
    if not path.startswith('src/waam_pipeline/') or '..' in p.parts:
        return False
    if any(part.startswith('.') for part in p.parts):
        return False
    if p.suffix == '.py':
        return p.parent.as_posix() in {'src/waam_pipeline', 'src/waam_pipeline/backends', 'src/waam_pipeline/robots'}
    if p.suffix in {'.js', '.css'}:
        return p.parent.as_posix() == 'src/waam_pipeline'
    return p.suffix == '.sql' and p.parent.as_posix() in {'src/waam_pipeline/sql', 'src/waam_pipeline/sql/runlog'}

def inspect(path, data):
    issues = []
    if not allowed(path):
        issues.append('path is outside the public source allowlist')
    if path in BRAND:
        if not data.startswith(b'\x89PNG\r\n\x1a\n'):
            issues.append('branding asset is not PNG')
        return issues
    try:
        text = data.decode('utf-8')
    except UnicodeDecodeError:
        return issues + ['unexpected binary content']
    if '\0' in text:
        issues.append('NUL byte in source text')
    for label, pattern in PATTERNS.items():
        if re.search(pattern, text):
            issues.append(label)
    if path.endswith('.py'):
        try:
            tree = ast.parse(text, filename=path, feature_version=(3, 10))
            if any(token.type == tokenize.COMMENT for token in tokenize.generate_tokens(io.StringIO(text).readline)):
                issues.append('Python source comment')
            if any(ast.get_docstring(n, clean=False) is not None for n in ast.walk(tree)
                   if isinstance(n, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef))):
                issues.append('Python docstring')
        except (SyntaxError, tokenize.TokenError) as exc:
            issues.append('Python syntax: ' + str(exc))
    return issues

def check():
    entries = subprocess.check_output(['git', 'ls-files', '-s', '-z'], cwd=ROOT).split(b'\0')
    files = {}
    issues = []
    for entry in entries:
        if not entry:
            continue
        meta, name = entry.split(b'\t', 1)
        mode, oid, stage = meta.decode().split()
        path = name.decode('utf-8')
        if mode not in {'100644', '100755'} or stage != '0':
            issues.append(path + ': nonregular or unmerged Git entry')
        resolved = ROOT / path
        if resolved.is_symlink() or not resolved.resolve().is_relative_to(ROOT.resolve()):
            issues.append(path + ': unsafe filesystem entry')
            continue
        files[path] = resolved.read_bytes()
        indexed = subprocess.check_output(['git', 'cat-file', 'blob', oid], cwd=ROOT)
        if indexed != files[path]:
            issues.append(path + ': working bytes differ from the Git index')
        issues.extend(path + ': ' + item for item in inspect(path, files[path]))
    manifest = json.loads((ROOT / MANIFEST).read_text(encoding='utf-8'))
    expected = manifest['files']
    if set(files) - {MANIFEST} != set(expected):
        issues.append('tracked files differ from the reviewed manifest')
    for path, digest in expected.items():
        if path not in files or hashlib.sha256(files[path]).hexdigest() != digest:
            issues.append(path + ': bytes differ from the reviewed manifest')
    if issues:
        print('\n'.join(issues), file=sys.stderr)
        return 1
    print(f'Public source check passed: {len(files)} tracked files; reviewed hashes match.')
    return 0

if __name__ == '__main__':
    try:
        sys.exit(check())
    except (OSError, ValueError, KeyError, subprocess.CalledProcessError) as exc:
        print('Public source check failed: ' + str(exc), file=sys.stderr)
        sys.exit(1)
