"""Trusted Python test-check runner, shared by native and isolated verification.

Stdlib-only.  Used three ways: imported by the supervisor to classify
commands, detect import roots and fingerprint verifier configuration;
executed by file path (``python -I -B this.py``) as the trusted runner for
native checks; and copied into the Docker image next to ``guest.py`` for
isolated checks, so both paths share one implementation.

For recognised unittest/pytest commands stdout is never evidence.  The
runner loads the test framework *before* inserting candidate import
roots, drops non-standard ``sys.meta_path`` finders (e.g. PEP 660 editable
finders pointing at another checkout) and inherited path entries, then
reports counts from the framework result object (``unittest.TestProgram``
/ pytest hooks) plus the real origin of candidate packages loaded after a
baseline snapshot.  Results go to a nonce-bound file outside the
candidate (nonce sent over stdin, never printed), so printing a fake
summary or exiting the runner early cannot manufacture a pass: missing
evidence fails closed.  Arbitrary candidate code running in the runner
process can still subvert its own process; that inherent limitation is
documented there, but simple stdout/exit-code forgery fails.

Standalone scripts (``python verify.py``, ``python -c ...``) keep their
historical semantics: the user's argv runs unchanged, exit code only.
"""
import configparser
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import sys

RUNNER_VERSION = '3'
TRAILER_PREFIX = 'ORDO_MENTIUM_CHECK_RESULT '
TRUSTED_RUNNER = Path(__file__).resolve()
IGNORED_DIRS = {'.git', '__pycache__', '.venv', 'venv', 'node_modules', '.tox', '.mypy_cache', '.pytest_cache'}


def _program_name(name):
    """Casefolded basename with only a trailing Windows ``.exe`` removed.

    ``Path.stem`` is deliberately not used: it strips any last suffix, so
    ``py.test`` would collapse to ``py`` (the launcher) and so would the
    script name ``py.py``.
    """
    base = re.split(r'[\\/]', str(name))[-1].casefold()
    return base[:-4] if base.endswith('.exe') else base


def _is_python_exe(name):
    return re.fullmatch(r'pythonw?(?:\d+(?:\.\d+)*t?)?', _program_name(name)) is not None


def _is_py_launcher(name):
    return _program_name(name) in ('py', 'pyw')


def _is_pytest_exe(name):
    return _program_name(name) in ('pytest', 'py.test')


# Windows py launcher selectors: -3, -3.11, -3.11-64, -V:3.11, -V:Company/Tag
_LAUNCHER_VERSION = re.compile(r'-(?:V:\S+|\d+(?:\.\d+)?(?:-(?:32|64))?)', re.IGNORECASE)
# CPython single-letter options that take no operand and can be clustered
# before an operand-taking option (-B, -E, -OO, -v, ...).
_VALUELESS = frozenset('bBdEhIiOPqsSuvVx')
_TEST_MODULES = {'unittest': 'unittest', 'pytest': 'pytest'}


def _parse_command(argv):
    """(test info or None, py-launcher version tokens) for a command argv.

    Shared classification scan.  CPython accepts clustered and attached
    single-letter options (``-Bm unittest``, ``-munittest``), so options
    are walked character by character: the first operand-taking letter
    (``c``/``m``/``W``/``X``) consumes the rest of its token, or the next
    argv token when it is last, and script/code operands are never
    re-read as options.  Anything that is not a recognisable test-module
    invocation returns None so the caller's argv runs unchanged.
    """
    if not argv or not argv[0]:
        return None, []
    argv = [str(item) for item in argv]
    if _is_pytest_exe(argv[0]):
        return {'kind': 'pytest', 'args': argv[1:]}, []
    launcher = _is_py_launcher(argv[0])
    if not launcher and not _is_python_exe(argv[0]):
        return None, []
    launcher_args = []
    index = 1
    while index < len(argv):
        token = argv[index]
        if launcher and _LAUNCHER_VERSION.fullmatch(token):
            launcher_args.append(token)
            index += 1
            continue
        if token == '--' or token == '-' or not token.startswith('-'):
            return None, launcher_args  # script path / stdin script
        if token == '--check-hash-based-pycs':
            index += 2  # separate operand (always/never), never a script
            continue
        if token.startswith('--'):
            index += 1  # valueless long option, or --opt=value
            continue
        consumed_next = False
        position = 1
        while position < len(token):
            option = token[position]
            if option == 'c':
                return None, launcher_args  # rest/next token is code
            if option == 'm':
                attached = token[position + 1:]
                if attached:
                    module, args = attached, argv[index + 1:]
                elif index + 1 < len(argv):
                    module, args = argv[index + 1], argv[index + 2:]
                else:
                    return None, launcher_args
                kind = _TEST_MODULES.get(module)
                return ({'kind': kind, 'args': args} if kind else None), launcher_args
            if option in ('W', 'X'):
                # Attached rest is the operand; at token end the next
                # argv token is, even if it looks like -m/-3.11/script.
                consumed_next = position + 1 >= len(token)
                break
            if option not in _VALUELESS:
                return None, launcher_args  # unknown option: CPython rejects it
            position += 1
        index += 2 if consumed_next else 1
    return None, launcher_args


def classify(argv):
    """{'kind': 'unittest'|'pytest', 'args': [...after -m module]} or None.

    None means an ordinary script command: preserve the user's argv
    exactly (flags, ``-c`` code and all) and never reinterpret it.
    """
    return _parse_command(argv)[0]


def _pytest_interpreter(argv0):
    located = argv0 if Path(argv0).is_absolute() else shutil.which(argv0)
    if located:
        located_path = Path(located)
        try:
            first = located_path.read_text(encoding='utf-8', errors='replace').splitlines()[0]
        except (OSError, IndexError):
            first = ''
        if first.startswith('#!'):
            parts = first[2:].strip().strip('"').split()
            if parts and 'python' in Path(parts[0]).name:
                return parts[0]
            if parts and len(parts) > 1 and parts[0].endswith('env'):
                return parts[1]
        # Windows venv launchers (pytest.exe) carry no shebang.  Use the
        # sibling interpreter only for a verified venv layout --
        # <venv>/Scripts|bin beside python[.exe] with pyvenv.cfg at the
        # venv root -- never for a merely adjacent python executable.
        if located_path.parent.name.casefold() in ('scripts', 'bin') \
                and (located_path.parent.parent / 'pyvenv.cfg').is_file():
            sibling = located_path.with_name(
                'python.exe' if located_path.suffix.casefold() == '.exe' else 'python')
            if sibling.is_file():
                return str(sibling)
    return sys.executable


def interpreter_command(argv):
    """Executable prefix for a command, preserving py-launcher selection.

    ``py -3.11 -m ...`` becomes ``[located py, '-3.11']`` so a trusted
    runner spawned through it keeps the requested interpreter version;
    ordinary interpreters are a one-element prefix.
    """
    if not argv or not argv[0]:
        return []
    argv = [str(item) for item in argv]
    if _is_pytest_exe(argv[0]):
        return [_pytest_interpreter(argv[0])]
    _info, launcher_args = _parse_command(argv)
    exe = str(argv[0])
    located = exe if Path(exe).is_absolute() else shutil.which(exe) or exe
    return [located, *launcher_args]


def resolve_interpreter(argv):
    """Single located executable (no launcher selector); ``interpreter_command`` is the sole resolver."""
    command = interpreter_command(argv)
    return command[0] if command else ''


def _has_python_files(directory, depth=3):
    if depth < 0:
        return False
    try:
        children = list(Path(directory).iterdir())
    except OSError:
        return False
    for child in children:
        if child.name in IGNORED_DIRS or child.name.startswith('.'):
            continue
        if child.is_file() and child.suffix == '.py':
            return True
        if child.is_dir() and _has_python_files(child, depth - 1):
            return True
    return False


def _top_level_names(root, exclude_src=False):
    """Top-level importable names offered by an import root."""
    names = set()
    try:
        children = sorted(Path(root).iterdir(), key=lambda item: item.name)
    except OSError:
        return names
    for child in children:
        if child.name in IGNORED_DIRS or child.name.startswith('.') \
                or (exclude_src and child.name == 'src'):
            continue
        if child.is_dir():
            if (child / '__init__.py').exists() or _has_python_files(child):
                names.add(child.name)  # regular or namespace package
        elif child.suffix == '.py' and child.name != '__init__.py':
            names.add(child.stem)
    return names


def candidate_top_names(roots):
    result = {}
    for root in roots:
        for name in _top_level_names(root):
            result.setdefault(name, []).append(str(Path(root).resolve()))
    return result


def _check_ambiguity(roots):
    seen = {}
    for root in roots:
        for name in _top_level_names(root):
            if name in seen and seen[name] != Path(root).resolve():
                raise ValueError(
                    f'Ambiguous Python import roots: top-level package {name!r} is offered by both '
                    f'{seen[name]} and {Path(root).resolve()}; declare explicit roots via '
                    '[tool.ordo_mentium] python_import_roots in pyproject.toml')
            seen[name] = Path(root).resolve()


def _ini_pythonpath(path):
    parser = configparser.ConfigParser(interpolation=None)
    parser.read(path, encoding='utf-8')
    for section in ('pytest', 'tool:pytest'):
        if parser.has_option(section, 'pythonpath'):
            return [item for item in re.split(r'[\s,;]+', parser.get(section, 'pythonpath')) if item] or None
    return None


def explicit_import_roots(cwd):
    """Roots declared by project configuration, or None if undeclared.

    Priority: ``[tool.ordo_mentium] python_import_roots``, pytest
    ``pythonpath`` (pyproject/pytest.ini/setup.cfg/tox.ini), setuptools
    ``package-dir`` ``""``.  For projects written before the rename, the
    v1.2.7 ``[tool.worker_bridge] python_import_roots`` is read instead
    only when ``[tool.ordo_mentium]`` is absent; when the new section is
    present the legacy key is ignored entirely.  Declared roots outside
    the candidate or missing on disk are an error, never a silent fallback.
    """
    cwd = Path(cwd).resolve()
    declared = None
    pyproject = cwd / 'pyproject.toml'
    if pyproject.is_file():
        try:
            import tomllib
            with pyproject.open('rb') as stream:
                data = tomllib.load(stream)
        except Exception:
            data = {}
        tool = data.get('tool', {}) if isinstance(data, dict) else {}
        if isinstance(tool, dict):
            ordo = tool.get('ordo_mentium', {})
            worker_bridge = tool.get('worker_bridge', {})
            legacy_roots = worker_bridge.get('python_import_roots') \
                if 'ordo_mentium' not in tool and isinstance(worker_bridge, dict) else None
            pytest_options = tool.get('pytest', {}).get('ini_options', {}) \
                if isinstance(tool.get('pytest'), dict) else {}
            setuptools = tool.get('setuptools', {})
            package_dir = setuptools.get('package-dir') if isinstance(setuptools, dict) else None
            for raw in (ordo.get('python_import_roots') if isinstance(ordo, dict) else None,
                        legacy_roots,
                        pytest_options.get('pythonpath') if isinstance(pytest_options, dict) else None,
                        [package_dir['']] if isinstance(package_dir, dict) and package_dir.get('') else None):
                if raw is not None:
                    declared = [str(item) for item in raw] if isinstance(raw, (list, tuple)) else \
                        [item for item in re.split(r'[\s,;]+', str(raw)) if item]
                    break
    if declared is None:
        for name in ('pytest.ini', 'setup.cfg', 'tox.ini'):
            declared = _ini_pythonpath(cwd / name)
            if declared is not None:
                break
    if declared is None:
        return None
    roots = []
    for value in declared:
        resolved = (Path(value) if Path(value).is_absolute() else cwd / value).resolve()
        if not resolved.is_relative_to(cwd):
            raise ValueError(f'Configured Python import root is outside the candidate: {value!r}')
        if not resolved.is_dir():
            raise ValueError(f'Configured Python import root does not exist: {value!r}')
        if resolved not in roots:
            roots.append(resolved)
    if not roots:
        raise ValueError('Configured Python import roots must not be empty')
    _check_ambiguity(roots)
    return roots


def _detect_import_roots(cwd):
    cwd = Path(cwd).resolve()
    explicit = explicit_import_roots(cwd)
    if explicit is not None:
        return explicit, True
    candidates = []
    src = cwd / 'src'
    if src.is_dir() and _top_level_names(src):
        candidates.append(src.resolve())
    # Container layouts: libs/<pkg>/src, packages/<pkg>/src, ...
    try:
        containers = [p for p in cwd.iterdir() if p.is_dir() and p.name not in IGNORED_DIRS
                      and not p.name.startswith('.') and p.name != 'src']
    except OSError:
        containers = []
    for container in containers:
        try:
            children = [p for p in container.iterdir() if p.is_dir()]
        except OSError:
            continue
        for child in children:
            nested = child / 'src'
            if nested.is_dir() and _top_level_names(nested):
                candidates.append(nested.resolve())
    if _top_level_names(cwd, exclude_src=True):
        candidates.append(cwd)  # flat layout
    roots = list(dict.fromkeys(candidates)) or [cwd]
    _check_ambiguity(roots)
    return roots, False


def detect_import_roots(cwd):
    return _detect_import_roots(cwd)[0]


def verifier_config(cwd, commands, execution='native', image=None):
    """Deterministic evidence (version/execution/image/roots) bound into
    candidate digests and stored with results, so changing any of them
    invalidates a previously recorded pass.  Script-only commands do not
    scan the checkout: import roots are irrelevant to them."""
    cwd = Path(cwd).resolve()
    entries, has_test = [], False
    for argv in commands or []:
        argv = [str(item) for item in argv]
        info = classify(argv)
        has_test = has_test or info is not None
        entries.append({'argv': argv, 'kind': info['kind'] if info else 'script',
                        'interpreter': Path(resolve_interpreter(argv)).name if argv else ''})
    root_values, explicit, roots_error = [], False, None
    if has_test:
        try:
            roots, explicit = _detect_import_roots(cwd)
            root_values = [root.relative_to(cwd).as_posix() if root != cwd else '.' for root in roots]
        except Exception as error:
            roots_error = str(error)[:400]
    return {'version': RUNNER_VERSION, 'execution': execution, 'image': image or None,
            'python': f'{sys.version_info[0]}.{sys.version_info[1]}',
            'commands': entries, 'import_roots': root_values, 'explicit_roots': explicit,
            'roots_error': roots_error}


def config_digest(config):
    return hashlib.sha256(json.dumps(config, sort_keys=True).encode()).hexdigest()


def plan(cwd, argv):
    cwd = Path(cwd).resolve()
    info = classify(argv)
    if info is None:
        return None
    roots = detect_import_roots(cwd)
    return {'kind': info['kind'], 'args': info['args'], 'argv': [str(item) for item in argv],
            'interpreter': interpreter_command(argv), 'cwd': str(cwd),
            'import_roots': [str(root) for root in roots],
            'top_names': sorted(candidate_top_names(roots))}


def parse_trailer_file(path, limit=1024 * 1024):
    """Last trailer in the bounded tail of a log file, or None.

    The guest emits its trailer after the runner finishes, so it lives in
    the tail; candidate-controlled logs are never read whole.
    """
    found = None
    try:
        with Path(path).open('rb') as stream:
            stream.seek(0, os.SEEK_END)
            stream.seek(max(0, stream.tell() - limit))
            text = stream.read(limit).decode('utf-8', errors='replace')
    except OSError:
        return None
    for line in text.splitlines():
        if line.startswith(TRAILER_PREFIX):
            try:
                value = json.loads(line[len(TRAILER_PREFIX):])
            except ValueError:
                continue
            if isinstance(value, dict):
                found = value
    return found


def valid_trailer(trailer, kind):
    """Fresh-runner compatibility gate for a parsed guest trailer."""
    return bool(isinstance(trailer, dict) and trailer.get('runner_version') == RUNNER_VERSION
                and trailer.get('kind') == kind and isinstance(trailer.get('passed'), bool))


# --------------------------------------------------------------------------
# Runner (executed by file path in a fresh interpreter)
# --------------------------------------------------------------------------

def _read_config():
    line = sys.stdin.buffer.readline()
    if not line:
        raise ValueError('Missing runner configuration')
    config = json.loads(line.decode('utf-8'))
    try:  # tests must see stdin at EOF, like a normal verification command
        devnull = os.open(os.devnull, os.O_RDONLY)
        os.dup2(devnull, 0)
        os.close(devnull)
    except OSError:
        pass
    return config


def _prepare_paths(config):
    """Pin candidate roots first; drop inherited and editable-finder entries."""
    import sysconfig
    cwd = Path(config['cwd']).resolve()
    roots = [Path(item).resolve() for item in config.get('import_roots', [])]
    keep = set()
    for key in ('stdlib', 'platstdlib', 'purelib', 'platlib'):
        if sysconfig.get_path(key):
            keep.add(Path(sysconfig.get_path(key)).resolve())
    keep |= {Path(sys.prefix).resolve(), Path(getattr(sys, 'base_prefix', sys.prefix)).resolve()}
    kept = []
    for entry in sys.path:
        if not entry:
            continue
        resolved = Path(entry).resolve()
        if resolved == cwd or resolved in roots:
            continue
        if any(resolved == base or resolved.is_relative_to(base) for base in keep):
            kept.append(entry)
    import importlib.machinery
    # meta_path entries are normally the finder classes themselves;
    # custom (e.g. editable-install) finders are removed here.
    standard = {importlib.machinery.BuiltinImporter, importlib.machinery.FrozenImporter,
                importlib.machinery.PathFinder}
    sys.meta_path[:] = [f for f in sys.meta_path if f in standard or type(f) in standard]
    sys.path[:] = list(dict.fromkeys([*(str(root) for root in roots), str(cwd), *kept]))


def _origin_check(config, baseline):
    roots = [Path(item).resolve() for item in config.get('import_roots', [])]
    tops = set(config.get('top_names', []))
    origins, violations = {}, []
    for name, module in list(sys.modules.items()):
        if baseline.get(name) is module or name.split('.')[0] not in tops:
            continue
        locations = []
        if getattr(module, '__file__', None):
            locations.append(str(Path(module.__file__).resolve()))
        search = getattr(module, '__path__', None)
        if search is not None:
            try:
                locations.extend(str(Path(item).resolve()) for item in search)
            except TypeError:
                pass
        if locations:
            top = name.split('.')[0]
            origins[top] = sorted(set(origins.get(top, [])) | set(locations))
            violations.extend({'module': name, 'location': location} for location in locations
                              if not any(Path(location).is_relative_to(root) for root in roots))
        elif getattr(module, '__spec__', None) is not None \
                and module.__spec__.origin not in (None, 'built-in', 'frozen'):
            violations.append({'module': name, 'location': str(module.__spec__.origin)})
    return origins, violations


def _inside(cwd, value):
    resolved = (Path(value) if Path(value).is_absolute() else cwd / Path(value)).resolve()
    if not resolved.is_relative_to(cwd):
        raise ValueError(f'test path escapes the candidate checkout: {value!r}')
    return resolved


def _suite_outside(suite, cwd):
    """Test classes whose defining module lives outside the candidate."""
    import unittest
    found, stack = [], [suite]
    while stack:
        item = stack.pop()
        if isinstance(item, unittest.TestSuite):
            stack.extend(list(item))
            continue
        module_name = type(item).__module__
        if module_name.startswith('unittest'):
            continue  # loader _FailedTest placeholders etc.
        module = sys.modules.get(module_name)
        file = getattr(module, '__file__', None) if module else None
        if file and not Path(file).resolve().is_relative_to(cwd):
            found.append(f'{module_name}={file}')
    return found


def _summarise_unittest(config):
    import unittest
    baseline = dict(sys.modules)
    counts = {'run': 0, 'passed': 0, 'failed': 0, 'skipped': 0, 'errors': 0}
    reason, outside = None, []
    cwd = Path(config['cwd']).resolve()

    class Program(unittest.TestProgram):
        def createTests(self, *args, **kwargs):
            # Refuse discovery outside the candidate before stdlib loads
            # or imports anything from a foreign start/top directory.
            for attr in ('start', 'top'):
                value = getattr(self, attr, None)
                if value:
                    _inside(cwd, value)
            super().createTests(*args, **kwargs)  # stdlib sets self.test
            self._trusted_suite = self.test

    try:
        program = Program(module=None, argv=['unittest', *config.get('args', [])], exit=False)
        result = program.result
        failures = len(result.failures) + len(result.errors)
        counts.update(run=result.testsRun, failed=failures, errors=len(result.errors),
                      skipped=len(result.skipped),
                      passed=max(0, result.testsRun - failures - len(result.skipped)
                                 - len(getattr(result, 'expectedFailures', []))))
        unexpected = len(getattr(result, 'unexpectedSuccesses', []))
        passed = bool(result.wasSuccessful() and result.testsRun >= 1
                      and result.testsRun - len(result.skipped) >= 1 and not unexpected)
        if result.testsRun == 0:
            reason = 'unittest discovery ran zero tests'
        elif result.testsRun - len(result.skipped) == 0:
            reason = 'all unittest tests were skipped'
        elif not passed:
            reason = 'unittest reported failures or errors'
        suite = getattr(program, '_trusted_suite', None)
        if suite is not None:
            outside = _suite_outside(suite, cwd)
    except BaseException as error:
        if isinstance(error, KeyboardInterrupt):
            raise
        passed, reason = False, f'{type(error).__name__}: {error}'[:600]
        counts['errors'] += 1
    origins, violations = _origin_check(config, baseline)
    if outside:
        passed, reason = False, 'unittest suite defined outside the candidate: ' + ', '.join(outside[:5])
    if violations:
        passed, reason = False, 'candidate package origin outside the checkout: ' + \
            ', '.join(f"{item['module']}={item['location']}" for item in violations[:5])
    return passed, counts, origins, violations, reason


def pytest_cache_args(args, cache_dir=None):
    """Redirect the pytest cache outside the candidate unless already handled.

    A disabled cache provider and an explicit cache_dir override keep the
    supplied arguments exactly.  Otherwise the cache is placed under the
    per-run cache root supplied by the host or guest environment.
    """
    args = [str(item) for item in args or []]
    if not cache_dir:
        return args
    for index, token in enumerate(args):
        value = None
        if token in ('-p', '--plugin') and index + 1 < len(args):
            value = args[index + 1]
        elif token.startswith('--plugin='):
            value = token.split('=', 1)[1]
        elif token.startswith('-p') and len(token) > 2:
            value = token[2:].lstrip('=')
        if value == 'no:cacheprovider':
            return args
        override = None
        if token in ('-o', '--override-ini') and index + 1 < len(args):
            override = args[index + 1]
        elif token.startswith(('--override-ini=', '-o=')):
            override = token.split('=', 1)[1] if token.startswith('--override-ini=') \
                else token[3:]
        if override is not None and override.split('=', 1)[0].strip() == 'cache_dir':
            return args
    return ['-o', f'cache_dir={Path(cache_dir) / "pytest"}', *args]


def _summarise_pytest(config):
    import pytest
    baseline = dict(sys.modules)
    counts = {'run': 0, 'passed': 0, 'failed': 0, 'skipped': 0, 'errors': 0, 'collected': 0}
    state = {'collected': None, 'exit': None, 'outside': []}
    cwd = Path(config['cwd']).resolve()

    class Collector:
        def pytest_collection_finish(self, session):
            state['collected'] = len(session.items)
            for item in session.items:
                raw = getattr(item, 'path', None) or getattr(item, 'fspath', None)
                if raw is not None and not Path(str(raw)).resolve().is_relative_to(cwd):
                    state['outside'].append(str(raw))

        def pytest_runtest_logreport(self, report):
            if report.failed:
                counts['failed'] += 1
                if report.when != 'call':
                    counts['errors'] += 1
            elif report.when == 'call' and report.passed:
                counts['passed'] += 1
            elif report.when in ('setup', 'call') and getattr(report, 'skipped', False):
                # @pytest.mark.skip and fixture skips are raised during
                # setup (no call report follows); a skip in the test body
                # arrives as a call report instead.  getattr keeps minimal
                # fake reports without a skipped attribute compatible.
                counts['skipped'] += 1

        def pytest_sessionfinish(self, session, exitstatus):
            state['exit'] = int(exitstatus)

    reason = None
    cache_dir = config.get('cache_dir') or os.environ.get('ORDO_MENTIUM_CACHE_DIR')
    try:
        state['exit'] = int(pytest.main(pytest_cache_args(config.get('args', []), cache_dir),
                                        plugins=[Collector()]))
    except SystemExit as error:
        state['exit'] = int(error.code) if isinstance(error.code, int) else 1
    except BaseException as error:
        if isinstance(error, KeyboardInterrupt):
            raise
        reason = f'{type(error).__name__}: {error}'[:600]
        counts['errors'] += 1
        state['exit'] = 1
    counts['collected'] = state['collected'] or 0
    counts['run'] = counts['passed'] + counts['failed'] + counts['skipped']
    non_skipped = counts['passed'] + counts['failed']
    passed = bool(state['exit'] == 0 and counts['passed'] >= 1 and counts['failed'] == 0
                  and not state['outside'] and reason is None)
    if state['outside']:
        reason = 'pytest collected tests outside the candidate checkout: ' + ', '.join(state['outside'][:5])
    elif counts['collected'] == 0:
        reason = 'pytest collected zero tests'
    elif counts['run'] == 0:
        reason = 'pytest ran zero tests'
    elif non_skipped == 0:
        reason = 'all pytest tests were skipped'
    elif not passed and reason is None:
        reason = 'pytest reported failures or a non-zero exit status'
    origins, violations = _origin_check(config, baseline)
    if violations:
        passed, reason = False, 'candidate package origin outside the checkout: ' + \
            ', '.join(f"{item['module']}={item['location']}" for item in violations[:5])
    return passed, counts, origins, violations, reason


def main():
    config = _read_config()
    nonce = config.pop('nonce', '')
    result_path = config.pop('result_path', '')
    os.chdir(config['cwd'])
    try:
        if config.get('kind') == 'unittest':
            import unittest  # noqa: F401  (load framework before candidate roots)
        elif config.get('kind') == 'pytest':
            import pytest  # noqa: F401
        _prepare_paths(config)
        if config.get('kind') == 'unittest':
            passed, counts, origins, violations, reason = _summarise_unittest(config)
        elif config.get('kind') == 'pytest':
            passed, counts, origins, violations, reason = _summarise_pytest(config)
        else:
            raise ValueError(f"Unsupported trusted test kind: {config.get('kind')!r}")
    except BaseException as error:
        if isinstance(error, KeyboardInterrupt):
            raise
        passed, counts, origins, violations = False, {'run': 0, 'passed': 0, 'failed': 0,
            'skipped': 0, 'errors': 1}, {}, []
        reason = f'{type(error).__name__}: {error}'[:600]
    result = {'nonce': nonce, 'kind': config.get('kind'), 'passed': bool(passed),
              'counts': counts, 'origins': origins, 'violations': violations,
              'import_roots': config.get('import_roots', []),
              'interpreter': sys.executable,
              'python': f'{sys.version_info[0]}.{sys.version_info[1]}.{sys.version_info[2]}',
              'runner_version': RUNNER_VERSION, 'reason': reason}
    if result_path:
        target = Path(result_path)
        temporary = target.with_suffix(target.suffix + '.tmp-' + secrets.token_hex(4))
        temporary.write_text(json.dumps(result), encoding='utf-8')
        temporary.replace(target)
    return 0 if passed else 1


if __name__ == '__main__':
    raise SystemExit(main())
