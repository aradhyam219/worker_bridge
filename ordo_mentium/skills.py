"""Resolve explicitly selected portable skill files into a stable local snapshot."""
import hashlib
from pathlib import Path


def approved_skill_roots(project_root=None):
    home = Path.home()
    roots = [home / '.agents' / 'skills', home / '.codex' / 'skills']
    # Only skill folders in installed plugin packages, not other cached plugin files.
    cache = home / '.codex' / 'plugins' / 'cache'
    if cache.is_dir():
        roots.extend(path for path in cache.glob('*/*/*/skills') if path.is_dir())
    if project_root is not None:
        project = Path(project_root)
        roots.extend((project / '.agents' / 'skills', project / '.codex' / 'skills'))
    return roots


def direct_skill(path, roots):
    requested = Path(path)
    if not requested.is_absolute() or requested.name.casefold() != 'skill.md':
        raise ValueError('Select an absolute SKILL.md file from an approved skill directory')
    try:
        resolved = requested.resolve(strict=True)
        matches = [root for root in roots if root.is_dir()
                   and requested.is_relative_to(root)
                   and resolved.is_relative_to(root.resolve(strict=True))]
    except OSError as error:
        raise ValueError('The selected skill file is unavailable') from error
    if not matches or not resolved.is_file() or resolved.name.casefold() != 'skill.md':
        raise ValueError('The selected skill file is outside approved skill directories')
    # Reject links to a separate file even inside approved roots, since the explicit
    # file selection should identify the actual guidance being shared.
    if requested.is_symlink() or requested != resolved:
        raise ValueError('Select the canonical skill file without links or path aliases')
    try:
        text = resolved.read_text(encoding='utf-8-sig')
    except (OSError, UnicodeError) as error:
        raise ValueError('The selected skill could not be read as UTF-8') from error
    if not text.strip():
        raise ValueError('The selected skill is empty')
    return resolved.parent.name, text


def resolve_skill_guidance(inline, skill_files, project_root=None, *, roots=None):
    """Return sorted guidance and a manifest for an immutable subagent snapshot."""
    roots = approved_skill_roots(project_root) if roots is None else roots
    entries = {}

    def add(name, instructions, source):
        name, instructions = name.strip(), instructions.strip()
        key = name.casefold()
        if not name or len(name.splitlines()) != 1 or not instructions or key in entries:
            raise ValueError('Provide unique one-line skill names and nonempty guidance')
        entries[key] = (name, instructions, {
            'name': name, 'source': source,
            'sha256': hashlib.sha256(instructions.encode('utf-8')).hexdigest(),
        })

    for skill in inline or []:
        if isinstance(skill, dict):
            add(skill['name'], skill['instructions'], 'inline')
        else:
            add(skill.name, skill.instructions, 'inline')
    for path in skill_files or []:
        name, text = direct_skill(path, roots)
        # Paths are local evidence; only the name and selected text enter prompts.
        add(name, text, str(Path(path)))
    ordered = sorted(entries.values(), key=lambda row: row[0].casefold())
    return {name: instructions for name, instructions, _ in ordered}, [row[2] for row in ordered]
