"""Publish the reviewed files together under the source document's name."""

import errno
import os
from pathlib import Path
import re
import shutil
import tempfile

from validate_bundle import atomic_zip


def deliver(run, doc, validator, parent, make_zip, name=None, full_assets=None, full_markdown=False):
    """Copy validated inputs into a clean, newly named directory under parent."""
    parent = Path(parent).resolve()
    parent.mkdir(parents=True, exist_ok=True)
    filename = str(name or doc['document']['source_filename']).replace('\\', '/').rsplit('/', 1)[-1]
    stem = re.sub(r'\.(?:pdf|docx?)$', '', filename, flags=re.IGNORECASE)
    stem = re.sub(r'[<>:"|?*\x00-\x1f]', '_', stem).strip(' .') or 'document'
    # Leave room for file extensions and a collision suffix on common filesystems.
    stem = stem.encode('utf-8')[:240].decode('utf-8', errors='ignore')
    bundle = Path(run) / 'output'
    names = {'markdown': stem + '.md', 'json': stem + '.json'}
    sources = {names['markdown']: bundle / 'document.md', names['json']: bundle / 'document.json'}
    sources.update(validator.asset_files)
    if full_assets is not None:
        names['full_json'] = stem + '.full.json'
        sources[names['full_json']] = bundle / 'document.full.json'
        sources.update(full_assets)
        if full_markdown:
            names['full_markdown'] = stem + '.full.md'
            sources[names['full_markdown']] = bundle / 'document.full.md'

    with tempfile.TemporaryDirectory(prefix='.pdf-export-', dir=parent) as staging:
        ready = Path(staging) / 'files'
        ready.mkdir()
        for relative, source in sources.items():
            target = ready / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, target)
        if make_zip:
            names['zip'] = stem + '.zip'
            atomic_zip(ready / names['zip'], {rel: ready / rel for rel in sources})

        suffix = 1
        while True:
            destination = parent / (stem if suffix == 1 else f'{stem} ({suffix})')
            if not os.path.lexists(destination):
                try:
                    ready.rename(destination)
                    break
                except OSError as error:
                    # Another producer may have published a bundle under this name.
                    if error.errno not in (errno.EEXIST, errno.ENOTEMPTY, errno.ENOTDIR, errno.EISDIR):
                        raise
            suffix += 1
    return {key: str(destination / relative) for key, relative in names.items()}
