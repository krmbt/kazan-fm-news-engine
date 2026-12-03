"""Download the open Argos en->ru model once; inference is offline."""
import os
from pathlib import Path

# Keep model and cache in explicit project/runner paths, never in the repository.
os.environ.setdefault('XDG_DATA_HOME', str(Path('.cache/models').resolve()))
os.environ.setdefault('XDG_CACHE_HOME', str(Path('.cache/model-downloads').resolve()))
import argostranslate.package

if not any(p.from_code == 'en' and p.to_code == 'ru' for p in argostranslate.package.get_installed_packages()):
    argostranslate.package.update_package_index()
    package = next(p for p in argostranslate.package.get_available_packages() if p.from_code == 'en' and p.to_code == 'ru')
    argostranslate.package.install_from_path(package.download())
print('Argos en -> ru model installed')
